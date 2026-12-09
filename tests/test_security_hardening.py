# -*- coding: utf-8 -*-
"""Tests cho các bản vá audit bảo mật 2026-12-09 (S1–S4).

S1: SESSION_SECRET không còn fallback hardcoded — env → file → tự sinh.
S2: toàn bộ router /api/sync chốt sau require_admin.
S3: require_auth enforcement server-side (must_change_password / inactive).
S4: _get_source_file chọn đúng sketch mother, không nhặt con esp-*.ino.
"""
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

REPO = Path(__file__).resolve().parents[1]


# ── S1: session secret ─────────────────────────────────────────

def test_auth_source_has_no_hardcoded_secret():
    src = (REPO / "src" / "server" / "auth.py").read_text(encoding="utf-8")
    assert "CFARM_SESSION_SECRET" in src
    assert "_resolve_session_secret" in src
    # Không được gán thẳng chuỗi hằng vào SESSION_SECRET nữa
    assert not re.search(r'SESSION_SECRET\s*=\s*[\'"]', src)
    for dead in ("cfarm-dev-secret", "change-me", "secret123"):
        assert dead not in src


def test_secret_resolution_env_wins(monkeypatch, tmp_path):
    from src.server import auth
    monkeypatch.setenv("CFARM_SESSION_SECRET", "x" * 64)
    monkeypatch.setattr(auth, "_SECRET_FILE", tmp_path / ".session_secret")
    secret, source = auth._resolve_session_secret()
    assert (secret, source) == ("x" * 64, "env")


def test_secret_resolution_file_next(monkeypatch, tmp_path):
    from src.server import auth
    f = tmp_path / ".session_secret"
    f.write_text("y" * 64, encoding="ascii")
    monkeypatch.delenv("CFARM_SESSION_SECRET", raising=False)
    monkeypatch.setattr(auth, "_SECRET_FILE", f)
    secret, source = auth._resolve_session_secret()
    assert (secret, source) == ("y" * 64, "file")


def test_secret_resolution_generates_and_persists(monkeypatch, tmp_path):
    from src.server import auth
    f = tmp_path / "sub" / ".session_secret"
    monkeypatch.delenv("CFARM_SESSION_SECRET", raising=False)
    monkeypatch.setattr(auth, "_SECRET_FILE", f)
    secret, source = auth._resolve_session_secret()
    assert source == "generated"
    assert re.fullmatch(r"[0-9a-f]{64}", secret)
    assert f.read_text(encoding="ascii").strip() == secret  # sống qua restart


# ── S2: /api/sync chốt require_admin ───────────────────────────

def test_sync_router_requires_admin():
    from src.server.auth import require_admin
    from src.server.routes.sync import router
    deps = [d.dependency for d in router.dependencies]
    assert require_admin in deps


def test_sync_source_no_longer_claims_open():
    src = (REPO / "src" / "server" / "routes" / "sync.py").read_text(encoding="utf-8")
    assert "dependencies=[Depends(require_admin)]" in src


# ── S3: require_auth gate ──────────────────────────────────────

def _req(path):
    return SimpleNamespace(url=SimpleNamespace(path=path))


def _user(uid=1):
    return {"id": uid, "username": "u", "role": "admin"}


@pytest.fixture()
def gate(monkeypatch):
    """(set_flags, call) — set_flags(rows|None|Exception) rồi gọi require_auth."""
    from src.server import auth

    auth._gate_cache.clear()

    def set_flags(result):
        async def fake_fetchrow(sql, *args):
            if isinstance(result, Exception):
                raise result
            return result
        monkeypatch.setattr(auth.db, "fetchrow", fake_fetchrow)

    async def call(path="/api/farm/x", user=None):
        return await auth.require_auth(_req(path), user if user is not None else _user())

    yield set_flags, call
    auth._gate_cache.clear()


def test_gate_no_user_401(gate):
    import asyncio
    from fastapi import HTTPException
    _, call = gate
    with pytest.raises(HTTPException) as ei:
        asyncio.run(call(user=None))
    assert ei.value.status_code == 401


def test_gate_must_change_403_with_code(gate):
    import asyncio
    from fastapi import HTTPException
    set_flags, call = gate
    set_flags({"active": True, "must_change_password": True})
    with pytest.raises(HTTPException) as ei:
        asyncio.run(call())
    assert ei.value.status_code == 403
    assert ei.value.detail["code"] == "password_change_required"


def test_gate_auth_prefix_exempt(gate):
    """Đổi mật khẩu nằm dưới /api/auth/* — phải tới được kể cả khi còn cờ."""
    import asyncio
    set_flags, call = gate
    set_flags({"active": True, "must_change_password": True})
    out = asyncio.run(call(path="/api/auth/change-password"))
    assert out["username"] == "u"


def test_gate_inactive_401(gate):
    import asyncio
    from fastapi import HTTPException
    set_flags, call = gate
    set_flags({"active": False, "must_change_password": False})
    with pytest.raises(HTTPException) as ei:
        asyncio.run(call())
    assert ei.value.status_code == 401


def test_gate_user_deleted_401(gate):
    import asyncio
    from fastapi import HTTPException
    set_flags, call = gate
    set_flags(None)  # row không còn
    with pytest.raises(HTTPException) as ei:
        asyncio.run(call())
    assert ei.value.status_code == 401


def test_gate_db_error_fails_open(gate):
    import asyncio
    set_flags, call = gate
    set_flags(RuntimeError("db down"))
    out = asyncio.run(call())  # không nổ, không đá văng hàng loạt
    assert out["id"] == 1


def test_gate_ttl_cache_single_query(gate, monkeypatch):
    import asyncio
    from src.server import auth
    set_flags, call = gate
    queries = []

    async def counting(sql, *args):
        queries.append(sql)
        return {"active": True, "must_change_password": False}
    monkeypatch.setattr(auth.db, "fetchrow", counting)
    asyncio.run(call())
    asyncio.run(call())
    assert len(queries) == 1  # lần 2 ăn cache 60s


def test_change_password_invalidates_gate_cache(monkeypatch):
    import asyncio
    from src.server import auth
    uid = 77
    auth._gate_cache[uid] = (0.0, {"active": True, "must_change": True})
    old_hash = auth.hash_password("old-pass")

    async def fake_fetchrow(sql, *args):
        return {"password_hash": old_hash}

    executed = []

    async def fake_execute(sql, *args):
        executed.append(args)

    monkeypatch.setattr(auth.db, "fetchrow", fake_fetchrow)
    monkeypatch.setattr(auth.db, "execute", fake_execute)
    ok = asyncio.run(auth.change_password(uid, "old-pass", "new-pass-123"))
    assert ok and executed
    assert uid not in auth._gate_cache  # hết 403 treo sau khi đổi mật khẩu


# ── S4: firmware mother selector ───────────────────────────────

def test_source_file_prefers_folder_name_in_tmp(tmp_path, monkeypatch):
    from src.iot import firmware_service as fs
    folder = tmp_path / "esp32_relay_4ch_hybrid"
    folder.mkdir()
    (folder / "esp-61878.ino").write_text("// child with dead cloud baked in", encoding="utf-8")
    (folder / "esp32_relay_4ch_hybrid.ino").write_text("// mother", encoding="utf-8")
    (folder / "esp32_relay_4ch_hybrid.template.ino").write_text("// template", encoding="utf-8")
    monkeypatch.setattr(fs, "FIRMWARE_SOURCE_DIR", tmp_path)
    svc = fs.FirmwareService()
    got = svc._get_source_file("relay_4ch")
    assert got is not None and got.name == "esp32_relay_4ch_hybrid.ino"


def test_source_file_fallback_skips_children(tmp_path, monkeypatch):
    """Không có file trùng tên folder (relay_1ch_mother.ino) — vẫn phải đúng,
    nhưng con esp-*.ino không được thắng."""
    from src.iot import firmware_service as fs
    folder = tmp_path / "relay_1ch"
    folder.mkdir()
    (folder / "relay_1ch_mother.ino").write_text("// mother", encoding="utf-8")
    (folder / "esp-999.ino").write_text("// child", encoding="utf-8")
    monkeypatch.setattr(fs, "FIRMWARE_SOURCE_DIR", tmp_path)
    svc = fs.FirmwareService()
    got = svc._get_source_file("relay_1ch")
    assert got is not None and got.name == "relay_1ch_mother.ino"


def test_source_file_real_repo_relay4ch_is_mother():
    """Anchor trên repo thật: bug 2026-12-09 — esp-61878.ino xếp trước mother."""
    from src.iot.firmware_service import FirmwareService, FIRMWARE_SOURCE_DIR
    folder = FIRMWARE_SOURCE_DIR / "esp32_relay_4ch_hybrid"
    if not (folder / "esp-61878.ino").exists():
        pytest.skip("esp-61878.ino not present in this checkout")
    got = FirmwareService()._get_source_file("relay_4ch")
    assert got.name == "esp32_relay_4ch_hybrid.ino"


def test_source_file_unknown_type_is_none():
    from src.iot.firmware_service import FirmwareService
    assert FirmwareService()._get_source_file("nonexistent_type") is None
