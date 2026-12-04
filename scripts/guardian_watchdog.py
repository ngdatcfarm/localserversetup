"""
CFarm Guardian Watchdog
=======================
A tiny process supervisor whose ONLY job is to ensure guardian.py stays alive.
It runs alongside guardian (launched by start_guardian.bat) and:
  - Polls guardian's PID every 5 seconds
  - If guardian dies (any reason — taskkill, OOM, exception, segfault),
    it writes a crash entry and re-launches guardian.py
  - Stops cleanly when guardian is asked to stop (PID file removed) or
    when this watchdog itself receives SIGTERM/SIGINT

This is LAYER 1.5 of the auto-start stack:
  Layer 1: shell:startup shortcut          (no admin, on user login)
  Layer 1.5: THIS watchdog                 (no admin, restart within 5s)
  Layer 2: Task Scheduler                  (admin, restart every 1 min)
  Layer 3: guardian.py self-respawn        (in-process, soft crashes only)

Layer 1.5 + Layer 1 = full auto-restart coverage without admin privileges.

Layer 3 of the 5-layer single-instance guard (2026-09-26):
  - Atomic PID file write via os.open(O_CREAT|O_EXCL). Prevents two
    watchdogs from silently overwriting each other's PID file → one
    becomes an "invisible orphan" with no observer.
  - Broadened _kill_orphan_guardians() WMIC filter to include python.exe
    (not just pythonw.exe) — developer invocations via `python guardian.py`
    were missed by the old filter, leaving zombies.
  - pid_file_is_stale() now verifies the PID's CommandLine still contains
    'guardian_watchdog.py'. Without this check, Windows PID reuse (after a
    PID rolls over following process death) could make us falsely adopt
    a totally unrelated process.
"""

import os
import sys
import time
import signal
import subprocess
import subprocess as sp
import traceback

# 2026-09-29: use psutil for hot-path process aliveness check. wmic +
# subprocess.run() spawns internal threads via communicate(); on a busy
# Windows system (uvicorn holds many threads) this hits
# `RuntimeError: can't start new thread` and the watchdog silently hangs
# inside the deadlocked call. psutil uses native Windows APIs, no subprocess,
# no threads — immune to the issue. Confirmed psutil 7.2.2 already installed.
import psutil

# Import the singleton-enforcement helper from the sibling module. Lives in
# scripts/ next to this file. Path manipulation handles the case where this
# file is executed directly (sys.path[0] = scripts/) vs imported as a module.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from _process_lock import ProcessLock, LockBusy  # noqa: E402
except ImportError:
    ProcessLock = None  # type: ignore
    LockBusy = None  # type: ignore

# Push alert độc lập (không qua app) — xem scripts/operator_alert.py
try:
    import operator_alert  # noqa: E402
except ImportError:
    operator_alert = None  # type: ignore

# Suppress console window flash on Windows when shelling out to console apps
# (tasklist.exe, taskkill.exe, powershell.exe, netstat.exe).
# Without this flag, each call briefly allocates a new conhost.exe which the
# user sees as a flashing terminal window (especially noticeable for the
# 5-second watchdog poll loop).
NO_WINDOW = getattr(sp, "CREATE_NO_WINDOW", 0x08000000)
from pathlib import Path
from datetime import datetime

# --- Crash logging (mirrors guardian.py) ---
WATCHDOG_CRASH_LOG = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                  "..", "logs", "guardian.watchdog.crash.log")
WATCHDOG_CRASH_LOG = os.path.normpath(WATCHDOG_CRASH_LOG)


def _log_crash(reason: str, exc_info=None) -> None:
    try:
        with open(WATCHDOG_CRASH_LOG, "a", encoding="utf-8") as f:
            f.write(f"\n{'=' * 70}\n")
            f.write(f"CRASH @ {datetime.now().isoformat()}\n")
            f.write(f"PID: {os.getpid()}\n")
            f.write(f"Reason: {reason}\n")
            if exc_info is not None:
                f.write("Traceback:\n")
                traceback.print_exception(*exc_info, file=f)
            f.write(f"{'=' * 70}\n")
    except Exception:
        pass


sys.excepthook = lambda et, ev, tb: (
    _log_crash("UNCAUGHT EXCEPTION", (et, ev, tb)),
    sys.__excepthook__(et, ev, tb),
)

# --- Config (must match guardian.py) ---
APP_DIR = r"E:\cfarm"
LOG_DIR = r"E:\cfarm\logs"
GUARDIAN_SCRIPT = os.path.join(APP_DIR, "scripts", "guardian.py")
GUARDIAN_PID_FILE = os.path.join(LOG_DIR, "guardian.pid")
WATCHDOG_PID_FILE = os.path.join(LOG_DIR, "guardian.watchdog.pid")
WATCHDOG_LOG = os.path.join(LOG_DIR, "guardian.watchdog.log")
# Anchored to LOG_DIR (absolute) — matches guardian.py's INHIBIT_FILE.
# Without anchoring, watchdog's CWD changes (e.g. scheduled task) would
# hide the inhibit file and silently ignore the developer's intent.
INHIBIT_FILE = os.path.join(LOG_DIR, "guardian.inhibit")
# New flag set by guardian.py's "stop" CLI: prevents the watchdog from
# respawning guardian after an intentional shutdown. Removed when
# cfarm.bat start runs.
INTENTIONAL_SHUTDOWN_FILE = os.path.join(LOG_DIR, "guardian.intentional_shutdown")
POLL_INTERVAL = 5  # seconds
MAX_RESPAWNS_PER_HOUR = 20  # hard cap to prevent infinite loops

os.makedirs(LOG_DIR, exist_ok=True)


def log(msg: str) -> None:
    line = f"{datetime.now().isoformat()} [watchdog] {msg}"
    try:
        with open(WATCHDOG_LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass
    try:
        print(line, flush=True)
    except Exception:
        pass


def read_pid_file(path: str):
    try:
        with open(path, "r") as f:
            return int(f.read().strip())
    except (FileNotFoundError, ValueError):
        return None


def write_pid_atomic(path: str, pid: int) -> bool:
    """Write PID file atomically via os.open(O_CREAT|O_EXCL).

    Layer 3 (single-instance guard 2026-09-26): prevents two watchdog
    processes from silently overwriting each other's PID files — last-writer-wins
    left the "loser" watchdog invisible to itself and to operators.
    Returns True if we wrote the file, False if another process already
    holds it (i.e. another watchdog is alive).
    """
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
    except FileExistsError:
        return False
    try:
        os.write(fd, str(pid).encode("ascii"))
    finally:
        os.close(fd)
    return True


def verify_pid_is_self(pid: int, expected_cmdline_substr: str) -> bool:
    """Verify the given PID's CommandLine still contains the expected substring.

    Protects against Windows PID reuse: after a process dies its PID can
    be assigned to a totally unrelated process within seconds. Without
    this check, pid_file_is_stale() returns False for an alien process
    that just happened to inherit our old PID.

    Returns True if PID is alive AND its CommandLine contains the substring.
    Returns False if the process is dead OR the CommandLine doesn't match
    (in both cases the PID file should be considered stale).

    2026-11-18: psutil instead of wmic. WMIC was removed from Windows 11
    24H2+ (this host: build 26200, `where wmic` → not found). The old wmic
    call raised WinError 2 → returned False for EVERY pid → a perfectly
    alive guardian was declared "PID reuse, stale" → respawn storm → the
    watchdog hit its 20/hour cap and exited (2026-11-12 17:58, layer 1.5
    dead for 6 days). psutil reads the PEB natively — no subprocess, no
    threads, same immunity as is_process_alive().
    """
    if pid is None or pid <= 0:
        return False
    try:
        cmdline = " ".join(psutil.Process(pid).cmdline() or [])
        return expected_cmdline_substr in cmdline
    except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
        return False
    except Exception:
        return False


def is_process_alive(pid: int) -> bool:
    """Cross-platform check: is pid still running?

    Hot path — called every 5s in the watchdog's main loop. MUST avoid
    subprocess to escape the `RuntimeError: can't start new thread` trap
    that hits wmic/tasklist on busy Windows systems (uvicorn holds many
    threads → subprocess.run's internal communicate() thread fails to
    start → watchdog silently hangs). psutil uses native Windows APIs
    (NtQuerySystemInformation via OpenProcess), no subprocess, no thread.
    """
    if pid is None or pid <= 0:
        return False
    try:
        return psutil.pid_exists(pid)
    except (psutil.Error, OSError):
        return False


def is_guardian_intentionally_stopped() -> bool:
    """The ONLY ways to stop the watchdog are via the inhibit file or
    the intentional-shutdown flag.

    A missing PID file is NOT a stop signal — it can happen for many reasons:
      - Guardian crashed before writing its PID file
      - Antivirus / file-system event removed the file
      - Disk-full or power-loss between launch and PID write
      - Manual cleanup of stale files

    In all those cases the right behaviour is to LAUNCH a fresh guardian,
    not to exit. Otherwise we end up with no supervisor for days
    (which is exactly what happened on 2026-07-06: watchdog exited
    because PID file vanished, no one restarted guardian for 4 days).
    """
    if os.path.exists(INHIBIT_FILE):
        return True
    # guardian.py's "stop" CLI touches this file right before sending
    # SIGTERM to itself. Without this check, the watchdog would observe
    # guardian exit and immediately respawn it — making cfarm.bat stop
    # a no-op.
    if os.path.exists(INTENTIONAL_SHUTDOWN_FILE):
        return True
    return False


def pid_file_is_stale() -> bool:
    """PID file is stale when it's gone OR when its PID isn't a running process.
    Used to decide whether to attempt a fresh launch (vs adopt existing PID).

    Layer 3 (single-instance guard 2026-09-26): also verify the PID's
    CommandLine still contains 'guardian.py'. Windows PID reuse (after
    rollover) can give us a PID that's now owned by a totally different
    process — is_process_alive() would still return True. Without the
    CommandLine check, we'd falsely adopt the wrong PID and never launch
    a real guardian, leaving the stack unmonitored.
    """
    pid = read_pid_file(GUARDIAN_PID_FILE)
    if pid is None:
        return True
    if not is_process_alive(pid):
        return True
    # Verify it's actually a guardian, not a PID-reused stranger.
    if not verify_pid_is_self(pid, "guardian.py"):
        log(f"PID {pid} alive but CommandLine doesn't contain 'guardian.py' "
            f"— Windows PID reuse, treating as stale")
        return True
    return False


def launch_guardian() -> int:
    """Launch guardian.py as a fully detached subprocess. Returns PID or 0 on fail.

    CRITICAL: kills any orphan guardian.py processes first to prevent zombies.
    """
    try:
        # Kill orphan guardians before spawning (singleton enforcement)
        orphans = _kill_orphan_guardians()
        if orphans > 0:
            log(f"Cleaned {orphans} orphan guardian(s) before launch")
            time.sleep(2)  # Let OS release ports

        flags = 0
        if hasattr(sp, "CREATE_NEW_PROCESS_GROUP"):
            flags |= sp.CREATE_NEW_PROCESS_GROUP
        if hasattr(sp, "DETACHED_PROCESS"):
            flags |= sp.DETACHED_PROCESS
        # Use pythonw (no console) if available
        pyexe = "pythonw" if _which("pythonw") else sys.executable
        proc = sp.Popen(
            [pyexe, GUARDIAN_SCRIPT],
            cwd=APP_DIR,
            stdout=open(os.path.join(LOG_DIR, "guardian.respawn.stdout.log"), "a"),
            stderr=open(os.path.join(LOG_DIR, "guardian.respawn.stderr.log"), "a"),
            stdin=sp.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
        log(f"Launched guardian.py, PID={proc.pid}")
        return proc.pid
    except Exception as e:
        log(f"Failed to launch guardian: {e}")
        return 0


def _kill_orphan_guardians(exclude_pid: int = 0) -> int:
    """Kill all guardian.py processes except exclude_pid.

    This prevents zombie guardian accumulation when multiple layers
    (self-respawn, watchdog, Task Scheduler) try to start guardian.
    Returns number of orphans killed.

    Layer 3 (single-instance guard 2026-09-26): filter broadened to
    include BOTH `pythonw.exe` (production) AND `python.exe` (developer
    invocations like `python scripts/guardian.py`). The previous filter
    only matched pythonw.exe and silently left python.exe zombies alive,
    which were then able to subscribe to MQTT in parallel with the
    production instance — producing the twin-rows bug.
    """
    # 2026-11-18: psutil instead of wmic (removed from Win11 24H2+).
    # Name filter uses startswith("python") because the WindowsApps
    # interpreter images are python3.12.exe / pythonw3.12.exe, not
    # python.exe / pythonw.exe — the old exact-name wmic filter would
    # have missed them even when wmic still existed.
    my_pid = os.getpid()
    killed = 0
    for proc in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            info = proc.info
            if not (info["name"] or "").lower().startswith("python"):
                continue
            cmdline = " ".join(info["cmdline"] or [])
            if "guardian.py" not in cmdline:
                continue
            pid = info["pid"]
            # Skip ourselves and the guardian we're trying to keep
            if pid == my_pid or pid == exclude_pid:
                continue
            proc.kill()
            log(f"Killed orphan guardian PID={pid}")
            killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        except Exception as e:
            log(f"Warning: orphan guardian cleanup error: {e}")
    return killed


def _which(cmd: str) -> bool:
    try:
        sp.run(["where", cmd], capture_output=True, timeout=5)
        return True
    except Exception:
        return False


def _kill_orphans(parent_pid: int = 0) -> None:
    """Kill child processes of a dead guardian (parent_pid), plus any
    cloudflared.exe that might be holding our ports.  This handles the
    case where the previous guardian died but its child processes survived
    (Windows does not propagate parent death to children).

    When parent_pid > 0, only children of that PID are killed.
    cloudflared.exe is always checked (it may be a grandchild).

    CRITICAL: must exclude THIS process (the watchdog itself, which is
    also a pythonw3.12.exe) — otherwise the cleanup kills the watchdog.
    """
    my_pid = os.getpid()
    child_pids = set()

    # Step 1: Find direct children of the dead guardian.
    # 2026-11-18: psutil ppid scan instead of wmic (removed from Win11
    # 24H2+ — the old call found NOTHING, so orphaned uvicorn/cloudflared
    # children of a dead guardian were never cleaned up).
    if parent_pid > 0:
        try:
            for proc in psutil.process_iter(["pid", "ppid"]):
                try:
                    if proc.info["ppid"] == parent_pid:
                        child_pids.add(proc.info["pid"])
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        except Exception as e:
            log(f"Warning: could not find children of PID {parent_pid}: {e}")

    # Step 2: Kill found children (these are definitely orphans)
    for pid in child_pids:
        if pid == my_pid:
            continue
        try:
            sp.run(
                ["taskkill", "/F", "/PID", str(pid)],
                capture_output=True, text=True, timeout=5,
                creationflags=NO_WINDOW,
            )
            log(f"Killed orphan child PID={pid} of dead guardian {parent_pid}")
        except Exception as e:
            log(f"Warning: failed to kill orphan PID={pid}: {e}")

    # Step 3: Kill orphan cloudflared.exe — only those whose parent is dead
    # (PID 0/1 on Windows means parent exited) or the dead guardian itself.
    # Skip if parent_pid is 0 (startup, no known dead guardian).
    if parent_pid > 0:
        try:
            # 2026-11-18: psutil instead of wmic (removed from Win11 24H2+).
            for proc in psutil.process_iter(["pid", "ppid", "name"]):
                try:
                    if (proc.info["name"] or "").lower() != "cloudflared.exe":
                        continue
                    pid_cf = proc.info["pid"]
                    ppid_cf = proc.info["ppid"]
                    is_orphan = ppid_cf in (0, 1, parent_pid)
                    if pid_cf != my_pid and pid_cf not in child_pids and is_orphan:
                        proc.kill()
                        log(f"Killed orphan cloudflared PID={pid_cf} (parent={ppid_cf})")
                except (psutil.NoSuchProcess, psutil.AccessDenied):
                    continue
        except Exception as e:
            log(f"Warning: orphan cloudflared cleanup error: {e}")


# --- Signal handling ---
_running = True


def _stop(signum, frame):
    global _running
    log(f"Received signal {signum}, stopping watchdog")
    _running = False


signal.signal(signal.SIGINT, _stop)
signal.signal(signal.SIGTERM, _stop)


# --- Main loop ---
def main():
    # Layer 3 (single-instance guard 2026-09-26): atomic PID file write.
    # If another watchdog already wrote the file (e.g. start_guardian.bat
    # was launched twice), refuse to start a second watchdog instead of
    # silently overwriting the first watchdog's PID. Without this, last-writer-wins
    # makes the "loser" watchdog invisible to itself and to operators.
    if not write_pid_atomic(WATCHDOG_PID_FILE, os.getpid()):
        existing_pid = read_pid_file(WATCHDOG_PID_FILE)
        log(f"FATAL: another watchdog already running (PID {existing_pid} "
            f"per {WATCHDOG_PID_FILE}). Refusing to start a second one.")
        sys.exit(2)

    log(f"Watchdog started, our PID={os.getpid()}")
    log(f"Monitoring {GUARDIAN_SCRIPT} every {POLL_INTERVAL}s")

    # On startup: clean up any orphan pythonw/cloudflared from a previous run
    # whose parent guardian died. Without this, the new guardian sees the
    # ports as busy and keeps restarting its own children in a loop.
    log("Cleaning up orphan processes from previous runs...")
    stale_pid = read_pid_file(GUARDIAN_PID_FILE) or 0
    # SAFETY 2026-09-29: Re-verify stale_pid is DEAD before killing its
    # children. Without this check, watchdog startup kills the LIVE
    # children of an alive guardian (e.g. when watchdog itself crashed
    # and restarted while the guardian + app_8002 kept serving traffic).
    # Hit on 2026-09-29 23:03 — fresh watchdog killed PID 253484 (healthy
    # 8002) and PID 213488 (healthy cloudflared) of still-running
    # guardian 273392. Root cause: _kill_orphans() trusts its parent_pid
    # argument without verifying it.
    if stale_pid > 0 and is_process_alive(stale_pid):
        log(f"Guardian PID={stale_pid} is still alive — skipping orphan cleanup")
        stale_pid = 0
    _kill_orphans(stale_pid)
    # Also kill any orphan guardian.py processes (zombie prevention) —
    # but NEVER the live guardian we are about to adopt. 2026-11-18:
    # this call used to run with no exclude_pid; it was accidentally
    # harmless while wmic was missing (no-op), but with the psutil fix
    # it would kill the healthy guardian on every watchdog startup.
    adopt_pid = read_pid_file(GUARDIAN_PID_FILE) or 0
    if adopt_pid and is_process_alive(adopt_pid):
        _kill_orphan_guardians(exclude_pid=adopt_pid)
    else:
        _kill_orphan_guardians()
    time.sleep(2)  # Let the OS release the ports

    # If guardian is already running, adopt it; otherwise launch fresh.
    # IMPORTANT: do NOT remove the PID file when stale — we'll let the
    # main loop do that and write a fresh one when the new guardian
    # announces itself.
    current_pid = read_pid_file(GUARDIAN_PID_FILE)
    if current_pid and is_process_alive(current_pid):
        log(f"Adopting existing guardian PID={current_pid}")
    else:
        if current_pid:
            log(f"Stale guardian PID={current_pid} (process dead). Launching fresh...")
        else:
            log("No guardian PID file. Launching fresh...")
        new_pid = launch_guardian()
        if new_pid == 0:
            log("FATAL: could not launch guardian on first attempt; exiting")
            sys.exit(1)
        time.sleep(3)
        current_pid = read_pid_file(GUARDIAN_PID_FILE) or new_pid

    respawn_times = []  # timestamps of recent respawns (last hour)
    last_orphan_scan = 0  # timestamp of last periodic orphan scan
    ORPHAN_SCAN_INTERVAL = 300  # scan for orphan guardians every 5 minutes

    try:
        while _running:
            time.sleep(POLL_INTERVAL)

            if is_guardian_intentionally_stopped():
                log("Guardian intentionally stopped (inhibit file set). Exiting watchdog.")
                break

            # Periodic orphan guardian scan (every 5 min)
            # Catches zombies spawned by self-respawn or Task Scheduler
            now_scan = time.time()
            if now_scan - last_orphan_scan >= ORPHAN_SCAN_INTERVAL:
                last_orphan_scan = now_scan
                orphans = _kill_orphan_guardians(exclude_pid=current_pid or 0)
                if orphans > 0:
                    log(f"Periodic scan: killed {orphans} orphan guardian(s)")

            if pid_file_is_stale():
                # Either PID file is missing, or its PID points to a dead process.
                # This is NOT a stop signal — we always attempt a relaunch.
                now = time.time()
                respawn_times = [t for t in respawn_times if now - t < 3600]
                if len(respawn_times) >= MAX_RESPAWNS_PER_HOUR:
                    log(f"ERROR: Guardian has died {len(respawn_times)} times in the last hour. "
                        f"Refusing to respawn — manual intervention required.")
                    # Push cho operator trước khi thoát — đây là kịch bản
                    # "chết im lặng" (mọi tầng tự động đều đã dừng).
                    # Sync (watchdog sắp exit, thread daemon sẽ bị nuốt).
                    if operator_alert is not None:
                        try:
                            operator_alert.send(
                                "🔴 Watchdog chạm cap respawn — guardian chết dồn dập",
                                f"Guardian chết {len(respawn_times)} lần trong giờ qua "
                                f"(cap {MAX_RESPAWNS_PER_HOUR}/giờ). Watchdog ngừng respawn, "
                                f"mọi tự động dừng — cần can thiệp thủ công. "
                                f"Xem logs/guardian.log + logs/guardian.watchdog.crash.log",
                                operator_alert.TYPE_WATCHDOG_CAP,
                            )
                        except Exception:
                            pass
                    break

                if current_pid:
                    log(f"Guardian (PID={current_pid}) is DEAD. Respawning...")
                else:
                    log(f"Guardian PID file missing/stale. Relaunching guardian...")
                respawn_times.append(now)

                # Clean up any orphan children of the previous (dead) guardian
                # (Windows doesn't auto-kill children when parent dies)
                _kill_orphans(current_pid or 0)
                # Also kill any orphan guardian.py processes (zombie prevention)
                _kill_orphan_guardians()
                time.sleep(2)

                current_pid = launch_guardian()
                if current_pid:
                    # Wait a bit for guardian to write its PID file
                    time.sleep(3)
                    pid_from_file = read_pid_file(GUARDIAN_PID_FILE)
                    if pid_from_file and is_process_alive(pid_from_file):
                        current_pid = pid_from_file
                        log(f"New guardian alive, PID={current_pid}")
                    else:
                        log(f"WARNING: launched PID {current_pid} but guardian.pid not yet valid")

    finally:
        try:
            os.remove(WATCHDOG_PID_FILE)
        except OSError:
            pass
        log("Watchdog exiting")


if __name__ == "__main__":
    main()
