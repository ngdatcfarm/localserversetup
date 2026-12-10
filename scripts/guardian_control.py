"""
CFarm Guardian Control Panel
============================
CLI and control interface for Guardian v3.

Usage:
  python guardian_control.py <command>

Commands:
  start              Start guardian in foreground
  stop               Stop guardian gracefully
  restart            Restart all services (creates inhibit)
  status             Show status of all services
  dev on             Enable development mode
  dev off            Disable development mode
  dev status         Check if development mode is active
  log [n]            Show last n lines of log (default 20)
  service <name> restart   Restart specific service (kill listener thật;
                           guardian respawn — cloudflared dùng marker)
  service <name> stop      Stop specific service (cảnh báo nếu guardian sẽ dựng lại)
  service <name> start     Start specific service (chờ guardian respawn, hoặc
                           spawn trực tiếp khi guardian chết / dev-mode)
  service <name> status    Status of one service
  health            Run health checks now
  watch             Monitor status in real-time (Ctrl+C to exit)
"""

import subprocess
import time
import urllib.request
import urllib.error
import socket
import json
import os
import sys
import signal
from pathlib import Path
from datetime import datetime

import psutil

# Console mặc định cp1258 không in nổi tiếng Việt/arrow → UnicodeEncodeError
# giữa chừng cmd (10/12: crash ngay dòng "Guardian còn sống"). Ép UTF-8,
# errors=replace để không bao giờ chết vì encoding nữa.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ══════════════════════════════════════════════════════════════════════════════
# Paths
# ══════════════════════════════════════════════════════════════════════════════

APP_DIR = os.environ.get("APP_DIR", r"E:\cfarm")
LOG_DIR = os.environ.get("LOG_DIR", r"E:\cfarm\logs")
CLOUDFLARED_PATH = os.environ.get("CLOUDFLARED_PATH", os.path.join(APP_DIR, "cloudflared.exe"))
TUNNEL_TOKEN = os.environ.get("CLOUDFLARE_TUNNEL_TOKEN", "")

LOCAL_HEALTH_8002 = os.environ.get("HEALTH_8002", "http://localhost:8002/health")
TUNNEL_PUBLIC_URL = os.environ.get("TUNNEL_PUBLIC_URL", "https://doihong.io.vn")
METRICS_URL = os.environ.get("METRICS_URL", "http://localhost:2000/api/status")

LOG_FILE = os.path.join(LOG_DIR, "guardian.log")
PID_FILE = os.path.join(LOG_DIR, "guardian.pid")
# guardian.py (B4) đọc LOG_DIR/guardian.inhibit — path ROOT là decoy khiến
# panel báo DEV/WRK sai và cmd_service nhầm dev-mode (12/2026 fix).
INHIBIT_FILE = os.path.join(LOG_DIR, "guardian.inhibit")
CONFIG_FILE = os.path.join(LOG_DIR, "guardian.conf")

# ══════════════════════════════════════════════════════════════════════════════
# Service Definitions
# ══════════════════════════════════════════════════════════════════════════════

SERVICES = [
    {"name": "app_8002", "exe": None, "port": 8002, "type": "http"},
    {"name": "cloudflared", "exe": "cloudflared.exe", "port": None, "type": "tunnel"},
]

# ══════════════════════════════════════════════════════════════════════════════
# Helpers
# ══════════════════════════════════════════════════════════════════════════════

def green(text): return f"\033[92m{text}\033[0m"
def red(text): return f"\033[91m{text}\033[0m"
def yellow(text): return f"\033[93m{text}\033[0m"
def cyan(text): return f"\033[96m{text}\033[0m"
def bold(text): return f"\033[1m{text}\033[0m"

# ASCII-safe status icons (Windows console compatibility)
OK_ICON = "[OK]"
ERR_ICON = "[X]"
WARN_ICON = "[!]"

def print_header(text):
    print(f"\n{'='*60}")
    print(bold(text))
    print('='*60)

def is_guardian_running():
    """Check if guardian is running (psutil — pipe-free, xem deadlock
    check_process 10/12: powershell subprocess từng làm treo cả monitor loop).

    Verifies the PID in logs/guardian.pid points to an actual live process,
    not just that the file exists.
    """
    pid = get_guardian_pid()
    if pid is None or pid <= 0:
        return False
    if not psutil.pid_exists(pid):
        return False
    try:
        # pid_exists có thể dính PID reuse — xác minh đúng script.
        cl = " ".join(psutil.Process(pid).cmdline() or [])
        return "guardian.py" in cl
    except psutil.Error:
        return False


def listener_pid(port):
    """PID của process ĐANG LISTEN trên port (psutil.net_connections).
    Đây là ground truth — nhiều process có cmdline giống nhau nhưng chỉ một
    giữ socket (bẫy stale-listener 09/12)."""
    for c in psutil.net_connections('tcp'):
        if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port:
            return c.pid
    return None

def get_guardian_pid():
    try:
        with open(PID_FILE, "r") as f:
            return int(f.read().strip())
    except:
        return None

def check_http(port, path="/health", timeout=3):
    try:
        url = f"http://localhost:{port}{path}"
        req = urllib.request.Request(url)
        req.add_header("User-Agent", "Guardian-Control/1.0")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except urllib.error.URLError as e:
        return False, str(e.reason)
    except socket.timeout:
        return False, "Timeout"
    except Exception as e:
        return False, str(e)

def check_process(name):
    """psutil thay powershell-subprocess (10/12) — cùng lý do deadlock như
    check_process trong guardian.py. Khớp cả tên có/không đuôi .exe."""
    try:
        low = name.lower()
        target = low if low.endswith('.exe') else low + '.exe'
        count = sum(1 for p in psutil.process_iter(['name'])
                    if (n := (p.info['name'] or '').lower()) in (low, target))
        return count > 0, f"{count} instance(s)"
    except Exception as e:
        return False, str(e)

def check_tunnel_external(timeout=10):
    try:
        req = urllib.request.Request(TUNNEL_PUBLIC_URL)
        req.add_header("User-Agent", "Guardian-Control/1.0")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return True, f"OK (HTTP {resp.status})"
    except urllib.error.HTTPError as e:
        if e.code in (530, 502, 522, 504):
            return False, f"Tunnel error {e.code}"
        return e.code < 500, f"HTTP {e.code}"
    except urllib.error.URLError as e:
        return False, f"URLError: {e.reason}"
    except socket.timeout:
        return False, "Timeout"
    except Exception as e:
        return False, str(e)

def check_tunnel_process():
    return check_process("cloudflared")

def get_service_status(svc):
    """Get status dict for a service."""
    name = svc["name"]
    port = svc["port"]
    exe = svc["exe"]
    stype = svc["type"]

    status = {"name": name, "running": False, "health": False, "details": ""}

    if stype == "http" and port:
        running, msg = check_http(port, "/health")
        status["running"] = running
        status["health"] = running
        status["details"] = msg
    elif stype == "tunnel":
        # Check external URL (most important)
        ext_ok, ext_msg = check_tunnel_external()
        proc_ok, proc_msg = check_tunnel_process()
        status["running"] = proc_ok
        status["health"] = ext_ok
        status["details"] = f"URL: {ext_msg} | Process: {proc_msg}"

    return status

def get_all_status():
    """Get status of all services."""
    return [get_service_status(svc) for svc in SERVICES]

# ══════════════════════════════════════════════════════════════════════════════
# Control Commands
# ══════════════════════════════════════════════════════════════════════════════

def cmd_start():
    """Start guardian."""
    print_header("Starting Guardian")

    if is_guardian_running():
        pid = get_guardian_pid()
        print(red(f"Guardian already running (PID {pid})"))
        return

    if not os.path.exists(LOG_DIR):
        os.makedirs(LOG_DIR, exist_ok=True)

    guardian_script = os.path.join(os.path.dirname(__file__), "guardian.py")

    print(f"Starting guardian from {guardian_script}...")
    try:
        proc = subprocess.Popen(
            [sys.executable, guardian_script],
            cwd=os.path.dirname(os.path.dirname(__file__)),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP if hasattr(subprocess, 'CREATE_NEW_PROCESS_GROUP') else 0,
        )
        time.sleep(1)
        if is_guardian_running():
            print(green(f"Guardian started (PID {get_guardian_pid()})"))
        else:
            print(yellow("Guardian may have started but PID not found"))
    except Exception as e:
        print(red(f"Failed to start guardian: {e}"))

def cmd_stop():
    """Stop guardian."""
    print_header("Stopping Guardian")

    if not is_guardian_running():
        print(yellow("Guardian not running"))
        return

    pid = get_guardian_pid()
    print(f"Sending SIGTERM to PID {pid}...")

    try:
        os.kill(pid, signal.SIGTERM)
        # Wait for graceful shutdown
        for i in range(10):
            time.sleep(0.5)
            if not is_guardian_running():
                print(green("Guardian stopped"))
                return
        print(yellow("Guardian did not stop gracefully, killing..."))
        # On Windows, use taskkill for SIGKILL equivalent
        subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True)
        time.sleep(1)
        print(green("Guardian killed"))
    except Exception as e:
        print(red(f"Error stopping guardian: {e}"))

def cmd_restart():
    """Restart all services with inhibit."""
    print_header("Restarting All Services")

    # Create inhibit file
    Path(INHIBIT_FILE).touch()
    print(f"Created {INHIBIT_FILE} - services will not auto-restart")

    # Stop all services via guardian
    if is_guardian_running():
        pid = get_guardian_pid()
        print(f"Sending stop signal to guardian (PID {pid})...")
        os.kill(pid, signal.SIGTERM)
        time.sleep(2)

    # Note: Services keep running because we created inhibit file
    print(green("Services keep running (inhibit active)"))
    print("To restart services manually:")
    print("  1. net stop farm_server (or restart from app)")
    print("  2. net start farm_server")
    print(f"  3. rm {INHIBIT_FILE} to re-enable auto-restart")

def cmd_status():
    """Show status of all services."""
    print_header("Service Status")

    guardian_pid = get_guardian_pid()
    if is_guardian_running():
        print(f"Guardian: {green('RUNNING')} (PID {guardian_pid})")
    elif guardian_pid is not None:
        # PID file exists but the process is dead — STALE.
        # This was previously silently reported as "NOT RUNNING" with no
        # hint that a stale PID file existed; operators couldn't tell
        # why cmd_start() thought guardian wasn't running. Auto-clean
        # so subsequent calls don't trip over the same stale state.
        print(f"Guardian: {red('NOT RUNNING')} "
              f"{yellow(f'(stale PID file: PID {guardian_pid} is dead)')}")
        try:
            os.remove(PID_FILE)
            print(f"  {cyan('->')} Removed stale {PID_FILE}")
        except OSError as e:
            print(f"  {yellow('Could not remove stale PID file:')} {e}")
    else:
        print(f"Guardian: {red('NOT RUNNING')} (no PID file)")

    dev_mode = os.path.exists(INHIBIT_FILE)
    if dev_mode:
        print(f"Mode: {yellow('DEVELOPMENT')} (auto-restart disabled)")
    else:
        print(f"Mode: {cyan('WORK')} (auto-restart enabled)")

    print()
    print(bold("Services:"))
    print("-" * 50)

    for svc_status in get_all_status():
        name = svc_status["name"]
        running = svc_status["running"]
        health = svc_status["health"]
        details = svc_status["details"]

        if running and health:
            status_icon = green(OK_ICON)
            status_text = green("HEALTHY")
        elif running and not health:
            status_icon = yellow(WARN_ICON)
            status_text = yellow("DEGRADED")
        else:
            status_icon = red(ERR_ICON)
            status_text = red("DOWN")

        print(f"\n{status_icon} {bold(name)}: {status_text}")
        print(f"  Running: {green('Yes') if running else red('No')}")
        print(f"  Health: {status_text}")
        print(f"  Details: {details}")

def cmd_dev(cmd_type):
    """Toggle development mode."""
    print_header("Development Mode Control")

    if cmd_type == "on":
        Path(INHIBIT_FILE).touch()
        print(f"Created {INHIBIT_FILE}")
        print(yellow("Development mode ENABLED - auto-restart DISABLED"))
        print("Services will NOT be auto-restarted if they fail.")
        print("This allows manual restart without guardian interference.")

    elif cmd_type == "off":
        if os.path.exists(INHIBIT_FILE):
            os.remove(INHIBIT_FILE)
            print(f"Removed {INHIBIT_FILE}")
        print(green("Development mode DISABLED - auto-restart ENABLED"))
        print("Services will be auto-restarted if they fail.")

    elif cmd_type == "status":
        if os.path.exists(INHIBIT_FILE):
            print(yellow("Development mode: ACTIVE"))
            print("Auto-restart: DISABLED")
            try:
                with open(INHIBIT_FILE, "r") as f:
                    reason = f.read().strip()
                    if reason:
                        print(f"Reason: {reason}")
            except:
                pass
        else:
            print(green("Development mode: INACTIVE"))
            print("Auto-restart: ENABLED")

def cmd_log(lines=20):
    """Show last n lines of log."""
    print_header(f"Last {lines} Log Lines")

    if not os.path.exists(LOG_FILE):
        print(f"Log file not found: {LOG_FILE}")
        return

    try:
        with open(LOG_FILE, "r") as f:
            all_lines = f.readlines()
            last_lines = all_lines[-lines:]

        for line in last_lines:
            line = line.rstrip()
            if "[ERROR]" in line or "[CRITICAL]" in line:
                print(red(line))
            elif "[WARNING]" in line:
                print(yellow(line))
            elif "[INFO]" in line:
                print(line)
            else:
                print(line)
    except Exception as e:
        print(red(f"Error reading log: {e}"))

# ══════════════════════════════════════════════════════════════════════════════
# Real service control (10/12) — trước đây start/stop/restart chỉ IN hướng dẫn.
# Nguyên tắc: guardian còn sống thì NÓ là chủ sở hữu process (svc.proc +
# port-holder force-kill + app-lock). Control panel không spawn chồng lấn —
# chỉ kill listener thật và để guardian respawn; spawn trực tiếp chỉ khi
# guardian chết hoặc dev-mode inhibit (guardian đang đứng nhìn).
# ══════════════════════════════════════════════════════════════════════════════

def _svc_current(svc):
    """(alive, detail) — port listener PID cho app, image count cho exe."""
    if svc["port"]:
        pid = listener_pid(svc["port"])
        return (pid is not None, f"PID {pid}" if pid else f"port {svc['port']} trống")
    return check_process(svc["exe"])


def _wait_gone(svc, timeout=20):
    """Chờ port trống / hết instance SAU kill. psutil.kill() chỉ GUARD tiến
    trình — socket LISTEN còn hiển thị PID cũ vài giây. 12/2026 bug live:
    restart poll ngay → 'HEALTHY (PID <vừa giết>' giả, process thật chết sau
    đó, app nằm không tới tick guardian kế tiếp. Phải thấy CHẾT rồi mới được
    tính Sống lại."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        alive, _ = _svc_current(svc)
        if not alive:
            return True
        time.sleep(1)
    return False


def _wait_alive(svc, timeout=90):
    deadline = time.time() + timeout
    detail = ""
    while time.time() < deadline:
        if svc["port"]:
            pid = listener_pid(svc["port"])
            if pid is not None:
                # PID mới là chưa đủ — app chỉ thật sự dậy khi /health 200
                h_ok, h_msg = check_http(svc["port"], "/health")
                if h_ok:
                    return True, f"PID {pid}, /health 200"
                detail = f"PID {pid} chờ /health ({h_msg})"
            else:
                detail = f"port {svc['port']} trống"
        else:
            alive, detail = check_process(svc["exe"])
            if alive:
                return True, detail
        time.sleep(3)
    return False, detail


def _spawn_direct(svc):
    """Giống hệt cách guardian.py spawn: uvicorn command, log files,
    CREATE_NO_WINDOW, CFARM_MQTT_CLIENT_ID per-port."""
    name = svc["name"]
    if name == "app_8002":
        try:
            with socket.create_connection(("localhost", 5432), timeout=2):
                pass
        except OSError:
            print(red("DB localhost:5432 không tới được — spawn sẽ chết loop. "
                      "Dựng Docker trước (docker-compose up -d)."))
            return False
        cmd = [sys.executable, "-m", "uvicorn", "src.server.main:app",
               "--host", "0.0.0.0", "--port", "8002"]
        env = dict(os.environ, CFARM_MQTT_CLIENT_ID="cfarm_app_8002")
    elif name == "cloudflared":
        if not TUNNEL_TOKEN:
            print(red("CLOUDFLARE_TUNNEL_TOKEN trống trong env — không tự spawn "
                      "cloudflared được; chạy qua guardian/start_guardian.bat."))
            return False
        cmd = [CLOUDFLARED_PATH, "tunnel", "run", "--token", TUNNEL_TOKEN]
        env = dict(os.environ)
    else:
        print(red(f"Không biết cách spawn {name}"))
        return False

    flags = 0
    for f in ("CREATE_NEW_PROCESS_GROUP", "CREATE_NO_WINDOW"):
        if hasattr(subprocess, f):
            flags |= getattr(subprocess, f)
    out = open(os.path.join(LOG_DIR, f"{name}.stdout.log"), "ab")
    err = open(os.path.join(LOG_DIR, f"{name}.stderr.log"), "ab")
    try:
        subprocess.Popen(cmd, cwd=APP_DIR, env=env, stdout=out, stderr=err,
                         creationflags=flags)
    except OSError as e:
        print(red(f"Spawn thất bại: {e}"))
        return False
    print(f"Spawned {name} (detached, guardian ngoài cuộc — ghi log vào "
          f"logs/{name}.*.log)")
    return True


def _kill_service(svc):
    """Kill đúng ground-truth: PID LISTEN trên port (KHÔNG kill theo tên —
    bẫy stale-listener 09/12); exe-service thì kill theo image."""
    killed = []
    if svc["port"]:
        pid = listener_pid(svc["port"])
        if pid:
            try:
                psutil.Process(pid).kill()
                killed.append(pid)
            except psutil.Error as e:
                print(red(f"Không kill được PID {pid}: {e}"))
    else:
        img = svc["exe"].lower()
        for p in psutil.process_iter(['pid', 'name']):
            try:
                if (p.info['name'] or '').lower() == img:
                    p.kill()
                    killed.append(p.info['pid'])
            except psutil.Error:
                pass
    return killed


def cmd_service(name, action):
    """Control specific service."""
    print_header(f"Service {name}: {action}")

    svc = None
    for s in SERVICES:
        if s["name"] == name:
            svc = s
            break

    if not svc:
        print(red(f"Unknown service: {name}"))
        print("Available services: " + ", ".join([s["name"] for s in SERVICES]))
        return

    guardian_alive = is_guardian_running()
    dev_mode = os.path.exists(INHIBIT_FILE)

    if action == "restart":
        if name == "cloudflared" and guardian_alive and not dev_mode:
            # Marker phải nằm đúng LOG_DIR — guardian đọc LOG_DIR/cloudflared.restart,
            # touch ở CWD trước đây là escape hatch gãy (không bao giờ được đọc).
            marker = Path(LOG_DIR) / "cloudflared.restart"
            marker.touch()
            print(f"Restart signal sent → {marker}")
            _wait_gone(svc, timeout=45)   # guardian stop+start — chờ thấy chết trước
            ok, detail = _wait_alive(svc, timeout=90)
            # marker khiến guardian stop+start; detail chỉ mang tính tham khảo
            print(green(f"cloudflared restarted ({detail})") if ok else yellow(f"chưa thấy instance: {detail}"))
            return
        alive, detail = _svc_current(svc)
        if alive:
            killed = _kill_service(svc)
            print(f"Killed: {', '.join(map(str, killed)) or '—'}")
            _wait_gone(svc, timeout=20)
        if guardian_alive and not dev_mode:
            print("Guardian còn sống → chờ nó respawn...")
        elif not _spawn_direct(svc):
            return
        ok, detail = _wait_alive(svc, timeout=90)
        print(green(f"{name} HEALTHY ({detail})") if ok
              else red(f"{name} chưa lên sau 90s ({detail}) — xem logs/guardian.log"))

    elif action == "start":
        alive, detail = _svc_current(svc)
        if alive:
            print(green(f"{name} đang chạy rồi ({detail})"))
            return
        if guardian_alive and not dev_mode:
            print("Guardian còn sống → chờ tick respawn (~30-45s)...")
            ok, detail = _wait_alive(svc, timeout=90)
            if not ok:
                print(yellow(f"Guardian chưa respawn ({detail}) — có thể DB gate: "
                             f"docker-compose up -d, hoặc 'dev on' rồi start lại"))
            else:
                print(green(f"{name} HEALTHY ({detail})"))
            return
        if not _spawn_direct(svc):
            return
        ok, detail = _wait_alive(svc, timeout=120)
        print(green(f"{name} đã lên ({detail})") if ok
              else red(f"{name} chưa healthy sau 120s ({detail}) — xem logs/{name}.stderr.log"))

    elif action == "stop":
        alive, detail = _svc_current(svc)
        if not alive:
            print(yellow(f"{name} không chạy ({detail})"))
            return
        if guardian_alive and not dev_mode:
            print(yellow("Guardian đang sống + WORK mode → nó sẽ respawn "
                         f"{name} trong ~30s. Muốn stop thật: "
                         "'python scripts/guardian_control.py dev on' trước."))
            print("Vẫn kill bây giờ (guardian sẽ dựng lại)...")
        killed = _kill_service(svc)
        print(f"Killed: {', '.join(map(str, killed)) or '—'}")
        if _wait_gone(svc, timeout=15):
            print(green(f"{name} đã chết hẳn (port/instance trống)"))
        else:
            print(red(f"{name} vẫn còn sống sau 15s — kill chưa dứt điểm"))

    elif action == "status":
        status = get_service_status(svc)
        print(f"Name: {status['name']}")
        print(f"Running: {status['running']}")
        print(f"Health: {status['health']}")
        print(f"Details: {status['details']}")

    else:
        print(red(f"Hành động lạ: {action} (start|stop|restart|status)"))

def cmd_health():
    """Run health checks now."""
    print_header("Health Check Results")
    print()

    results = get_all_status()
    all_healthy = True

    for status in results:
        icon = green(OK_ICON) if status["health"] else red(ERR_ICON)
        print(f"{icon} {bold(status['name'])}: {status['details']}")
        if not status["health"]:
            all_healthy = False

    print()
    if all_healthy:
        print(green("All services HEALTHY"))
    else:
        print(yellow("Some services DEGRADED or DOWN"))

def cmd_watch():
    """Monitor status in real-time."""
    print_header("Monitoring Services (Ctrl+C to exit)")
    print()

    try:
        while True:
            # Clear line and go to beginning
            print("\r", end="", flush=True)

            timestamp = datetime.now().strftime("%H:%M:%S")
            statuses = get_all_status()

            summary = []
            for s in statuses:
                if s["health"]:
                    summary.append(green(OK_ICON))
                else:
                    summary.append(red(ERR_ICON))

            dev_marker = yellow("DEV") if os.path.exists(INHIBIT_FILE) else cyan("WRK")
            guardian_marker = green("G") if is_guardian_running() else red("G")

            print(f"[{timestamp}] {guardian_marker} {dev_marker} | " + " ".join(summary) + "    ", end="", flush=True)

            time.sleep(2)

    except KeyboardInterrupt:
        print()
        print(green("\nStopped monitoring"))

# ══════════════════════════════════════════════════════════════════════════════
# Main
# ══════════════════════════════════════════════════════════════════════════════

def main():
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(1)

    cmd = sys.argv[1].lower()
    arg = sys.argv[2] if len(sys.argv) > 2 else None

    commands = {
        "start": cmd_start,
        "stop": cmd_stop,
        "restart": cmd_restart,
        "status": cmd_status,
        "dev": lambda: cmd_dev(arg) if arg else cmd_status(),
        "log": lambda: cmd_log(int(arg) if arg else 20),
        "service": lambda: cmd_service(sys.argv[2] if len(sys.argv) > 2 else "", sys.argv[3] if len(sys.argv) > 3 else "") if len(sys.argv) > 3 else (print("Usage: python guardian_control.py service <name> <action>"), sys.exit(1)),
        "health": cmd_health,
        "watch": cmd_watch,
        "help": lambda: print(__doc__),
    }

    if cmd == "service" and len(sys.argv) < 4:
        print("Usage: python guardian_control.py service <name> <restart|stop|start|status>")
        sys.exit(1)

    if cmd not in commands:
        print(red(f"Unknown command: {cmd}"))
        print("Commands: " + ", ".join(commands.keys()))
        sys.exit(1)

    commands[cmd]()

if __name__ == "__main__":
    main()
