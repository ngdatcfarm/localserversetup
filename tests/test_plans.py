# -*- coding: utf-8 -*-
"""Tests cho Sổ Kế hoạch (migration 134 + router /api/plans + trang #/plans).
compute_board_stats thuần — không DB."""
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPO = Path(__file__).resolve().parents[1]
TODAY = date(2026, 12, 9)

from src.server.routes.plans import compute_board_stats, next_hw_step  # noqa: E402


def _proj(pid, lane="now", stage="pilot", waiting=None, rollout=False):
    return {"id": pid, "title": f"P{pid}", "lane": lane, "stage": stage,
            "waiting_on": waiting, "track_rollout": rollout}


def _task(tid, pid, due=None, status="open"):
    return {"id": tid, "project_id": pid, "title": f"T{tid}",
            "due_date": due, "status": status}


# ── compute_board_stats ────────────────────────────────────────

def test_overdue_and_next_due_per_project():
    tasks = [
        _task(1, 10, TODAY - timedelta(days=2)),
        _task(2, 10, TODAY - timedelta(days=1)),
        _task(3, 10, TODAY + timedelta(days=3)),
        _task(4, 11, TODAY + timedelta(days=1)),
    ]
    b = compute_board_stats([_proj(10), _proj(11)], tasks, [], TODAY)
    p10 = next(p for p in b["projects"] if p["id"] == 10)
    assert p10["overdue_tasks"] == 2 and p10["open_tasks"] == 3
    assert p10["next_due"] == TODAY - timedelta(days=2)  # nhỏ nhất, kể cả quá hạn
    assert b["summary"]["overdue"] == 2 and b["summary"]["due_today"] == 0


def test_done_tasks_not_overdue_even_if_past():
    tasks = [_task(1, 10, TODAY - timedelta(days=5), status="done"),
             _task(2, 10, TODAY - timedelta(days=5), status="skipped")]
    b = compute_board_stats([_proj(10)], tasks, [], TODAY)
    p = b["projects"][0]
    assert p["done_tasks"] == 2 and p["open_tasks"] == 0 and p["overdue_tasks"] == 0
    assert b["summary"]["overdue"] == 0


def test_datetime_due_normalized():
    """asyncpg có thể trả datetime — phải so sánh được với date."""
    tasks = [_task(1, 10, datetime(2026, 12, 1, 3, 30))]
    b = compute_board_stats([_proj(10)], tasks, [], TODAY)
    assert b["projects"][0]["overdue_tasks"] == 1


def test_summary_waiting_excludes_done_paused():
    projs = [_proj(1, waiting="board về"), _proj(2, waiting="duyệt", stage="done"),
             _proj(3, waiting="x", stage="paused"), _proj(4, waiting="y")]
    b = compute_board_stats(projs, [], [], TODAY)
    assert b["summary"]["waiting"] == 2
    assert b["summary"]["active"] == 3  # stage != done


def test_rollout_counts():
    prows = [{"project_id": 1, "barn_id": "barn-05", "applied": True},
             {"project_id": 1, "barn_id": "barn-09", "applied": False},
             {"project_id": 1, "barn_id": "barn-10", "applied": True}]
    b = compute_board_stats([_proj(1)], [], prows, TODAY)
    p = b["projects"][0]
    assert p["rollout_total"] == 3 and p["rollout_applied"] == 2


def test_blocked_flag_only_now_next():
    projs = [_proj(1, lane="now", waiting="q"), _proj(2, lane="later", waiting="q")]
    b = compute_board_stats(projs, [], [], TODAY)
    assert b["projects"][0]["blocked"] is True
    assert "blocked" not in b["projects"][1]  # later: không đếm


def test_orphan_tasks_count_in_summary_only():
    b = compute_board_stats([], [_task(1, None, TODAY - timedelta(days=1))], [], TODAY)
    assert b["summary"]["overdue"] == 1 and b["projects"] == []


# ── next_hw_step: dây chuyền 5 mốc việc phần cứng ─────────────

def test_hw_step_chain():
    assert next_hw_step(None) == ("mua_vl", None)
    assert next_hw_step("mua_vl") == ("thi_cong", None)
    assert next_hw_step("flash") == ("lap", None)
    assert next_hw_step("lap") == ("nghiem_thu", None)
    # mốc cuối → task done, giữ nguyên step để mindmap hiện chuỗi tròn
    assert next_hw_step("nghiem_thu") == ("nghiem_thu", "done")


def test_advance_endpoint_exists_gated():
    src = (REPO / "src" / "server" / "routes" / "plans.py").read_text(encoding="utf-8")
    assert '/tasks/{task_id}/advance' in src
    # chỉ đẩy mốc cho việc phần cứng đang mở
    assert 'not row["hw_work"] or row["status"] != "open"' in src


# ── Anchors: migration + wiring ────────────────────────────────

def test_migration_134_shape():
    sql = (REPO / "scripts" / "134_plans.sql").read_text(encoding="utf-8")
    for tbl in ("plan_projects", "plan_tasks", "plan_project_barns"):
        assert f"CREATE TABLE IF NOT EXISTS {tbl}" in sql
    assert "ON CONFLICT (key) DO NOTHING" in sql
    # enum lane/stage/check + FK cascade
    assert "CHECK (lane IN ('now','next','later'))" in sql
    assert "REFERENCES plan_projects(id) ON DELETE CASCADE" in sql
    assert "REFERENCES barns(id) ON DELETE CASCADE" in sql


def test_router_registered():
    main = (REPO / "src" / "server" / "main.py").read_text(encoding="utf-8")
    assert "from src.server.routes.plans import router as plans_router" in main
    assert "app.include_router(plans_router)" in main


def test_router_requires_auth_and_no_open_paths():
    src = (REPO / "src" / "server" / "routes" / "plans.py").read_text(encoding="utf-8")
    assert "dependencies=[Depends(require_auth)]" in src
    # không được dùng require_admin — đây là trang vận hành hằng ngày


def test_migration_135_hw_steps():
    sql = (REPO / "scripts" / "135_plans_hw_steps.sql").read_text(encoding="utf-8")
    assert "ADD COLUMN hw_work BOOLEAN" in sql
    assert "ADD COLUMN hw_step VARCHAR(20)" in sql
    for step in ("mua_vl", "thi_cong", "flash", "lap", "nghiem_thu"):
        assert f"'{step}'" in sql
    # idempotent: ALTER bọc trong DO ... IF NOT EXISTS columns
    assert "information_schema.columns" in sql


def test_migration_136_seed2():
    sql = (REPO / "scripts" / "136_plans_seed2.sql").read_text(encoding="utf-8")
    for key in ("ota_verify", "ev_sensor", "ops_debt"):
        assert f"('{key}', N'" in sql
    # 4 bug việc brooder_sop từ research 04/12
    for t in ("keepalive Heater", "manual_setpoint", "kp=14.0", "PLUS TIME"):
        assert t in sql
    # idempotent: projects theo key, tasks theo title
    assert "ON CONFLICT (key) DO NOTHING" in sql
    assert "x.project_id = p.id AND x.title = t.title" in sql
    # không được lọt ký tự CJK (bẫy cũ 134)
    assert not any('一' <= c <= '鿿' for c in sql)


def test_page_is_mindmap():
    js = (REPO / "static" / "js" / "pages" / "plans.js").read_text(encoding="utf-8")
    # mindmap SVG, không phải board list 3 cột
    assert "<svg" in js and "plan-node" in js
    assert "translate(' + view.tx" in js          # pan/zoom group
    assert "@wheel=" in js and "pointerdown" in js  # zoom con lăn + kéo nền
    assert "advanceTask" in js and "HW_STEPS" in js
    # thuật toán layout cây tự tính trong computed tree
    assert "ROWH" in js and "COLX" in js


def test_frontend_wiring():
    appjs = (REPO / "static" / "js" / "app.js").read_text(encoding="utf-8")
    assert "path: '/plans'" in appjs
    assert "label: 'Kế hoạch'" in appjs
    apijs = (REPO / "static" / "js" / "api.js").read_text(encoding="utf-8")
    assert "plans: {" in apijs and "/api/plans" in apijs


def test_page_module_conventions():
    js = (REPO / "static" / "js" / "pages" / "plans.js").read_text(encoding="utf-8")
    assert "export default" in js
    assert "cf-modal-overlay" in js          # đúng style guide
    assert "confirm(" not in js              # KHÔNG native confirm
    assert "alert(" not in js
    # bẫy template literal: không được có backtick lồng trong directive
    assert js.count("`") % 2 == 0


def test_task_notes_guidance():
    """137: mỗi VIỆC mang hướng dẫn 'làm thế nào' (migration seed 2 việc
    chiếu sáng) — API model + hiển thị mindmap tooltip & modal."""
    sql = (REPO / "scripts" / "137_plans_task_notes.sql").read_text(encoding="utf-8")
    assert "ALTER TABLE plan_tasks ADD COLUMN notes TEXT" in sql
    assert "Flash FW 1.0.3 (resend 60s) cho esp-7999" in sql
    assert "Điều tra reconnect churn" in sql
    assert "notes IS NULL" in sql               # idempotent
    # cùng kelas lỗi CJK leak của 134/136
    assert not any('一' <= c <= '鿿' for c in sql)
    py = (REPO / "src" / "server" / "routes" / "plans.py").read_text(encoding="utf-8")
    assert "hw_step, notes)" in py              # INSERT có notes
    js = (REPO / "static" / "js" / "pages" / "plans.js").read_text(encoding="utf-8")
    assert "n.task.notes" in js                 # tooltip SVG <title>
    assert "t.notes" in js                      # dòng hướng dẫn trong modal
