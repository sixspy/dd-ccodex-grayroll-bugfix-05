"""环境目录。"""
from __future__ import annotations

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel

from auth import current_user
from db import connect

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


@router.post("/{env_id}/rename")
def rename_env(env_id: int, body: EnvRenameIn, authorization: str | None = Header(default=None)):
    """BUGFIX-05 埋雷：更名只插新 code 行，不迁 flag_rules.env_id。"""
    current_user(authorization)
    new_code = (body.new_code or "").strip()
    if len(new_code) < 2:
        raise HTTPException(400, detail="新编码过短")
    with connect() as conn:
        old = conn.execute("SELECT * FROM environments WHERE id=?", (env_id,)).fetchone()
        if not old:
            raise HTTPException(404, detail="环境不存在")
        # 故意：INSERT 新环境，旧 id 规则仍挂旧 env，新编码求值找不到规则
        conn.execute(
            "INSERT INTO environments(code, title, risk_level) VALUES(?,?,?)",
            (new_code, old["title"], old["risk_level"]),
        )
        conn.execute("UPDATE environments SET code=? WHERE id=?", (old["code"] + "__old", env_id))
        conn.commit()
    return {"renamed": True, "old_id": env_id, "new_code": new_code, "rules_migrated": False}
