"""Sổ Kế hoạch trang trại — dự án (lane now/next/later) + việc + ma trận rollout.

Audit 2026-12-09: kế hoạch R&D/vận hành phân tán trong đầu + comment + session
→ module này gom về một bảng. Mô hình done/skip mượn vaccine_schedules;
track_rollout trả lời "đã áp dụng cho trại nào chưa" cho từng dự án.
"""

import logging
from datetime import date, datetime
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.server.auth import require_auth
from src.services.database.db import db
from src.utils.timezone import now_hcm

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/plans", tags=["plans"],
                   dependencies=[Depends(require_auth)])

LANES = ("now", "next", "later")
STAGES = ("idea", "design", "prototype", "pilot", "rollout", "paused", "done")
CATEGORIES = ("hardware", "software", "husbandry", "finance", "other")


# ── Request Models ──────────────────────────────────

class ProjectCreate(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    category: Literal["hardware", "software", "husbandry", "finance", "other"] = "other"
    stage: Literal["idea", "design", "prototype", "pilot", "rollout", "paused", "done"] = "idea"
    lane: Literal["now", "next", "later"] = "later"
    next_action: Optional[str] = None
    waiting_on: Optional[str] = None
    notes: Optional[str] = None
    track_rollout: bool = False


class ProjectUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=200)
    category: Optional[Literal["hardware", "software", "husbandry", "finance", "other"]] = None
    stage: Optional[Literal["idea", "design", "prototype", "pilot", "rollout", "paused", "done"]] = None
    lane: Optional[Literal["now", "next", "later"]] = None
    next_action: Optional[str] = None
    waiting_on: Optional[str] = None
    notes: Optional[str] = None
    track_rollout: Optional[bool] = None


class TaskCreate(BaseModel):
    project_id: Optional[int] = None
    title: str = Field(min_length=1, max_length=300)
    due_date: Optional[date] = None
    hw_work: bool = False
    hw_step: Optional[Literal["mua_vl", "thi_cong", "flash", "lap", "nghiem_thu"]] = None
    notes: Optional[str] = None


class TaskUpdate(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=300)
    due_date: Optional[date] = None
    status: Optional[Literal["open", "done", "skipped"]] = None
    skip_reason: Optional[str] = None
    hw_work: Optional[bool] = None
    hw_step: Optional[Literal["mua_vl", "thi_cong", "flash", "lap", "nghiem_thu"]] = None
    notes: Optional[str] = None


class RolloutUpdate(BaseModel):
    applied: bool
    note: Optional[str] = None


# ── Pure helpers (testable, no DB) ──────────────────

HW_STEPS = ("mua_vl", "thi_cong", "flash", "lap", "nghiem_thu")


def next_hw_step(current: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Bước kế tiếp của việc phần cứng → (hw_step mới, status mới).

    Chưa bắt đầu → mua_vl; qua hết nghiem_thu → done (mốc cuối giữ nguyên
    để mindmap hiển thị chuỗi tròn)."""
    if current is None:
        return HW_STEPS[0], None
    i = HW_STEPS.index(current)
    if i == len(HW_STEPS) - 1:
        return current, "done"
    return HW_STEPS[i + 1], None


def _as_date(v) -> Optional[date]:
    if isinstance(v, datetime):
        return v.date()
    return v if isinstance(v, date) else None


def compute_board_stats(projects: list[dict], tasks: list[dict],
                        rollouts: list[dict], today: date) -> dict:
    """Gom project × task × rollout thành payload board 1-call cho FE.

    today truyền vào (now_hcm().date()) — KHÔNG dùng date.today(): session DB
    là UTC, 00:00–06:59 giờ VN sẽ lệch một ngày (rule TZ của repo).
    """
    by_project: dict[int, dict] = {}
    overdue_total = due_today = 0
    for t in tasks:
        pid = t.get("project_id")
        st = by_project.setdefault(int(pid) if pid else 0, {
            "open": 0, "done": 0, "overdue": 0, "next_due": None})
        if t["status"] in ("done", "skipped"):
            st["done"] += 1
            continue
        st["open"] += 1
        due = _as_date(t.get("due_date"))
        if due:
            if due < today:
                st["overdue"] += 1
                overdue_total += 1
            elif due == today:
                due_today += 1
            if st["next_due"] is None or due < _as_date(st["next_due"]):
                st["next_due"] = due

    rollout_cnt: dict[int, dict] = {}
    for r in rollouts:
        c = rollout_cnt.setdefault(int(r["project_id"]), {"total": 0, "applied": 0})
        c["total"] += 1
        if r.get("applied"):
            c["applied"] += 1

    out_projects = []
    for p in projects:
        pid = int(p["id"])
        st = by_project.get(pid, {"open": 0, "done": 0, "overdue": 0, "next_due": None})
        rc = rollout_cnt.get(pid, {"total": 0, "applied": 0})
        row = {**p,
               "open_tasks": st["open"], "done_tasks": st["done"],
               "overdue_tasks": st["overdue"], "next_due": st["next_due"],
               "rollout_total": rc["total"], "rollout_applied": rc["applied"]}
        if p["stage"] != "done" and p["lane"] in ("now", "next"):
            row["blocked"] = bool(p.get("waiting_on"))
        out_projects.append(row)

    summary = {
        "overdue": overdue_total,
        "due_today": due_today,
        "waiting": sum(1 for p in projects
                       if p["stage"] not in ("done", "paused") and p.get("waiting_on")),
        "active": sum(1 for p in projects if p["stage"] != "done"),
    }
    return {"projects": out_projects, "summary": summary}


def _jsonify(rows: list[dict]) -> list[dict]:
    for r in rows:
        for k, v in r.items():
            if isinstance(v, (datetime, date)):
                r[k] = v.isoformat()
    return rows


# ── Board ───────────────────────────────────────────

@router.get("")
async def get_board(include_done: bool = False):
    """Toàn bộ sổ trong 1 call: projects (kèm stats) + tasks + rollout + barns."""
    where = "" if include_done else "WHERE stage <> 'done'"
    projects = [dict(r) for r in await db.fetch(
        f"SELECT * FROM plan_projects {where} "
        "ORDER BY CASE lane WHEN 'now' THEN 0 WHEN 'next' THEN 1 ELSE 2 END, updated_at DESC")]
    tasks = [dict(r) for r in await db.fetch(
        "SELECT * FROM plan_tasks WHERE status = 'open' "
        "   OR done_at > NOW() - INTERVAL '14 days' "
        "ORDER BY due_date NULLS LAST, id DESC")]
    rollouts = [dict(r) for r in await db.fetch("SELECT * FROM plan_project_barns")]
    barns = [dict(r) for r in await db.fetch(
        "SELECT id, name FROM barns WHERE id <> 'barn-test' ORDER BY id")]

    board = compute_board_stats(projects, tasks, rollouts, now_hcm().date())
    return {"ok": True, **board,
            "tasks": _jsonify(tasks), "barns": barns,
            "rollout": _jsonify(rollouts),
            "projects": _jsonify(board["projects"])}


# ── Projects ────────────────────────────────────────

@router.post("/projects")
async def create_project(body: ProjectCreate):
    data = body.model_dump()
    row = await db.fetchrow(
        """INSERT INTO plan_projects (title, category, stage, lane, next_action,
                                      waiting_on, notes, track_rollout)
           VALUES ($1,$2,$3,$4,$5,$6,$7,$8) RETURNING *""",
        data["title"], data["category"], data["stage"], data["lane"],
        data["next_action"], data["waiting_on"], data["notes"], data["track_rollout"])
    if data["track_rollout"]:
        await _ensure_rollout_rows(row["id"])
    return {"ok": True, "project": dict(row)}


@router.put("/projects/{project_id}")
async def update_project(project_id: int, body: ProjectUpdate):
    fields = body.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(400, "Không có trường nào để cập nhật")
    sets, args = [], []
    for i, (k, v) in enumerate(fields.items(), 1):
        sets.append(f"{k} = ${i}")
        args.append(v)
    if fields.get("stage") == "done":
        sets.append("done_at = NOW()")
    elif "stage" in fields:
        sets.append("done_at = NULL")
    sets.append("updated_at = NOW()")
    args.append(project_id)
    row = await db.fetchrow(
        f"UPDATE plan_projects SET {', '.join(sets)} WHERE id = ${len(args)} RETURNING *",
        *args)
    if not row:
        raise HTTPException(404, "Dự án không tồn tại")
    if fields.get("track_rollout"):
        await _ensure_rollout_rows(project_id)
    return {"ok": True, "project": dict(row)}


@router.delete("/projects/{project_id}")
async def delete_project(project_id: int):
    n = await db.execute("DELETE FROM plan_projects WHERE id = $1", project_id)
    if n.endswith("0"):
        raise HTTPException(404, "Dự án không tồn tại")
    return {"ok": True}


# ── Tasks ───────────────────────────────────────────

@router.post("/tasks")
async def create_task(body: TaskCreate):
    if body.project_id is not None:
        exists = await db.fetchval("SELECT 1 FROM plan_projects WHERE id = $1", body.project_id)
        if not exists:
            raise HTTPException(404, "Dự án không tồn tại")
    row = await db.fetchrow(
        """INSERT INTO plan_tasks (project_id, title, due_date, hw_work, hw_step, notes)
           VALUES ($1,$2,$3,$4,$5,$6) RETURNING *""",
        body.project_id, body.title, body.due_date,
        body.hw_work, body.hw_step if body.hw_work else None, body.notes)
    return {"ok": True, "task": dict(row)}


@router.put("/tasks/{task_id}")
async def update_task(task_id: int, body: TaskUpdate):
    fields = body.model_dump(exclude_none=True)
    if not fields:
        raise HTTPException(400, "Không có trường nào để cập nhật")
    sets, args = [], []
    for i, (k, v) in enumerate(fields.items(), 1):
        sets.append(f"{k} = ${i}")
        args.append(v)
    if "status" in fields:
        sets.append("done_at = " + ("NOW()" if fields["status"] in ("done", "skipped") else "NULL"))
    sets.append("updated_at = NOW()")
    args.append(task_id)
    row = await db.fetchrow(
        f"UPDATE plan_tasks SET {', '.join(sets)} WHERE id = ${len(args)} RETURNING *",
        *args)
    if not row:
        raise HTTPException(404, "Việc không tồn tại")
    return {"ok": True, "task": dict(row)}


@router.post("/tasks/{task_id}/advance")
async def advance_task(task_id: int):
    """Đẩy việc phần cứng sang mốc dây chuyền kế tiếp (qua mốc cuối → done)."""
    row = await db.fetchrow("SELECT * FROM plan_tasks WHERE id = $1", task_id)
    if not row:
        raise HTTPException(404, "Việc không tồn tại")
    if not row["hw_work"] or row["status"] != "open":
        raise HTTPException(400, "Chỉ đẩy mốc cho việc phần cứng đang mở")
    step, status = next_hw_step(row["hw_step"])
    updated = await db.fetchrow(
        """UPDATE plan_tasks SET hw_step = $2, status = COALESCE($3, status),
                   done_at = CASE WHEN $3 IS NOT NULL THEN NOW() ELSE done_at END,
                   updated_at = NOW()
             WHERE id = $1 RETURNING *""",
        task_id, step, status)
    return {"ok": True, "task": dict(updated)}


@router.delete("/tasks/{task_id}")
async def delete_task(task_id: int):
    n = await db.execute("DELETE FROM plan_tasks WHERE id = $1", task_id)
    if n.endswith("0"):
        raise HTTPException(404, "Việc không tồn tại")
    return {"ok": True}


# ── Rollout ─────────────────────────────────────────

@router.post("/projects/{project_id}/rollout/{barn_id}")
async def set_rollout(project_id: int, barn_id: str, body: RolloutUpdate):
    if not await db.fetchval("SELECT 1 FROM plan_projects WHERE id = $1", project_id):
        raise HTTPException(404, "Dự án không tồn tại")
    row = await db.fetchrow(
        """INSERT INTO plan_project_barns (project_id, barn_id, applied, applied_at, note)
           VALUES ($1,$2,$3, CASE WHEN $3 THEN NOW() ELSE NULL END, $4)
           ON CONFLICT (project_id, barn_id) DO UPDATE SET
               applied = EXCLUDED.applied,
               applied_at = CASE WHEN EXCLUDED.applied THEN COALESCE(plan_project_barns.applied_at, NOW()) ELSE NULL END,
               note = COALESCE(EXCLUDED.note, plan_project_barns.note)
           RETURNING *""",
        project_id, barn_id, body.applied, body.note)
    return {"ok": True, "rollout": dict(row)}


async def _ensure_rollout_rows(project_id: int) -> None:
    await db.execute(
        """INSERT INTO plan_project_barns (project_id, barn_id)
           SELECT $1, b.id FROM barns b WHERE b.id <> 'barn-test'
           ON CONFLICT (project_id, barn_id) DO NOTHING""",
        project_id)
