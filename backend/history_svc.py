"""变更历史。"""
from __future__ import annotations

from fastapi import APIRouter, Header

from auth import current_user
from db import connect
from map_drift_svc import alignment_snapshot

router = APIRouter(prefix="/api/history", tags=["history"])


@router.get("")
def list_history(authorization: str | None = Header(default=None), limit: int = 100):
    current_user(authorization)
    with connect() as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT h.*, f.key AS flag_key, e.code AS env_code
                FROM change_history h
                LEFT JOIN flags f ON f.id=h.flag_id
                LEFT JOIN environments e ON e.id=h.env_id
                ORDER BY h.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        ]
        mapping = alignment_snapshot(conn)
    # 联迁后 LEFT JOIN 得到的 env_code 即规范映射键；显式给前端一个同源字段
    for r in rows:
        r["canonical_env_code"] = r.get("env_code")
    return {
        "items": rows, "mapping": mapping,
        "aligned": mapping["aligned"], "mapping_aligned": mapping["aligned"],
    }
