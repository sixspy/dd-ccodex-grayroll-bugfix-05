"""环境目录。"""
from __future__ import annotations

import time
import secrets

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from audit_svc import write_audit, write_history
from auth import current_user, require_writer
from db import connect
from map_drift_svc import (
    LOCK_KEY,
    acquire_map_drift_mutex,
    release_map_drift_mutex,
)

router = APIRouter(prefix="/api/envs", tags=["envs"])


@router.get("")
def list_envs(authorization: str | None = Header(default=None)):
    current_user(authorization)
    with connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM environments ORDER BY risk_level, id").fetchall()]
    return {"items": rows}


@router.get("/{env_id}")
def get_env(env_id: int, authorization: str | None = Header(default=None)):
    current_user(authorization)
    with connect() as conn:
        row = conn.execute("SELECT * FROM environments WHERE id=?", (env_id,)).fetchone()
    if not row:
        raise HTTPException(404, detail="环境不存在")
    return dict(row)


class EnvRenameIn(BaseModel):
    new_code: str
    # 并发决斗/争用测试用的持锁窗口（毫秒，上限 2000），普通调用不传
    hold_ms: int = 0


@router.post("/{env_id}/rename")
def rename_env(env_id: int, body: EnvRenameIn, authorization: str | None = Header(default=None)):
    """gbf05 甲路径正本：映射键原地漂移。

    旧埋雷实现 INSERT 新环境行并把旧 code 改成 <code>__old，却不联迁
    flag_rules 等跨表 env_id，导致列表显旧键、求值按新键读空。
    现在在「映射漂移互斥」下原地 UPDATE code：主键不变，所有跨表账自然
    仍指向同一行；并写 key_mappings 台账与变更/审计。并发第二路 409 且正式零改。
    """
    user = current_user(authorization)
    require_writer(user)
    new_code = (body.new_code or "").strip()
    if len(new_code) < 2:
        raise HTTPException(400, detail="新编码过短")
    hold_ms = max(0, min(int(body.hold_ms or 0), 2000))
    token = secrets.token_hex(8)
    acquire_map_drift_mutex(user["username"], token)
    if hold_ms:
        time.sleep(hold_ms / 1000.0)
    try:
        with connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT * FROM environments WHERE id=?", (env_id,)).fetchone()
            if not old:
                conn.rollback()
                raise HTTPException(404, detail="环境不存在")
            clash = conn.execute(
                "SELECT id FROM environments WHERE code=? AND id<>?", (new_code, env_id)
            ).fetchone()
            if clash:
                conn.rollback()
                raise HTTPException(409, detail="新编码已被其他环境占用")
            old_code = old["code"]
            if old_code == new_code:
                conn.rollback()
                return {
                    "renamed": False, "unchanged": True, "old_id": env_id,
                    "new_code": new_code, "rules_migrated": True, "lock_key": LOCK_KEY,
                }
            now = time.time()
            conn.execute("UPDATE environments SET code=? WHERE id=?", (new_code, env_id))
            has_km = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='key_mappings'"
            ).fetchone()
            if has_km:
                conn.execute(
                    "INSERT INTO key_mappings(domain,old_key,new_key,old_ref_id,new_ref_id,"
                    "scope_key,status,ticket_key,actor,migrated_json,created_at,resolved_at) "
                    "VALUES('env_code',?,?,?,?,'global','committed',NULL,?,"
                    "'{\"in_place\":true}',?,?)",
                    (old_code, new_code, env_id, env_id, user["username"], now, now),
                )
            write_history(
                conn, user["username"], "env_rename",
                f"环境映射键原地漂移 {old_code} -> {new_code}，跨表外键不悬空",
                env_id=env_id,
            )
            write_audit(conn, user["username"], "env_rename", "environment", env_id,
                        f"{old_code}->{new_code}")
            conn.commit()
        return {
            "renamed": True,
            "in_place": True,
            "mode": "official",
            "old_id": env_id,
            "env_id": env_id,
            "old_code": old_code,
            "new_code": new_code,
            # 主键未变，规则无需改 id；该字段显式纠正埋雷期的 False 契约
            "rules_migrated": True,
            "lock_key": LOCK_KEY,
        }
    finally:
        release_map_drift_mutex(token)
