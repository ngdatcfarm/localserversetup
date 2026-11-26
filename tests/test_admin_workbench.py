"""Admin workbench — SQL guard tests (security boundary, no DB needed).

SELECT-only guard là lớp phòng thủ thứ NHẤT; lớp thứ hai là READ ONLY
transaction trong run_readonly (không test được ở đây — cần DB sống).
"""
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.server.routes.admin import validate_select_sql


@pytest.mark.parametrize("sql", [
    "SELECT 1",
    "  select a from t ;",
    "WITH x AS (SELECT 1) SELECT * FROM x",
    "SELECT 1 -- comment\n",
    "/* c */ SELECT 2",
    "SELECT count(*) FROM cycles c JOIN barns b ON b.id=c.barn_id WHERE c.status='active'",
])
def test_select_accepted(sql):
    assert validate_select_sql(sql)  # không raise


@pytest.mark.parametrize("sql", [
    "",
    "   ",
    "UPDATE t SET a=1",
    "DELETE FROM t",
    "INSERT INTO t VALUES (1)",
    "DROP TABLE products",
    "SELECT 1; SELECT 2",            # nhiều câu
    "SELECT * INTO bak FROM t",      # tạo bảng
    "EXPLAIN SELECT 1",              # có thể chạy DDL bên trong (ANALYZE)
    "COPY t TO '/tmp/x.csv'",
    "VACUUM",
    "CALL some_proc()",
    "SET timezone='UTC'",
])
def test_non_select_rejected(sql):
    with pytest.raises(HTTPException) as ei:
        validate_select_sql(sql)
    assert ei.value.status_code == 400


def test_block_comment_cannot_hide_write():
    with pytest.raises(HTTPException):
        validate_select_sql("/* SELECT */ DELETE FROM users")


def test_line_comment_stripped_but_not_bypass():
    with pytest.raises(HTTPException):
        validate_select_sql("SELECT 1 -- ok\n; DROP TABLE t")
