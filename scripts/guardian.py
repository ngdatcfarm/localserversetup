"""
CFarm Guardian - Unified Process Supervisor v4
==============================================
Monitors and restarts all critical services:
  1. App on port 8002 (management)
  2. Cloudflared tunnel
(Branding app_8003 — ngừng từ 2026-09-26, gỡ khỏi kế hoạch monitor 2026-12-10.)

Features:
- Configurable from environment variables
- Time-windowed restart limit (prevents crash loops)
- 2-phase termination (graceful + force kill)
- Dependency-aware restart order (apps restart before cloudflared)
- Dependency gate: defers app start while the database port is unreachable,
  so a Docker/WSL hang doesn't burn the restart budget on doomed spawns
- Development mode with inhibit file
- Manual-restart window = gate 3 miss liên tiếp (~90s ở HEALTH_INTERVAL=30).
  (GRACE_PERIOD cũ là dead config — nhánh failure_count==1 không bao giờ chạy
  sau gate này; đã gỡ 2026-12-10.)
- Log rotation
- Self-supervision via PID file
- Hung process detection (port listening but unresponsive)
- CloseWait connection monitoring with auto-recovery
- Force kill by port/PID for hung services

Environment Variables:
  GUARDIAN_HUNG_KILL=true           Enable/disable hung process force kill
  HUNG_TIMEOUT_THRESHOLD=3          Consecutive timeouts before hung detection
  CLOSEWAIT_THRESHOLD=10            CloseWait connections to trigger force kill
  DB_HOST / DB_PORT                 Database dependency gate (default localhost:5432)
  DB_PROBE_TIMEOUT=2.0              Seconds to wait on the DB connect probe
  DB_PROBE_CACHE=30                 Seconds to cache a probe result

Usage:
  python guardian.py           # Start guardian
  python guardian.py stop     # Stop guardian
  python guardian.py restart  # Restart all services
  touch guardian.inhibit      # Enable development mode (prevent auto-restart)
  rm guardian.inhibit        # Disable development mode
"""

import subprocess
import time

# Suppress console window flash when shelling out to console apps (powershell,
# taskkill). Each call briefly allocates a new conhost.exe which the user sees
# as a flashing terminal window. With CREATE_NO_WINDOW the new console is
# suppressed. Also added to subprocess.Popen calls for service starts.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
import urllib.request
import urllib.error
import logging
import ssl
import sys
import os
import signal
import json
import threading
import socket
# 2026-11-18: psutil replaces wmic for process enumeration. WMIC was
# removed from Windows 11 24H2+ (build 26200) — the old wmic calls raised
# WinError 2 and silently did nothing, disabling orphan-guardian cleanup.
import psutil
from datetime import datetime
from pathlib import Path
from logging.handlers import RotatingFileHandler
from dataclasses import dataclass, field
from typing import Optional

# Layer 2 (single-instance guard 2026-09-26): import the singleton-enforcement
# helper. _process_lock.py lives next to guardian.py in scripts/. Path
# manipulation handles the case where guardian.py is run directly
# (sys.path[0] = scripts/) vs imported as a module.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    from _process_lock import ProcessLock, LockBusy  # noqa: E402
except ImportError:
    ProcessLock = None  # type: ignore
    LockBusy = None  # type: ignore

# Push alert độc lập (không qua app) — xem scripts/operator_alert.py.
# Import lỗi không được phép làm chết guardian → None, các hook tự bỏ qua.
try:
    import operator_alert  # noqa: E402
except ImportError:
    operator_alert = None  # type: ignore

# ══════════════════════════════════════════════════════════════════════════════
# Configuration (from environment)
# ══════════════════════════════════════════════════════════════════════════════

APP_DIR = os.environ.get("APP_DIR", r"E:\cfarm")
LOG_DIR = os.environ.get("LOG_DIR", r"E:\cfarm\logs")
CLOUDFLARED_PATH = os.environ.get("CLOUDFLARED_PATH", os.path.join(APP_DIR, "cloudflared.exe"))
TUNNEL_TOKEN = os.environ.get("CLOUDFLARE_TUNNEL_TOKEN", "")

# Must be a hostname whose ingress origin is actually alive. It was
# doihong.io.vn, which points at localhost:8002 — a service disabled since
# 2026-09-26 (running it duplicates every BrooderController and writes
# duplicate brooder_power_history rows). Health-checking a deliberately
# dead origin returns 502 forever, so the guardian restarted a perfectly
# healthy cloudflared every ~5 min, tearing down all four QUIC connections
# and briefly dropping the working 8002 route each time.
TUNNEL_PUBLIC_URL = os.environ.get("TUNNEL_PUBLIC_URL", "https://quanly.doihong.io.vn")
METRICS_URL = os.environ.get("METRICS_URL", "http://localhost:2000/api/status")

HEALTH_INTERVAL = int(os.environ.get("HEALTH_INTERVAL", "30"))  # seconds
MAX_RESTARTS_PER_WINDOW = int(os.environ.get("MAX_RESTARTS", "5"))  # max restarts per time window
RESTART_WINDOW_SECONDS = int(os.environ.get("RESTART_WINDOW", "600"))  # 10 minutes window
MAX_GRACEFUL_WAIT = int(os.environ.get("MAX_GRACEFUL_WAIT", "5"))  # seconds to wait for graceful shutdown
FORCE_KILL_DELAY = int(os.environ.get("FORCE_KILL_DELAY", "3"))  # seconds between graceful fail and force kill
STARTUP_DELAY = int(os.environ.get("STARTUP_DELAY", "45"))  # seconds to wait after start before health check
HUNG_TIMEOUT_THRESHOLD = int(os.environ.get("HUNG_TIMEOUT_THRESHOLD", "3"))  # consecutive timeouts to trigger hung detection
CLOSEWAIT_THRESHOLD = int(os.environ.get("CLOSEWAIT_THRESHOLD", "10"))  # closewait connections to trigger force kill
HUNG_KILL_ENABLED = os.environ.get("GUARDIAN_HUNG_KILL", "true").lower() == "true"

LOG_FILE = os.path.join(LOG_DIR, "guardian.log")
PID_FILE = os.path.join(LOG_DIR, "guardian.pid")
# B4: anchor INHIBIT_FILE to LOG_DIR. Previously relative, which made it
# invisible when the watchdog's CWD changed (e.g. Task Scheduler).
INHIBIT_FILE = os.environ.get("INHIBIT_FILE", os.path.join(LOG_DIR, "guardian.inhibit"))
# B3: set by the "stop" CLI before sending SIGTERM. Watchdog checks
# this and refuses to respawn guardian. Removed when cfarm.bat start
# runs (intentional restart clears the intent).
INTENTIONAL_SHUTDOWN_FILE = os.path.join(LOG_DIR, "guardian.intentional_shutdown")
# B6: when this file appears, the supervisor forces a cloudflared
# restart on its next tick and removes the marker. Operator escape hatch.
CLOUDFLARED_RESTART_MARKER = os.path.join(LOG_DIR, "cloudflared.restart")
# Crash-loop detection: how many consecutive immediate deaths before we
# stop restarting and demand manual intervention. Default 5 (~2.5 minutes
# of repeated attempts at 30s HEALTH_INTERVAL). Prevents log spam when
# a service is misconfigured (e.g. missing SSL cert files).
CRASH_LOOP_THRESHOLD = int(os.environ.get("CRASH_LOOP_THRESHOLD", "5"))
# Cooldown retry: when crash-loop locked, make ONE respawn attempt per this many
# seconds instead of refusing forever. 2026-11-26: a transient DNS outage
# (argotunnel.com timeout) tripped the lock and the tunnel stayed dead 2+ days
# even after the network recovered — the lock had no way to heal itself.
CRASH_LOOP_RETRY_SECONDS = int(os.environ.get("CRASH_LOOP_RETRY_SECONDS", "3600"))
# Push alerts cho operator (chống "chết im lặng" — 2026-12-04):
# dịch vụ chết quá N phút mà tự cứu chưa xong → 1 cảnh báo; khóa crash-loop
# kéo dài → nhắc lại mỗi M giờ (dedup 24h trong operator_alert chặn trùng).
APP_DOWN_ALERT_MINUTES = int(os.environ.get("APP_DOWN_ALERT_MINUTES", "15"))
CRASH_LOOP_REMIND_HOURS = int(os.environ.get("CRASH_LOOP_REMIND_HOURS", "24"))

# Dependency gate (2026-10-03). app_8002 cannot start without TimescaleDB.
# That morning the Docker/WSL VM hung 03:58–06:43: dockerd stopped forwarding
# port 5432 while `docker ps` still showed cfarm-db as "Up 3 days". Guardian
# kept spawning app_8002 anyway — ~70 attempts, each one a fresh Python runtime
# plus a 5-minute hang on main.py's 60-retry DB loop, on a host whose RAM was
# already exhausted (that exhaustion is what killed the original process).
# By 06:41 app_8002 had burned its whole restart budget and guardian stopped
# trying; the stack only came back because Docker happened to recover 90s
# before the last process exhausted its retries. Two minutes later it would
# have stayed down until someone intervened by hand.
#
# With this gate an unreachable DB defers the spawn instead of failing it, so
# the budget stays intact for a real crash and the app boots the moment the DB
# answers again. Must match `database:` in config/cameras.yaml.
DB_HOST = os.environ.get("DB_HOST", "localhost")
DB_PORT = int(os.environ.get("DB_PORT", "5432"))
DB_PROBE_TIMEOUT = float(os.environ.get("DB_PROBE_TIMEOUT", "2.0"))
DB_PROBE_CACHE_SECONDS = float(os.environ.get("DB_PROBE_CACHE", "30"))

# ══════════════════════════════════════════════════════════════════════════════
# Ensure directories exist
# ══════════════════════════════════════════════════════════════════════════════

os.makedirs(LOG_DIR, exist_ok=True)

# ══════════════════════════════════════════════════════════════════════════════
# Logging with rotation
# ══════════════════════════════════════════════════════════════════════════════

def setup_logging():
    handler = RotatingFileHandler(
        LOG_FILE,
        maxBytes=1_000_000,  # 1MB per file
        backupCount=5        # Keep 5 backup files
    )
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] [%(name)s] %(message)s",
        handlers=[handler, logging.StreamHandler(sys.stdout)],
    )
    return logging.getLogger("guardian")

log = setup_logging()

# Max size for child process log files before rotation
_CHILD_LOG_MAX_BYTES = int(os.environ.get("CHILD_LOG_MAX_BYTES", str(10 * 1024 * 1024)))  # 10 MB
_CHILD_LOG_BACKUP_COUNT = int(os.environ.get("CHILD_LOG_BACKUP_COUNT", "3"))  # keep 3 backups


def _open_rotated_log(filepath: str):
    """Open a log file for appending, rotating it first if it exceeds the size limit.

    Rotation: file.log → file.log.1 → file.log.2 → file.log.3 (oldest deleted).
    This prevents child process logs from growing unbounded (the original
    app_8002.stderr.log reached 362 MB with no rotation).
    """
    try:
        if os.path.exists(filepath) and os.path.getsize(filepath) >= _CHILD_LOG_MAX_BYTES:
            # Shift existing backups (delete oldest, rename others)
            oldest = f"{filepath}.{_CHILD_LOG_BACKUP_COUNT}"
            if os.path.exists(oldest):
                os.remove(oldest)
            for i in range(_CHILD_LOG_BACKUP_COUNT - 1, 0, -1):
                src = f"{filepath}.{i}"
                dst = f"{filepath}.{i + 1}"
                if os.path.exists(src):
                    os.rename(src, dst)
            os.rename(filepath, f"{filepath}.1")
            log.info(f"Rotated log {os.path.basename(filepath)} (exceeded {_CHILD_LOG_MAX_BYTES // (1024*1024)} MB)")
    except Exception as e:
        log.warning(f"Log rotation failed for {filepath}: {e}")
    return open(filepath, "a")

# ══════════════════════════════════════════════════════════════════════════════
# Service State
# ══════════════════════════════════════════════════════════════════════════════

@dataclass
class Service:
    name: str
    exe: Optional[str] = None          # e.g., "cloudflared.exe" or None if HTTP service
    port: Optional[int] = None         # e.g., 8002 for HTTP check
    check_type: str = "process"        # "process" | "http" | "tunnel" | "https"
    command: Optional[list] = None     # Full command to start the service
    cwd: Optional[str] = None          # Working directory for the command
    proc: Optional[subprocess.Popen] = None
    failure_count: int = 0
    restart_timestamps: list = field(default_factory=list)  # Timestamps of restarts
    startup_time: Optional[float] = None  # Timestamp when service was last started
    hung_count: int = 0  # Consecutive health check timeouts (for hung detection)
    consecutive_misses: int = 0  # B2: gate restart until 3 consecutive misses
    # Crash-loop detection: how many consecutive times this service died
    # before the next health check. Resets to 0 on successful health check.
    # Used to suppress log spam (and eventually stop restarting) when a
    # service is misconfigured (e.g. missing cert files for app_8443_https).
    consecutive_boot_recoveries: int = 0
    # Timestamp of the last cooldown respawn attempt while crash-loop locked.
    # None = lock freshly engaged (no retry scheduled yet).
    crash_loop_last_retry: Optional[float] = None
    # Push-alert state (2026-12-04, chống "chết im lặng"):
    # crash_loop_locked = lock đang bật (đã alert, cần recovery alert).
    # crash_loop_alerted_at = mốc cho nhắc 24h (CRASH_LOOP_REMIND_HOURS).
    # down_since / downtime_alerted = đồng hồ app-down > APP_DOWN_ALERT_MINUTES.
    crash_loop_locked: bool = False
    crash_loop_alerted_at: Optional[float] = None
    down_since: Optional[float] = None
    downtime_alerted: bool = False
    health_url: Optional[str] = None  # B2/P2: override HTTP/HTTPS health URL
    # Dependency gate: this service needs the database to start. When the DB
    # port is refused, spawning is pointless — main.py blocks for 5 minutes on
    # its 60-attempt DB retry loop, then keeps running with no DB and dies on
    # the first query. See is_db_reachable().
    requires_db: bool = False
    # B5: service-level lock. The main loop is single-threaded today, so
    # this lock is defensive — it makes should_restart() / record_restart()
    # atomic under future multi-threaded supervisors (e.g. if the loop is
    # ever parallelised across services). Uncontended locks are essentially
    # free, so the cost is just code clarity.
    _lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    def is_running(self) -> bool:
        if self.proc is None:
            return False
        return self.proc.poll() is None

    def should_restart(self) -> bool:
        """Check if restart is allowed based on time window.
        B5: serialize the read+append+filter under self._lock so two
        supervisor ticks cannot both pass the rate-limit check.
        """
        with self._lock:
            now = time.time()
            # Clean old timestamps outside window
            self.restart_timestamps = [
                t for t in self.restart_timestamps if now - t < RESTART_WINDOW_SECONDS
            ]
            return len(self.restart_timestamps) < MAX_RESTARTS_PER_WINDOW

    def record_restart(self):
        # Append under the same lock that gates should_restart(). Without
        # this, two supervisor ticks can both pass should_restart()'s
        # rate-limit check before either appends — allowing one restart
        # beyond MAX_RESTARTS_PER_WINDOW.
        with self._lock:
            self.restart_timestamps.append(time.time())
        self.failure_count = 0
        self.hung_count = 0  # Reset hung counter on successful restart
        self.consecutive_misses = 0  # B2: reset on successful restart

# ══════════════════════════════════════════════════════════════════════════════
# Service Definitions
# ══════════════════════════════════════════════════════════════════════════════

SERVICES = [
    Service(
        name="app_8002",
        exe=None,
        port=8002,
        check_type="http",
        command=[sys.executable, "-m", "uvicorn", "src.server.main:app", "--host", "0.0.0.0", "--port", "8002"],
        cwd=APP_DIR,
        requires_db=True,  # Giữ lại cổng kiểm tra database gate
    ),
    Service(
        name="cloudflared",
        exe="cloudflared.exe",
        port=None,
        check_type="tunnel",
        command=[CLOUDFLARED_PATH, "tunnel", "run", "--token", TUNNEL_TOKEN],
        cwd=APP_DIR,
    ),
]

# ══════════════════════════════════════════════════════════════════════════════
# Health Check Functions
# ══════════════════════════════════════════════════════════════════════════════

def check_http(port: int, url: str = None, timeout: float = 3.0) -> tuple[bool, str]:
    """Check HTTP(S) health endpoint. Returns (success, message).

    For HTTPS URLs, cert verification is disabled (verify=False equivalent)
    because the cert at E:\\cfarm\\certs\\cert.pem is self-signed.
    """
    if url is None:
        url = f"http://localhost:{port}/health"

    # Detect HTTPS so we can attach an unverified SSL context. Without
    # this, urlopen() would reject the self-signed cert with CERTIFICATE_VERIFY_FAILED.
    ctx = None
    if url.lower().startswith("https://"):
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

    try:
        req = urllib.request.Request(url)
        req.add_header("User-Agent", "Guardian/3.0")
        # Pass `context` for HTTPS; urllib ignores it for HTTP.
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            if resp.status == 200:
                return True, "OK"
            return False, f"HTTP {resp.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except urllib.error.URLError as e:
        return False, f"URLError: {e.reason}"
    except socket.timeout:
        return False, "Timeout"
    except Exception as e:
        return False, str(e)


def check_process(name: str) -> tuple[bool, str]:
    """Check if process is running by name. Returns (success, message).

    psutil thay powershell-subprocess (10/12): subprocess.run(capture_output=True)
    từng DEADLOCK main loop — CPython TimeoutExpired gọi lại communicate() KHÔNG
    timeout, và con cháu (conhost) giữ pipe handle đã kế thừa → read() không bao
    giờ EOF. Bằng chứng 2026-12-10: guardian.log câm 13h, py-spy dump kẹt ở
    Popen._communicate (check_process) → app_8002 chết theo Docker không được
    respawn. Pipe-free nên hết hẳn kelas treo này."""
    try:
        # khớp tên process cả có/không đuôi .exe — psutil trả tên đầy đủ
        low = name.lower()
        target = low if low.endswith('.exe') else low + '.exe'
        count = sum(1 for p in psutil.process_iter(['name'])
                    if (n := (p.info['name'] or '').lower()) in (low, target))
        if count > 0:
            return True, f"Running ({count} instances)"
        return False, "Not running"
    except Exception as e:
        return False, str(e)


def check_tunnel_external(timeout: float = 10.0) -> tuple[bool, str]:
    """Check if tunnel is accessible externally. Returns (success, message)."""
    try:
        req = urllib.request.Request(TUNNEL_PUBLIC_URL)
        req.add_header("User-Agent", "Guardian/3.0")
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


def check_cloudflared_metrics(timeout: float = 5.0) -> tuple[bool, str]:
    """Check cloudflared metrics endpoint. Returns (success, message)."""
    try:
        req = urllib.request.Request(METRICS_URL)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode())
                state = data.get("tunnel", {}).get("state", "unknown")
                connections = data.get("tunnel", {}).get("connections", 0)
                return state == "healthy", f"State={state}, connections={connections}"
    except Exception as e:
        return False, str(e)
    return False, "Metrics unavailable"


def check_service_health(svc: Service) -> tuple[bool, str]:
    """Perform health check based on service type. Returns (success, message)."""
    if svc.check_type in ("http", "https") and (svc.port or svc.health_url):
        # Use /health endpoint consistently for all HTTP(S) services (lightweight).
        # `health_url` (if set) takes precedence — used by app_8443_https which
        # needs HTTPS on a non-default URL form.
        url = svc.health_url or f"http{'s' if svc.check_type == 'https' else ''}://localhost:{svc.port}/health"
        return check_http(svc.port or 0, url)
    elif svc.check_type == "tunnel":
        # Skip tunnel check if token not configured
        if not TUNNEL_TOKEN:
            return True, "OK (no token configured)"
        # Process check TRƯỚC — cloudflared chết là lỗi thật, mọi fail external
        # đều bắt nguồn từ nó, không phải liên đới.
        proc_ok, proc_msg = check_process("cloudflared")
        if not proc_ok:
            return False, f"Cloudflared process: {proc_msg}"

        external_ok, ext_msg = check_tunnel_external()
        if not external_ok:
            # Chống liên đới (ops_debt 2026-12-10): 502/530/522 thường do APP
            # local chết/treo chứ không phải tunnel — edge Cloudflare trả lỗi
            # vì origin không trả lời. Restart cloudflared khỏe mạnh chỉ làm
            # rơi 4 kết nối QUIC + cắt session ingest đang chạy. Nhượng lại
            # cho nhánh app xử lý; tunnel chỉ fail khi app đang HEALTHY mà
            # external vẫn chết.
            app_unhealthy = False
            for a in SERVICES:
                if a.check_type in ("http", "https") and a.port:
                    a_ok, _ = check_http(a.port, a.health_url, timeout=2.0)
                    if not a_ok:
                        app_unhealthy = True
                        break
            if app_unhealthy:
                log.info(f"Tunnel external fail ({ext_msg}) nhưng app local chưa "
                         f"healthy — không tính tunnel fail (collateral)")
                return True, f"External fail '{ext_msg}' attributed to app (collateral)"
            return False, f"Tunnel down: {ext_msg}"

        # Metrics check (informational only)
        metrics_ok, metrics_msg = check_cloudflared_metrics()
        log.debug(f"Tunnel metrics: {metrics_msg}")

        return True, "OK"
    else:
        return check_process(svc.name)


# ══════════════════════════════════════════════════════════════════════════════
# Hung Process Detection & Recovery
# ══════════════════════════════════════════════════════════════════════════════

# Configuration for hung detection — values set from env vars at top of file (lines 79-81)


def check_port_listening(port: int) -> tuple[bool, str]:
    """Check if a port is listening. psutil.net_connections — pipe-free,
    xem lý do ở check_process (deadlock powershell 2026-12-10)."""
    try:
        count = sum(1 for c in psutil.net_connections('tcp')
                    if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port)
        if count > 0:
            return True, f"Listening ({count} listeners)"
        return False, "Not listening"
    except Exception as e:
        return False, str(e)


# Result cache for is_db_reachable(). Guardian ticks every 30s per service,
# and the healthy case must not cost a socket connect on each one.
_db_probe_cache: dict = {"at": 0.0, "ok": True}


def is_db_reachable() -> bool:
    """True if a TCP connection to the database port succeeds.

    Note that this answers a different question than `docker ps`: during the
    2026-10-03 hang the container was healthy but dockerd had stopped
    forwarding the port, so only a real connect tells the truth.

    The result is cached for DB_PROBE_CACHE_SECONDS so a dead DB costs one
    failed connect per 30s window instead of one per service per tick.
    """
    now = time.time()
    if now - _db_probe_cache["at"] < DB_PROBE_CACHE_SECONDS:
        return _db_probe_cache["ok"]
    try:
        with socket.create_connection((DB_HOST, DB_PORT), timeout=DB_PROBE_TIMEOUT):
            reachable = True
    except OSError as e:
        log.warning(f"Database {DB_HOST}:{DB_PORT} unreachable: {e}")
        reachable = False
    _db_probe_cache["at"] = now
    _db_probe_cache["ok"] = reachable
    return reachable


def check_closewait_connections(port: int) -> int:
    """Get count of CloseWait connections for a port (psutil, pipe-free)."""
    try:
        return sum(1 for c in psutil.net_connections('tcp')
                   if c.status == psutil.CONN_CLOSE_WAIT
                   and c.laddr and c.laddr.port == port)
    except Exception:
        return 0


def get_process_by_port(port: int) -> Optional[int]:
    """Get PID of process listening on a port (psutil, pipe-free)."""
    try:
        for c in psutil.net_connections('tcp'):
            if c.status == psutil.CONN_LISTEN and c.laddr and c.laddr.port == port:
                return c.pid
        return None
    except Exception:
        return None


def force_kill_by_pid(pid: int) -> bool:
    """Force kill a process by PID."""
    try:
        psutil.Process(pid).kill()
        return True
    except psutil.NoSuchProcess:
        return True   # đã chết trước khi kill — mục tiêu đạt được
    except Exception as e:
        log.error(f"Force kill PID {pid} failed: {e}")
        return False


def detect_and_recover_hung_service(svc: Service) -> bool:
    """
    Detect hung service (port listening but unresponsive) and recover.
    Returns True if recovery was attempted.
    """
    if not HUNG_KILL_ENABLED:
        return False

    if svc.check_type not in ("http", "https") or not svc.port:
        return False

    # Check if port is listening
    port_ok, port_msg = check_port_listening(svc.port)
    if not port_ok:
        return False  # Port not listening, normal restart will handle

    # Port is listening - check CloseWait connections
    closewait_count = check_closewait_connections(svc.port)

    if closewait_count >= CLOSEWAIT_THRESHOLD:
        log.warning(f"{svc.name}: Detected {closewait_count} CloseWait connections - "
                   f"service appears HUNG (port {svc.port} listening but unresponsive)")
        svc.hung_count += 1

        if svc.hung_count >= HUNG_TIMEOUT_THRESHOLD:
            pid = get_process_by_port(svc.port)
            log.warning(f"{svc.name}: Force killing hung process (PID {pid}) "
                       f"after {svc.hung_count} consecutive timeout detections")
            if pid:
                success = force_kill_by_pid(pid)
                if success:
                    log.info(f"{svc.name}: Force killed PID {pid} to recover from hung state")
                    svc.hung_count = 0
                    return True
                else:
                    log.error(f"{svc.name}: Failed to force kill PID {pid}")
    else:
        # Reset hung count if we see healthy CloseWait levels
        if svc.hung_count > 0 and closewait_count < CLOSEWAIT_THRESHOLD:
            log.info(f"{svc.name}: CloseWait connections normal ({closewait_count}), resetting hung detection")
            svc.hung_count = max(0, svc.hung_count - 1)

    return False

# ══════════════════════════════════════════════════════════════════════════════
# Process Control Functions
# ══════════════════════════════════════════════════════════════════════════════

def graceful_shutdown(proc: subprocess.Popen, timeout: int = 5) -> bool:
    """
    Attempt graceful shutdown with SIGTERM.
    Returns True if process exited within timeout.
    """
    if proc is None or proc.poll() is not None:
        return True  # Already dead

    try:
        proc.terminate()
        proc.wait(timeout=timeout)
        return True
    except subprocess.TimeoutExpired:
        log.warning("Graceful shutdown timed out, will force kill")
        return False
    except Exception as e:
        log.warning(f"Graceful shutdown error: {e}")
        return False


def force_kill(pid: int, image: str, *, timeout: float = 10.0) -> bool:
    """
    B1: PID-targeted kill. Falls back to /IM only if PID is unknown.

    Why not /IM? An image-name match kills ALL processes with that name.
    If a developer's other python.exe was coincidentally matched, it'd
    die too. The PID approach is surgical — only the exact process we
    intended to kill goes away.

    `image` is only used for the /IM fallback (e.g. "cloudflared.exe"
    when we couldn't resolve a PID for a tunnel subprocess).
    """
    if pid:
        try:
            result = subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                capture_output=True,
                timeout=timeout,
                creationflags=NO_WINDOW,
            )
            if result.returncode == 0:
                log.info(f"Force killed PID {pid}")
                return True
            log.warning(f"taskkill /PID returned {result.returncode} for {pid}")
            return False
        except Exception as e:
            log.error(f"Force kill PID {pid} failed: {e}")
            return False

    # PID unknown — fall back to /IM but warn loudly. The caller should
    # only hit this path when the service died so badly we never
    # captured its PID (or it's a system image like cloudflared.exe).
    process_name = image if image.endswith(".exe") else (image + ".exe" if image else "")
    if not process_name:
        log.error("force_kill: no pid AND no image — refusing")
        return False
    log.warning(
        "force_kill: no PID for image=%s, falling back to /IM (may affect "
        "other processes with same image name)", process_name,
    )
    try:
        result = subprocess.run(
            ["taskkill", "/F", "/IM", process_name],
            capture_output=True,
            timeout=timeout,
            creationflags=NO_WINDOW,
        )
        if result.returncode == 0:
            log.info(f"Force killed {process_name} (via /IM fallback)")
            return True
        log.warning(f"taskkill /IM returned {result.returncode} for {process_name}")
        return False
    except Exception as e:
        log.error(f"Force kill failed for {process_name}: {e}")
        return False


def restart_service(svc: Service) -> bool:
    """
    Restart a service. Handles 2-phase shutdown (graceful + force).
    Returns True if restart succeeded.
    """
    log.info(f"Restarting {svc.name}...")

    # Skip cloudflared if no tunnel token configured
    if svc.exe == "cloudflared.exe" and not TUNNEL_TOKEN:
        log.info(f"  {svc.name} skipped: CLOUDFLARE_TUNNEL_TOKEN not set")
        return True  # Treat as success to avoid restart loops

    # Phase 1: Graceful shutdown
    if svc.proc and svc.is_running():
        log.info(f"  Attempting graceful shutdown of {svc.name}...")
        if graceful_shutdown(svc.proc, timeout=MAX_GRACEFUL_WAIT):
            log.info(f"  Graceful shutdown OK")
        else:
            # Phase 2: Force kill after small delay
            log.warning(f"  Graceful failed, force killing...")
            time.sleep(FORCE_KILL_DELAY)
            if svc.check_type in ("http", "https") and svc.port:
                # HTTP(S) service: kill the actual OS process holding the port
                # (taskkill by name won't work for python.exe running uvicorn)
                pid = get_process_by_port(svc.port)
                if pid:
                    log.info(f"  Killing HTTP service PID {pid} on port {svc.port}")
                    if force_kill_by_pid(pid):
                        log.info(f"  Killed PID {pid}")
                    else:
                        log.error(f"  Failed to kill PID {pid}")
                else:
                    log.warning(f"  No process found on port {svc.port}")
            else:
                # B1: prefer PID-targeted kill; fall back to /IM only if PID unknown.
                pid = svc.proc.pid if svc.proc and svc.proc.pid else 0
                success = force_kill(pid, svc.exe or svc.name)
                if not success:
                    log.error(f"  Force kill failed for {svc.name}")

    # XÁC NHẬN con của mình thật sự chết trước khi spawn cái mới.
    # Foreign-instance kill trong start_service chỉ nhắm ppid != os.getpid()
    # (để không tự giết mình vừa spawn), nên nếu còn sót child sống thì nó
    # bị bỏ qua → đúp instance. Abort restart thay vì spawn chồng.
    if svc.proc is not None and svc.proc.poll() is None:
        try:
            svc.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            pass
    if svc.proc is not None and svc.proc.poll() is None:
        log.error(f"  {svc.name}: still alive after kill phase — aborting restart "
                  f"(refusing to spawn a duplicate)")
        return False
    svc.proc = None

    # Dependency gate (giống nhánh boot-recovery): DB không tới được thì
    # spawn chỉ đốt ngân sách — main.py chặn 5 phút trong vòng retry DB rồi
    # chết. Đặt TRƯỚC should_restart() để deferral không tốn budget.
    if svc.requires_db and not is_db_reachable():
        log.warning(f"  {svc.name}: {DB_HOST}:{DB_PORT} unreachable — "
                    f"skipping restart spawn (deferring, budget untouched)")
        return False

    # Rate-limit check. Redundant for the main-loop path (which checks
    # should_restart() before calling restart_service), but required for
    # the tunnel cascade path — when a tunnel fails, we restart the
    # dependent HTTP services inside the same call, and those haven't
    # had should_restart() checked individually. Without this guard the
    # cascade could exceed MAX_RESTARTS_PER_WINDOW for an app.
    if not svc.should_restart():
        log.error(f"  Restart limit reached for {svc.name}, skipping restart")
        return False

    # Delegate spawn cho start_service (ops_debt 2026-12-10): restart_service
    # từng có Popen RIÊNG thiếu cả 3 lớp pre-flight của start_service — env
    # injection (CFARM_MQTT_CLIENT_ID: layer dedup của broker KHÔNG hoạt
    # động trên instance sinh ra từ đường restart), port-holder check,
    # app-lock probe, foreign-instance kill. Một đường spawn duy nhất = hết
    # lệch giữa start và restart (bẫy "sửa một đường quên đường kia").
    if not svc.command:
        svc.record_restart()
        return True
    if not start_service(svc):
        log.error(f"  Failed to start {svc.name}")
        return False
    svc.record_restart()
    return True


def start_service(svc: Service) -> bool:
    """Start a service if not already running.

    Layer 2 (single-instance guard 2026-09-26) — pre-flight checks before
    spawning a new child process:

    1. PORT-HOLDER CHECK: if the service binds a port and that port is
       ALREADY held by a foreign PID, force-kill the foreign holder so
       uvicorn can bind. Without this, an orphaned uvicorn from a
       previous lifetime would silently block the new one (port-in-use),
       guardian would think the service started, and the new uvicorn
       would never reach `connected to broker`.

    2. APP-LOCK PROBE: non-blocking acquire of `logs/app_<port>.lock`.
       If another process already holds the lock (could be a developer
       running `python -m uvicorn src.server.main:app --port 8002`
       while guardian is also starting one), refuse to start. Without
       this, both processes would subscribe to MQTT in parallel and
       corrupt brooder_power_history.

    3. ENV INJECTION: pass CFARM_MQTT_CLIENT_ID to the child so
       mqtt_client.connect() uses a stable per-port client_id
       ("cfarm_app_8002"), letting the broker dedup duplicates with rc=7
       if any of the other layers fail open.
    """
    if svc.is_running():
        return True

    # Reset stale failure state from previous lifetime
    svc.failure_count = 0
    svc.hung_count = 0
    # consecutive_boot_recoveries is deliberately NOT reset here. It used to
    # be, which made the CRASH_LOOP guard in the main loop unreachable: the
    # counter was incremented to 1, then wiped by this function before the
    # next tick, so `>= CRASH_LOOP_THRESHOLD` could never be true. The counter
    # now resets only on a successful health check, which is what the guard
    # is actually trying to measure.

    # Skip cloudflared if no tunnel token configured
    if svc.exe == "cloudflared.exe" and not TUNNEL_TOKEN:
        log.info(f"{svc.name} skipped: CLOUDFLARE_TUNNEL_TOKEN not set")
        return True  # Treat as success to avoid restart loops

    # FOREIGN-INSTANCE KILL (10/12): is_running() dựa svc.proc — handle của
    # chính guardian — nên sau khi guardian chết/restart, orphan của lifetime
    # trước vô hình với nó. App đã có port-holder check ở Layer 2; exe-service
    # không port (cloudflared) thì KHÔNG có gì chặn đúp instance. Kill mọi
    # process cùng image trước khi spawn.
    if svc.exe:
        img = svc.exe.lower() if svc.exe.lower().endswith(".exe") else svc.exe.lower() + ".exe"
        for p in psutil.process_iter(['pid', 'name', 'ppid']):
            try:
                if (p.info['name'] or '').lower() == img and p.info['ppid'] != os.getpid():
                    log.warning(f"{svc.name}: killing foreign instance PID {p.info['pid']} "
                                f"before start (guardian-restart orphan)")
                    p.kill()
            except psutil.Error:
                pass

    # Pre-flight: port-holder + app-lock for HTTP(S) services.
    pre_flight_ok = True
    if svc.check_type in ("http", "https") and svc.port:
        # 1. Port-holder: if a foreign PID is already listening on svc.port,
        # force-kill it before spawning the new uvicorn.
        foreign_pid = get_process_by_port(svc.port)
        if foreign_pid and foreign_pid != os.getpid():
            log.warning(
                f"{svc.name}: port {svc.port} held by foreign PID {foreign_pid} "
                f"— force-killing before start"
            )
            if force_kill_by_pid(foreign_pid):
                time.sleep(2)  # Let OS release the port
            else:
                log.error(
                    f"{svc.name}: could not kill foreign port-holder PID "
                    f"{foreign_pid} — skipping start"
                )
                pre_flight_ok = False

        # 2. App-lock: probe logs/app_<port>.lock non-blockingly.
        if pre_flight_ok and ProcessLock is not None:
            lock_path = os.path.join(LOG_DIR, f"app_{svc.port}.lock")
            try:
                probe = ProcessLock(lock_path).acquire(blocking=False)
                # We just want to test if SOMEONE ELSE holds it; release
                # immediately. The new uvicorn will acquire its own lock
                # during its own startup (see src/server/main.py Layer 5).
                probe.release()
                log.debug(f"{svc.name}: app-lock {lock_path} free")
            except LockBusy:
                log.warning(
                    f"{svc.name}: another process holds {lock_path} "
                    f"— refusing to start (data corruption risk)"
                )
                pre_flight_ok = False
            except Exception as e:
                # Don't block the start on a lock-probe failure — log and
                # continue. Other layers (PID file, app-level self-check
                # in main.py) still apply.
                log.warning(f"{svc.name}: app-lock probe failed: {e}")

    if not pre_flight_ok:
        return False

    if svc.command:
        try:
            # Close old log file handles to prevent leaks on repeated starts.
            # 2026-11-18: restart_service() already did this, but start_service
            # (the boot-recovery path) did not — our own previous handles kept
            # the files open, so the rotation rename failed with WinError 32
            # and app_8002.stderr.log grew past 240 MB.
            for attr in ('_stdout_file', '_stderr_file'):
                old = getattr(svc, attr, None)
                if old:
                    try:
                        old.close()
                    except Exception:
                        pass
            # Redirect stdout/stderr to log files (with rotation to prevent disk fill)
            stdout_file = _open_rotated_log(os.path.join(LOG_DIR, f"{svc.name}.stdout.log"))
            stderr_file = _open_rotated_log(os.path.join(LOG_DIR, f"{svc.name}.stderr.log"))
            # CREATE_NO_WINDOW (0x08000000) prevents the child from spawning
            # a console window — critical for cloudflared.exe which is a
            # console app. Without this, every restart flashes a black window.
            flags = 0
            if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
                flags |= subprocess.CREATE_NEW_PROCESS_GROUP
            if hasattr(subprocess, "CREATE_NO_WINDOW"):
                flags |= subprocess.CREATE_NO_WINDOW

            # 3. Env injection: stable per-port MQTT client_id. Layer 4 of
            # the 5-layer single-instance guard — the broker can then dedup
            # any orphan subscriber that slipped past the other layers.
            child_env = os.environ.copy()
            if svc.port:
                child_env["CFARM_MQTT_CLIENT_ID"] = f"cfarm_app_{svc.port}"

            svc.proc = subprocess.Popen(
                svc.command,
                cwd=svc.cwd or APP_DIR,
                stdout=stdout_file,
                stderr=stderr_file,
                creationflags=flags,
                env=child_env,
            )
            svc.startup_time = time.time()  # Record when service was started
            svc._stdout_file = stdout_file
            svc._stderr_file = stderr_file
            log.info(f"Started {svc.name} with PID {svc.proc.pid}, waiting {STARTUP_DELAY}s before health check")
            return True
        except Exception as e:
            log.error(f"Failed to start {svc.name}: {e}")
            return False
    return False


def stop_service(svc: Service) -> bool:
    """Stop a service."""
    if not svc.is_running():
        log.info(f"{svc.name} already stopped")
        return True

    log.info(f"Stopping {svc.name}...")
    graceful_shutdown(svc.proc, timeout=MAX_GRACEFUL_WAIT)

    # Close log file handles
    if hasattr(svc, '_stdout_file') and svc._stdout_file:
        try:
            svc._stdout_file.close()
        except Exception:
            pass
    if hasattr(svc, '_stderr_file') and svc._stderr_file:
        try:
            svc._stderr_file.close()
        except Exception:
            pass

    if svc.is_running():
        time.sleep(FORCE_KILL_DELAY)
        # HTTP(S) services: kill by port (actual python.exe process), not by name
        if svc.check_type in ("http", "https") and svc.port:
            pid = get_process_by_port(svc.port)
            if pid:
                log.info(f"  Killing HTTP service PID {pid} on port {svc.port}")
                force_kill_by_pid(pid)
            else:
                log.warning(f"  No process found on port {svc.port}")
        else:
            # B1: prefer PID-targeted kill; fall back to /IM only if PID unknown.
            pid = svc.proc.pid if svc.proc and svc.proc.pid else 0
            force_kill(pid, svc.exe or svc.name)

    svc.proc = None
    return True


# ══════════════════════════════════════════════════════════════════════════════
# Dependency Management
# ══════════════════════════════════════════════════════════════════════════════

def get_restart_order(services: list[Service]) -> list[Service]:
    """
    Return services in order they should be restarted.
    Apps restart BEFORE cloudflared (dependency).
    """
    apps = [s for s in services if s.check_type in ("http", "https")]
    tunnels = [s for s in services if s.check_type == "tunnel"]
    return apps + tunnels


# ══════════════════════════════════════════════════════════════════════════════
# Development Mode
# ══════════════════════════════════════════════════════════════════════════════

def is_development_mode() -> bool:
    """Check if development mode is active (inhibit file exists)."""
    return os.path.exists(INHIBIT_FILE)


def development_mode_reason() -> str:
    """Return reason for inhibit if file exists."""
    if not is_development_mode():
        return ""
    try:
        with open(INHIBIT_FILE, "r") as f:
            return f.read().strip() or "Development mode active"
    except Exception:
        return "Development mode active"


# ══════════════════════════════════════════════════════════════════════════════
# PID Management
# ══════════════════════════════════════════════════════════════════════════════

def write_pid():
    """Write guardian PID to file for external monitoring.

    Layer 2 (single-instance guard 2026-09-26): atomic via O_CREAT|O_EXCL.
    If another guardian already wrote PID_FILE (rare race between
    self-respawn and watchdog's launch_guardian), raise SystemExit(2)
    rather than silently overwriting. Without this, last-writer-wins
    made the "loser" guardian invisible to is_guardian_running() checks
    done by future launchers.
    """
    try:
        fd = os.open(PID_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o644)
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
    except FileExistsError:
        # Another guardian already holds PID_FILE. Read it and exit.
        existing_pid = None
        try:
            with open(PID_FILE, "r") as f:
                existing_pid = int(f.read().strip())
        except Exception:
            pass
        log.error(f"Another guardian already holds {PID_FILE} "
                  f"(PID {existing_pid}). Refusing to overwrite — exiting.")
        sys.exit(2)
    except Exception as e:
        log.warning(f"Could not write PID file: {e}")


def cleanup_pid_file():
    """Cleanup PID file (registered with atexit to handle crashes)."""
    try:
        if os.path.exists(PID_FILE):
            os.remove(PID_FILE)
            log.info(f"Removed PID file {PID_FILE}")
    except Exception as e:
        log.warning(f"Could not remove PID file: {e}")


def is_guardian_running() -> bool:
    """Check if another guardian instance is already running."""
    if not os.path.exists(PID_FILE):
        return False

    try:
        with open(PID_FILE, "r") as f:
            old_pid = int(f.read().strip())
        # Check if process exists (psutil — pipe-free, xem check_process)
        if psutil.pid_exists(old_pid):
            log.warning(f"Another guardian instance already running (PID {old_pid})")
            return True
    except Exception:
        pass

    # PID file stale, remove it
    try:
        os.remove(PID_FILE)
    except Exception:
        pass
    return False


# ══════════════════════════════════════════════════════════════════════════════
# (check_grace_period + GRACE_PERIOD ĐÃ GỠ 2026-12-10 — ops_debt)
# Cơ chế grace chết từ lâu: main loop gate 3 miss liên tiếp trước khi tới
# đây, nên failure_count không bao giờ == 1 (nhánh khởi động grace unreachable),
# và mốc thời gian grace không bao giờ được set → function luôn return False.
# Cửa sổ "manual restart" thật = chính gate 3-miss (~90s). Chỉ còn guard thật
# sự cần thiết: dev mode — giờ inline tại chỗ gọi (main loop).
# ══════════════════════════════════════════════════════════════════════════════

# ══════════════════════════════════════════════════════════════════════════════
# Crash Logging & Self-Respawn
# ══════════════════════════════════════════════════════════════════════════════

CRASH_LOG_FILE = os.path.join(LOG_DIR, "guardian.crash.log")
RESPAWN_HISTORY_FILE = os.path.join(LOG_DIR, "guardian.respawn_history")
RESPAWN_WINDOW_SECONDS = 600   # 10 minutes
RESPAWN_MAX_PER_WINDOW = 5     # max 5 respawns per 10 min
RESPAWN_DELAY = 3              # seconds before respawn


def _log_crash(reason: str, exc_info=None) -> None:
    """Write a crash entry to guardian.crash.log with full diagnostics.
    This file is forensic-only — it survives log rotation of guardian.log.
    """
    import traceback
    try:
        with open(CRASH_LOG_FILE, "a", encoding="utf-8") as f:
            f.write(f"\n{'=' * 70}\n")
            f.write(f"CRASH @ {datetime.now().isoformat()}\n")
            f.write(f"PID: {os.getpid()}\n")
            f.write(f"PPID: {os.getppid() if hasattr(os, 'getppid') else 'N/A'}\n")
            f.write(f"Reason: {reason}\n")
            f.write(f"argv: {sys.argv}\n")
            if exc_info is not None:
                f.write("Traceback:\n")
                traceback.print_exception(*exc_info, file=f)
            f.write(f"{'=' * 70}\n")
        log.error(f"Crash logged to {CRASH_LOG_FILE}: {reason}")
    except Exception as e:
        # Last-ditch effort: print to stderr
        try:
            sys.stderr.write(f"CRASH LOG WRITE FAILED: {e}\nReason was: {reason}\n")
        except Exception:
            pass


def _install_crash_hooks() -> None:
    """Install sys.excepthook and sys.unraisablehook to log any uncaught error."""
    def excepthook(exc_type, exc_value, exc_tb):
        _log_crash("UNCAUGHT EXCEPTION", (exc_type, exc_value, exc_tb))
        # Still call the default hook so the OS / debugger sees it
        sys.__excepthook__(exc_type, exc_value, exc_tb)
    sys.excepthook = excepthook

    if hasattr(sys, "unraisablehook"):
        def unraisablehook(unraisable):
            exc = unraisable.exc_value
            _log_crash(
                f"UNRAISABLE ({unraisable.err_msg})",
                (type(exc) if exc is not None else Exception,
                 exc if exc is not None else unraisable.err_msg,
                 unraisable.exc_traceback),
            )
            sys.__unraisablehook__(unraisable)
        sys.unraisablehook = unraisablehook


def _can_respawn() -> bool:
    """Rate-limit self-respawn to RESPAWN_MAX_PER_WINDOW per RESPAWN_WINDOW_SECONDS.
    Prevents infinite crash loops (e.g. if guardian crashes on every startup).
    """
    now = time.time()
    history = []
    try:
        if os.path.exists(RESPAWN_HISTORY_FILE):
            with open(RESPAWN_HISTORY_FILE, "r") as f:
                history = [float(x.strip()) for x in f if x.strip()]
    except Exception:
        pass
    # Filter to current window
    history = [t for t in history if now - t < RESPAWN_WINDOW_SECONDS]
    if len(history) >= RESPAWN_MAX_PER_WINDOW:
        log.error(
            f"Respawn limit reached ({RESPAWN_MAX_PER_WINDOW}/{RESPAWN_WINDOW_SECONDS}s). "
            f"Manual intervention required."
        )
        return False
    # Record this respawn attempt
    try:
        with open(RESPAWN_HISTORY_FILE, "a") as f:
            f.write(f"{now}\n")
        # Trim file to last 100 lines to keep it small
        with open(RESPAWN_HISTORY_FILE, "r") as f:
            lines = f.readlines()[-100:]
        with open(RESPAWN_HISTORY_FILE, "w") as f:
            f.writelines(lines)
    except Exception:
        pass
    return True


def _kill_other_guardians() -> int:
    """Kill all OTHER guardian.py processes (singleton enforcement).

    Uses psutil to find processes running guardian.py, then kills
    all except our own PID. This prevents zombie guardians from accumulating
    when multiple layers (self-respawn, watchdog, Task Scheduler) try to
    start guardian simultaneously.

    Returns number of orphans killed.

    Layer 2 (single-instance guard 2026-09-26): filter broadened to
    include BOTH `pythonw.exe` (production) AND `python.exe` (developer
    invocations like `python scripts/guardian.py`). The previous filter
    only matched pythonw.exe and silently left python.exe zombies alive,
    which were then able to subscribe to MQTT in parallel with the
    production instance — producing the twin-rows bug.
    """
    # 2026-11-18: psutil instead of wmic (removed from Win11 24H2+).
    # startswith("python") covers python.exe/pythonw.exe AND the
    # WindowsApps images python3.12.exe/pythonw3.12.exe.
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
            if pid != my_pid:
                proc.kill()
                log.warning(f"Killed orphan guardian PID={pid}")
                killed += 1
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue
        except Exception as e:
            log.warning(f"Guardian orphan cleanup error: {e}")
    return killed


def _respawn_self() -> None:
    """Spawn a fresh guardian process. The current one exits.
    Detached via CREATE_NEW_PROCESS_GROUP + DETACHED_PROCESS so the new
    process survives the parent's exit.

    CRITICAL: kills other guardian processes first to prevent zombies.
    """
    try:
        # Kill any orphan guardians before spawning a new one
        orphans = _kill_other_guardians()
        if orphans > 0:
            log.warning(f"Cleaned {orphans} orphan guardian(s) before respawn")
            time.sleep(2)  # Let OS release ports

        stdout_file = open(os.path.join(LOG_DIR, "guardian.respawn.stdout.log"), "a")
        stderr_file = open(os.path.join(LOG_DIR, "guardian.respawn.stderr.log"), "a")
        flags = 0
        if hasattr(subprocess, "CREATE_NEW_PROCESS_GROUP"):
            flags |= subprocess.CREATE_NEW_PROCESS_GROUP
        if hasattr(subprocess, "DETACHED_PROCESS"):
            flags |= subprocess.DETACHED_PROCESS
        subprocess.Popen(
            [sys.executable, os.path.abspath(__file__)],
            cwd=APP_DIR,
            stdout=stdout_file,
            stderr=stderr_file,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
            close_fds=True,
        )
        log.warning("Self-respawn: new guardian process launched")
    except Exception as e:
        _log_crash(f"RESPAWN LAUNCH FAILED: {e}")
        log.error(f"Self-respawn failed: {e}")


def _should_respawn() -> bool:
    """Decide whether to respawn on crash.
    Skip respawn in:
      - development mode (inhibit file present)
      - explicit CLI subcommands (stop, status, restart)
      - if respawn limit hit (handled by _can_respawn)
    """
    if is_development_mode():
        return False
    if len(sys.argv) > 1 and sys.argv[1].lower() in ("stop", "status", "restart"):
        return False
    return _can_respawn()


# ══════════════════════════════════════════════════════════════════════════════
# Main Guardian Loop
# ══════════════════════════════════════════════════════════════════════════════

def main():
    log.info("=" * 60)
    log.info("CFarm Guardian v3 starting")
    log.info(f"APP_DIR: {APP_DIR}")
    token_short = TUNNEL_TOKEN[:20] + "..." if TUNNEL_TOKEN else "(not set)"
    log.info(f"Cloudflare Tunnel Token: {token_short}")
    log.info(f"Health interval: {HEALTH_INTERVAL}s")
    log.info(f"Startup delay: {STARTUP_DELAY}s")
    log.info(f"Max restarts per {RESTART_WINDOW_SECONDS}s window: {MAX_RESTARTS_PER_WINDOW}")
    log.info(f"Development mode file: {INHIBIT_FILE}")
    log.info("=" * 60)

    # Kill orphan guardian processes first (prevents zombie accumulation)
    orphans = _kill_other_guardians()
    if orphans > 0:
        log.warning(f"Startup: killed {orphans} orphan guardian(s)")
        time.sleep(2)

    # Check for existing guardian (PID file based)
    if is_guardian_running():
        log.error("Guardian already running, exiting")
        sys.exit(1)

    write_pid()
    # PID file cleanup is now handled by the atexit hook installed in __main__,
    # which also logs the exit reason. No duplicate registration here.

    # Cleanup on exit (signal-driven shutdown)
    def cleanup(signum, frame):
        log.info(f"Guardian shutting down (signal={signum})...")
        for svc in SERVICES:
            stop_service(svc)
        sys.exit(0)

    signal.signal(signal.SIGINT, cleanup)
    signal.signal(signal.SIGTERM, cleanup)

    # Main health check loop
    while True:
        check_start = time.time()

        # B6: cloudflared.restart marker. If the operator (or a script)
        # touches logs/cloudflared.restart, force a kill+respawn of
        # cloudflared and remove the marker. This is an escape hatch for
        # situations where the tunnel is wedged but the health check
        # still reports OK (e.g. local listener up, but remote side
        # has lost the connection).
        if os.path.exists(CLOUDFLARED_RESTART_MARKER):
            cf_svc = next((s for s in SERVICES if s.name == "cloudflared"), None)
            if cf_svc is not None:
                log.info("Cloudflared restart marker found, forcing restart")
                if cf_svc.is_running():
                    stop_service(cf_svc)
                start_service(cf_svc)
            else:
                log.warning(
                    "Cloudflared restart marker found but no cloudflared service configured"
                )
            try:
                os.remove(CLOUDFLARED_RESTART_MARKER)
                log.info("Removed cloudflared.restart marker")
            except Exception as e:
                log.warning(f"Could not remove cloudflared.restart marker: {e}")

        for svc in SERVICES:
            # Boot/crash recovery: if process is dead, start it immediately
            # (không chờ gì thêm — transient failures đã có gate 3-miss phía sau)
            if not svc.is_running():
                if is_development_mode():
                    log.info(f"  Development mode active, not starting {svc.name}")
                    continue
                # Dependency gate: a service that needs the DB cannot come up
                # without it, so spawning is a guaranteed failure. Deferring
                # costs nothing — the next tick re-probes, and the app boots
                # as soon as the DB accepts connections again. This must come
                # BEFORE should_restart() so the deferral doesn't spend budget.
                if svc.requires_db and not is_db_reachable():
                    # Khi DB chết thì push cũng vô ích (DB là nguồn subs) —
                    # không tính thời gian defer vào đồng hồ downtime.
                    svc.down_since = None
                    log.warning(
                        f"{svc.name} is down but {DB_HOST}:{DB_PORT} is unreachable — "
                        f"deferring start, restart budget untouched"
                    )
                    continue
                # App-downtime alert: chết quá APP_DOWN_ALERT_MINUTES mà tự
                # cứu chưa xong (và chưa bị crash-loop khóa — case đó báo ở
                # nhánh lock, khỏi đúp).
                if svc.down_since is None:
                    svc.down_since = time.time()
                down_for = time.time() - svc.down_since
                if (operator_alert is not None
                        and not svc.downtime_alerted
                        and not svc.crash_loop_locked
                        and down_for > APP_DOWN_ALERT_MINUTES * 60):
                    svc.downtime_alerted = True
                    operator_alert.send_async(
                        f"🟡 {svc.name} DOWN {down_for / 60:.0f} phút",
                        f"Guardian đã liên tục thử tự cứu trong "
                        f"{RESTART_WINDOW_SECONDS // 60} phút/cửa sổ "
                        f"({len(svc.restart_timestamps)} lần restart gần nhất) "
                        f"mà dịch vụ vẫn chưa hoạt động. "
                        f"Kiểm tra logs/{svc.name}.stderr.log",
                        operator_alert.TYPE_APP_DOWN,
                    )
                if not svc.should_restart():
                    log.error(f"Restart limit reached for {svc.name}, manual intervention required")
                    continue
                # Crash-loop guard: if the service has died immediately after
                # startup CRASH_LOOP_THRESHOLD times in a row, assume it's
                # misconfigured (missing certs, port in use, bad path) and
                # stop restarting until the operator fixes the config.
                # Reset on the next successful health check.
                if svc.consecutive_boot_recoveries >= CRASH_LOOP_THRESHOLD:
                    now = time.time()
                    if svc.crash_loop_last_retry is None:
                        # Lock freshly engaged: record it, stay silent on
                        # further ticks until the cooldown expires.
                        svc.crash_loop_last_retry = now
                        log.error(
                            f"{svc.name}: CRASH-LOOP detected ({svc.consecutive_boot_recoveries} "
                            f"consecutive immediate deaths). NOT restarting. "
                            f"Likely misconfiguration — check cert files, port availability, "
                            f"or startup logs in {svc.name}.stdout.log / .stderr.log. "
                            f"Sẽ tự thử respawn lại mỗi {CRASH_LOOP_RETRY_SECONDS // 60} phút; "
                            f"khắc phục xong có thể restart sớm hơn (`cfarm.bat restart`)."
                        )
                        if operator_alert is not None:
                            svc.crash_loop_locked = True
                            svc.crash_loop_alerted_at = now
                            operator_alert.send_async(
                                f"🔴 {svc.name} crash-loop — ĐÃ KHÓA, không restart nữa",
                                f"{svc.consecutive_boot_recoveries} lần chết ngay sau khi "
                                f"khởi động liên tiếp — khả năng cấu hình sai (cert, cổng bận). "
                                f"Guardian sẽ tự thử lại mỗi {CRASH_LOOP_RETRY_SECONDS // 60} phút. "
                                f"Xem logs/{svc.name}.stderr.log, sửa xong chạy `cfarm.bat restart`.",
                                operator_alert.TYPE_CRASH_LOOP,
                            )
                        continue
                    if now - svc.crash_loop_last_retry < CRASH_LOOP_RETRY_SECONDS:
                        log.debug(
                            f"{svc.name} crash-loop locked, next retry in "
                            f"{(CRASH_LOOP_RETRY_SECONDS - (now - svc.crash_loop_last_retry)) / 60:.0f}m"
                        )
                        # Nhắc 24h khi lock kéo dài (chống "chết im lặng" lần 2)
                        if (operator_alert is not None and svc.crash_loop_locked
                                and svc.crash_loop_alerted_at is not None
                                and now - svc.crash_loop_alerted_at
                                >= CRASH_LOOP_REMIND_HOURS * 3600):
                            svc.crash_loop_alerted_at = now
                            operator_alert.send_async(
                                f"🟡 {svc.name} vẫn còn khóa crash-loop",
                                f"Khóa đã kéo dài "
                                f"{CRASH_LOOP_REMIND_HOURS}+ giờ. Lần thử lại kế tiếp sau "
                                f"{(CRASH_LOOP_RETRY_SECONDS - (now - svc.crash_loop_last_retry)) / 60:.0f} phút. "
                                f"Cần can thiệp: xem logs/{svc.name}.stderr.log.",
                                operator_alert.TYPE_CRASH_LOOP,
                            )
                        continue
                    # Cooldown expired — one trial respawn. If it dies
                    # immediately again, the counter grows past the threshold
                    # and re-arms the cooldown; if it survives to the health
                    # check, the counter resets and normal supervision resumes.
                    svc.crash_loop_last_retry = now
                    log.warning(
                        f"{svc.name}: crash-loop cooldown hết hạn — thử respawn lại "
                        f"(lần thử #{svc.consecutive_boot_recoveries - CRASH_LOOP_THRESHOLD + 1})"
                    )
                svc.consecutive_boot_recoveries += 1
                if svc.consecutive_boot_recoveries > 1:
                    # Suppress the verbose log on the first occurrence only.
                    log.warning(
                        f"{svc.name} not running (recovery attempt "
                        f"#{svc.consecutive_boot_recoveries}/{CRASH_LOOP_THRESHOLD}), "
                        f"starting immediately..."
                    )
                else:
                    log.warning(f"{svc.name} not running, starting immediately...")
                if start_service(svc):
                    # This branch bypasses restart_service(), so without an
                    # explicit record the spawn never counted against the
                    # budget — the 2026-10-03 outage ran ~70 of them.
                    svc.record_restart()
                    log.info(f"{svc.name} start initiated, waiting {STARTUP_DELAY}s for readiness")
                continue

            # Skip health check if service is still in startup phase
            if svc.startup_time is not None and (time.time() - svc.startup_time) < STARTUP_DELAY:
                elapsed = time.time() - svc.startup_time
                remaining = STARTUP_DELAY - elapsed
                log.debug(f"{svc.name} still starting up ({remaining:.0f}s remaining)")
                continue

            ok, msg = check_service_health(svc)

            if ok:
                if svc.failure_count > 0:
                    log.info(f"{svc.name} recovered (was {svc.failure_count} failures)")
                # Recovery push — CHỈ khi từng bị crash-loop khóa (không spam
                # mọi lần recovered), và trước khi zero counters.
                if svc.crash_loop_locked and operator_alert is not None:
                    operator_alert.send_async(
                        f"✅ {svc.name} hồi phục sau crash-loop",
                        "Health check đã đạt, guardian tiếp tục giám sát bình thường.",
                        operator_alert.TYPE_RECOVERY,
                    )
                svc.crash_loop_locked = False
                svc.crash_loop_alerted_at = None
                svc.down_since = None          # downtime clock only while dead
                svc.downtime_alerted = False
                svc.failure_count = 0
                svc.hung_count = 0  # Reset hung detection on successful health check
                svc.consecutive_misses = 0  # B2: reset miss counter on success
                svc.consecutive_boot_recoveries = 0  # Service is healthy now
                svc.crash_loop_last_retry = None  # disengage cooldown-retry clock
                log.debug(f"Health check OK: {svc.name}")
            else:
                svc.failure_count += 1
                svc.consecutive_misses += 1  # B2: count consecutive misses
                log.warning(
                    f"Health check FAIL #{svc.failure_count} "
                    f"(miss {svc.consecutive_misses}/3): {svc.name} - {msg}"
                )

                # Special handling for hung services (port listening but unresponsive)
                if "Timeout" in msg and svc.check_type in ("http", "https") and svc.port:
                    # Check if this service is hung - port listening but not responding
                    port_ok, _ = check_port_listening(svc.port)
                    if port_ok:
                        # Port is listening but health check times out - likely hung
                        log.warning(f"{svc.name}: Port {svc.port} listening but health check timeout "
                                   f"- checking for hung state...")
                        recovered = detect_and_recover_hung_service(svc)
                        if recovered:
                            log.info(f"{svc.name}: Hung state detected and recovered, "
                                    "waiting for service to restart")
                            continue  # Skip normal restart, wait for service to recover

                # B2: require 3 consecutive misses before triggering a restart.
                # Without this guard, a single transient WMI/av hiccup during
                # uvicorn's startup window causes: restart → still not bound →
                # restart → loop until rate-limit trips. Spaced across
                # HEALTH_INTERVAL (30s) this gives the service ~90s to come
                # up before we declare it hung and restart.
                if svc.consecutive_misses < 3:
                    log.debug(
                        f"{svc.name}: only {svc.consecutive_misses}/3 misses — "
                        f"giving service more time before restart"
                    )
                    continue

                # Dev mode: không restart gì cả. (Trước đây nằm trong
                # check_grace_period — hàm đó là dead config, đã gỡ 12/2026,
                # guard thật duy nhất còn tác dụng được inline tại đây.)
                if is_development_mode():
                    log.info(f"  Development mode active, not restarting {svc.name}")
                    continue

                # Check restart limit
                if not svc.should_restart():
                    log.error(f"Restart limit reached for {svc.name}, manual intervention required")
                    continue

                # Determine restart order
                log.warning(f"Triggering restart for {svc.name}")
                if svc.check_type == "tunnel":
                    # For tunnel, restart ALL apps first, then tunnel
                    apps = [s for s in SERVICES if s.check_type in ("http", "https")]
                    for app in apps:
                        if not app.is_running() or app.failure_count >= 3:
                            if app.requires_db and not is_db_reachable():
                                log.warning(
                                    f"  {app.name}: skipping cascade restart, "
                                    f"{DB_HOST}:{DB_PORT} is unreachable"
                                )
                                continue
                            restart_service(app)
                            time.sleep(2)  # Wait for app to start

                restart_service(svc)

        # Wait for next interval
        elapsed = time.time() - check_start
        wait_time = HEALTH_INTERVAL - elapsed
        if wait_time > 0:
            time.sleep(wait_time)


if __name__ == "__main__":
    # Install crash hooks BEFORE anything else can throw.
    # This ensures every subsequent error (uncaught or unraisable) is captured.
    _install_crash_hooks()

    # atexit handler: logs the final exit reason and cleans up PID.
    # This fires on sys.exit(), normal return, or unhandled exception alike.
    import atexit
    _exit_reason = {"reason": "normal exit"}

    def _on_exit():
        if _exit_reason["reason"] != "normal exit":
            _log_crash(f"ATEEXIT: {_exit_reason['reason']}")
        cleanup_pid_file()
    atexit.register(_on_exit)

    if len(sys.argv) > 1:
        cmd = sys.argv[1].lower()
        if cmd == "stop":
            # B3: touch the intentional-shutdown flag BEFORE sending SIGTERM.
            # The watchdog checks for this file and refuses to respawn
            # guardian after we exit — making "stop" actually stop.
            try:
                Path(INTENTIONAL_SHUTDOWN_FILE).touch()
                log.info(f"B3: marked intentional shutdown via {INTENTIONAL_SHUTDOWN_FILE}")
            except Exception as e:
                log.warning(f"Could not write intentional shutdown flag: {e}")
            # Send signal to stop
            if os.path.exists(PID_FILE):
                try:
                    with open(PID_FILE, "r") as f:
                        pid = int(f.read().strip())
                    os.kill(pid, signal.SIGTERM)
                    print(f"Sent stop signal to guardian PID {pid}")
                except Exception as e:
                    print(f"Could not stop guardian: {e}")
            else:
                print("Guardian not running (no PID file)")
        elif cmd == "restart":
            # Touch inhibit file, stop services, remove inhibit
            # Also clear any leftover intentional-shutdown flag from a prior stop.
            try:
                if os.path.exists(INTENTIONAL_SHUTDOWN_FILE):
                    os.remove(INTENTIONAL_SHUTDOWN_FILE)
            except Exception:
                pass
            print("Restarting all services...")
            Path(INHIBIT_FILE).touch()
            print(f"Created {INHIBIT_FILE} - services will not auto-restart")
            print("To restart manually, then run:")
            print(f"  rm {INHIBIT_FILE}")
        elif cmd == "status":
            # Show status of all services
            print("Service status:")
            for svc in SERVICES:
                status = "RUNNING" if svc.is_running() else "STOPPED"
                print(f"  {svc.name}: {status}")
        elif cmd == "start":
            # Clearing CLI: remove both flags so a fresh start proceeds
            # cleanly. Used by cfarm.bat to wipe state before re-launching.
            try:
                if os.path.exists(INHIBIT_FILE):
                    os.remove(INHIBIT_FILE)
                    print(f"Removed {INHIBIT_FILE}")
            except Exception as e:
                print(f"Could not remove inhibit file: {e}")
            try:
                if os.path.exists(INTENTIONAL_SHUTDOWN_FILE):
                    os.remove(INTENTIONAL_SHUTDOWN_FILE)
                    print(f"Removed {INTENTIONAL_SHUTDOWN_FILE}")
            except Exception as e:
                print(f"Could not remove intentional-shutdown file: {e}")
        else:
            print("Usage: python guardian.py [stop|restart|status|start]")
    else:
        # Default startup path: clear any leftover intentional-shutdown
        # flag from a previous stop. (No-op if the file doesn't exist.)
        try:
            if os.path.exists(INTENTIONAL_SHUTDOWN_FILE):
                os.remove(INTENTIONAL_SHUTDOWN_FILE)
                log.info(f"Cleared stale {INTENTIONAL_SHUTDOWN_FILE} on startup")
        except Exception as e:
            log.warning(f"Could not clear {INTENTIONAL_SHUTDOWN_FILE}: {e}")

        try:
            main()
        except KeyboardInterrupt:
            _exit_reason["reason"] = "KeyboardInterrupt (user)"
            log.info("Guardian stopped by user")
        except SystemExit as e:
            _exit_reason["reason"] = f"SystemExit(code={e.code})"
            # Don't re-raise; let atexit + crash log handle it
            log.warning(f"Guardian exited via SystemExit(code={e.code})")
        except BaseException as e:
            # Catch EVERYTHING (including KeyboardInterrupt as a fallback).
            # _log_crash + sys.excepthook both fire here.
            import traceback
            exc_info = (type(e), e, e.__traceback__)
            _log_crash("UNCAUGHT IN MAIN LOOP", exc_info)
            _exit_reason["reason"] = f"unhandled {type(e).__name__}: {e}"
            log.exception(f"Guardian crashed: {e}")

            # Self-respawn: launch a fresh guardian before exiting, so we
            # don't need Task Scheduler to be configured for the system to
            # recover from a guardian crash. Rate-limited via _can_respawn().
            if _should_respawn():
                log.warning(f"Self-respawning in {RESPAWN_DELAY}s...")
                time.sleep(RESPAWN_DELAY)
                _respawn_self()
            else:
                log.error("Self-respawn disabled (dev mode / CLI / rate limit). "
                          "Rely on Task Scheduler or manual restart.")
            sys.exit(1)
