# -*- coding: utf-8 -*-
"""Anchors cho guardian_control.py (10/12) — service control phải THẬT,
không được quay lại kiểu chỉ in hướng dẫn. Đồng thời chốt deadlock-fix:
mọi đếm process/port qua psutil, không powershell-subprocess."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
REPO = Path(__file__).resolve().parents[1]


def _src():
    return (REPO / "scripts" / "guardian_control.py").read_text(encoding="utf-8")


def test_service_actions_are_real():
    src = _src()
    # không còn thông báo "hãy tự làm thủ công" cho start/stop
    assert "Use service manager or start script" not in src
    assert "Please restart app_8002 manually" not in src
    for fn in ("_spawn_direct", "_kill_service", "_svc_current", "_wait_alive"):
        assert f"def {fn}(" in src


def test_no_powershell_subprocess_checks():
    """Deadlock class 10/12: powershell + capture_output từng treo communicate
    vĩnh viễn (conhost giữ pipe EOF). Control panel phải psutil thuần."""
    src = _src()
    assert "Get-Process" not in src
    assert "Get-NetTCPConnection" not in src
    assert "import psutil" in src
    assert "listener_pid" in src and "net_connections" in src


def test_kill_targets_listener_pid():
    """Bẫy stale-listener 09/12: kill theo PID LISTEN trên port, không theo tên."""
    src = _src()
    assert 'psutil.CONN_LISTEN' in src or 'CONN_LISTEN' in src
    assert "listener_pid(svc[\"port\"])" in src or 'listener_pid(svc["port"])' in src


def test_guardian_ownership_respected():
    """Guardian sống → kill rồi chờ respawn; chỉ spawn trực khi guardian chết
    hoặc dev-mode inhibit (tránh đúp instance / giẫm app-lock)."""
    src = _src()
    assert "guardian_alive and not dev_mode" in src
    assert "cloudflared.restart" in src          # marker path giữ nguyên
    assert "CFARM_MQTT_CLIENT_ID" in src          # env giống guardian spawn


def test_encoding_guard_and_no_8003():
    src = _src()
    # cp1258 từng crash giữa lệnh Việt ngữ — phải reconfigure stdout
    assert 'reconfigure(encoding="utf-8"' in src
    # app_8003 gỡ khỏi mọi kế hoạch monitor (chốt 10/12)
    assert "8003" not in src


def test_guardian_py_ops_debt_fixed():
    """ops_debt 10/12 (seed sổ #/plans): restart_service phải ĐI QUA
    start_service (env + pre-flight đủ cả 2 đường), tunnel không bị restart
    liên đới khi app chết, GRACE_PERIOD dead config bị gỡ."""
    src = (REPO / "scripts" / "guardian.py").read_text(encoding="utf-8")
    # ① một đường spawn duy nhất — restart delegate, không Popen riêng
    assert "Delegate spawn cho start_service" in src
    assert "if not start_service(svc):" in src
    assert 'child_env["CFARM_MQTT_CLIENT_ID"]' in src
    assert src.count('child_env["CFARM_MQTT_CLIENT_ID"]') == 1
    # spawn thật chỉ còn 2: start_service + self-respawn của chính guardian
    assert src.count("subprocess.Popen(") == 2
    # kill không chết hẳn thì abort, không spawn chồng
    assert "aborting restart" in src
    # restart cũng phải qua DB gate (giống boot-recovery)
    assert "skipping restart spawn" in src
    # ② chống tunnel bị restart liên đới: external fail + app chưa healthy
    #    → nhượng cho nhánh app, không tính tunnel fail
    assert "attributed to app (collateral)" in src
    assert "không tính tunnel fail" in src
    # ③ GRACE_PERIOD hết đời: không env, không def, không field, không reset
    assert 'os.environ.get("GRACE_PERIOD")' not in src
    assert "def check_grace_period" not in src
    assert "_grace_start" not in src


def test_control_no_post_kill_race():
    """12/2026: _wait_alive poll NGAY sau kill thấy socket còn LISTEN của PID
    vừa giết → báo HEALTHY giả, app thật chết hẳn sau đó. Phải _wait_gone
    trước, và app-service chỉ được tính sống khi /health trả 200."""
    src = _src()
    assert "def _wait_gone(" in src
    # restart 2 nhánh (kill + marker) đều phải chờ thấy chết trước
    assert src.count("_wait_gone(svc") >= 2
    assert "/health 200" in src
    # inhibit phải chỉ ĐÚNG file guardian.py đọc (LOG_DIR) — root là decoy
    assert 'os.path.join(LOG_DIR, "guardian.inhibit")' in src


def test_guardian_py_pipe_free_checks():
    """guardian.py: 5 hàm check phải psutil, taskkill path giữ nguyên."""
    src = (REPO / "scripts" / "guardian.py").read_text(encoding="utf-8")
    assert "Get-Process" not in src
    assert "Get-NetTCPConnection" not in src
    assert "psutil.net_connections" in src
    # adoption-gap fix: kill foreign instance theo image trước khi spawn
    assert "killing foreign instance PID" in src
    assert 'svc.exe.lower()' in src
    # taskkill (native, không pipe-grandchild như powershell) vẫn còn đường mạnh
    assert "taskkill" in src
