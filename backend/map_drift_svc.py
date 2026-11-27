"""gbf05 映射键漂移：漂移检测 + 映射联迁（甲路径，同事务全成或整体回滚）。

抽象叙述里的「映射键 old_slot -> new_slot」在本产品落地为环境编码
（environments.code）这一求值映射键：正式账表以 env_id 跨表挂接，
env code 是求值侧把 env_code 解析成 env_id 的唯一钥匙。

历史埋雷（见 envs_svc.rename_env 旧实现）在更名时 INSERT 新环境行、
把旧行 code 改成 ``<code>__old``，却不联迁跨表 env_id，于是：
- 规则/发布/历史列表 JOIN 旧行，仍显示旧键（展示层各读面缓存了旧映射）；
- 求值按新 code 命中新空行，读不到正式规则。

本模块只贯彻甲路径：检测漂移 -> 抢「映射漂移互斥」命名锁（持有者令牌判定，
原子 UPSERT）-> 同一事务联迁所有带 env_id 的账表 + 映射台账 + 同票，
跨表账实联查通过后才提交；任何冲突/异常整体回滚，正式区零增。
不提供影子映射草案（乙路径），避免甲乙混用。
"""
from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import time
from typing import Any

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, ConfigDict

from audit_svc import write_audit, write_history
from auth import current_user, require_writer
from db import connect

router = APIRouter(prefix="/api/map-drift", tags=["map-drift"])
# 「映射漂移互斥」全局命名锁的两个同义键：主名对齐脚本 duel_map_key_drift，
# 别名对齐叙述「映射漂移互斥 / map drift」。
LOCK_KEY = "map-key-drift"
LOCK_KEY_ALIASES = ("map-key-drift", "map-drift")
LOCK_TTL_SECONDS = 30.0
DOMAIN_ENV = "env_code"
DUEL_FLAG_KEY = "gbf05.map_key_drift_duel"
FORMAL_TABLES = (
    "flag_rules",
    "releases",
    "overrides",
    "rule_shadows",
    "release_shadows",
    "kill_events",
    "kill_shadows",
    "change_history",
    "rollout_schedules",
)


# --------------------------------------------------------------------------- #
# 基础工具
# --------------------------------------------------------------------------- #
def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return bool(
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
        ).fetchone()
    )


def env_id_tables(conn: sqlite3.Connection) -> list[str]:
    """动态联查所有带 env_id 的账表，保证跨表联迁不漏表。"""
    out: list[str] = []
    for row in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    ).fetchall():
        name = row[0]
        if name.startswith("sqlite_") or name in ("map_drift_tickets", "key_mappings"):
            continue
        cols = [c[1] for c in conn.execute(f"PRAGMA table_info({name})").fetchall()]
        if "env_id" in cols:
            out.append(name)
    return out


def ticket_key_for(old_key: str, new_key: str, old_id: int, new_id: int) -> str:
    raw = f"{DOMAIN_ENV}|{old_key}>{new_key}|{old_id}>{new_id}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


# --------------------------------------------------------------------------- #
# 漂移检测（联查跨表账实）
# --------------------------------------------------------------------------- #
def _pair_counts(conn: sqlite3.Connection, old_id: int) -> dict[str, int]:
    counts: dict[str, int] = {}
    for table in env_id_tables(conn):
        n = conn.execute(
            f"SELECT COUNT(*) c FROM {table} WHERE env_id=?", (old_id,)
        ).fetchone()["c"]
        if n:
            counts[table] = int(n)
    return counts


def detect_drift(conn: sqlite3.Connection) -> dict[str, Any]:
    """返回漂移对与跨表挂旧键的账实计数。无漂移时 aligned=True。"""
    pairs: list[dict[str, Any]] = []
    seen: set[tuple[int, int]] = set()

    def add_pair(old_id: int, new_id: int, old_key: str, new_key: str, source: str) -> None:
        if old_id == new_id or (old_id, new_id) in seen:
            return
        old_row = conn.execute(
            "SELECT id, code FROM environments WHERE id=?", (old_id,)
        ).fetchone()
        new_row = conn.execute(
            "SELECT id, code FROM environments WHERE id=?", (new_id,)
        ).fetchone()
        if not old_row or not new_row:
            return
        seen.add((old_id, new_id))
        on_old = _pair_counts(conn, old_id)
        formal_on_old = int(
            conn.execute(
                "SELECT COUNT(*) c FROM flag_rules WHERE env_id=? AND official=1",
                (old_id,),
            ).fetchone()["c"]
        )
        pairs.append(
            {
                "old_env_id": old_id,
                "new_env_id": new_id,
                "old_key": old_key or old_row["code"],
                "new_key": new_key or new_row["code"],
                "source": source,
                "rows_on_old": on_old,
                "rows_on_old_total": sum(on_old.values()),
                "formal_on_old_key": formal_on_old,
                "pending": formal_on_old > 0 or sum(on_old.values()) > 0,
            }
        )

    # 来源 1：映射台账里登记的 drifted 票
    if _table_exists(conn, "key_mappings"):
        for km in conn.execute(
            "SELECT * FROM key_mappings WHERE domain=? AND status='drifted' ORDER BY id",
            (DOMAIN_ENV,),
        ).fetchall():
            add_pair(
                km["old_ref_id"], km["new_ref_id"],
                km["old_key"], km["new_key"], "key_mappings",
            ) if km["old_ref_id"] and km["new_ref_id"] else None

    # 来源 2：埋雷更名留下的 <code>__old 旧行 + 同 title/risk 的新 code 双行指纹。
    # 新行 code 是用户填的任意 new_code，不能靠剥后缀推得，按复制过去的 title/risk 配对。
    for old in conn.execute(
        "SELECT id, code, title, risk_level FROM environments "
        "WHERE code LIKE '%\\_\\_old' ESCAPE '\\'"
    ).fetchall():
        new = conn.execute(
            "SELECT id, code FROM environments "
            "WHERE title=? AND risk_level=? AND id<>? "
            "AND code NOT LIKE '%\\_\\_old' ESCAPE '\\' "
            "ORDER BY id DESC LIMIT 1",
            (old["title"], old["risk_level"], old["id"]),
        ).fetchone()
        if new:
            add_pair(old["id"], new["id"], old["code"], new["code"], "split_rename_fingerprint")

    pending_pairs = [p for p in pairs if p["pending"]]
    formal_on_old = sum(p["formal_on_old_key"] for p in pending_pairs)
    aligned = len(pending_pairs) == 0
    return {
        "domain": DOMAIN_ENV,
        "aligned": aligned,
        "drifted": not aligned,
        "has_drift": not aligned,
        "drift_pairs": len(pending_pairs),
        "detected_pairs": len(pairs),
        "formal_on_old_key": formal_on_old,
        "lock_key": LOCK_KEY,
        "lock_key_aliases": list(LOCK_KEY_ALIASES),
        "source_of_truth": "environments + key_mappings + cross_table env_id accounts",
        "pairs": pairs,
    }


def alignment_snapshot(conn: sqlite3.Connection) -> dict[str, Any]:
    """嵌入五个读面的轻量对齐结论。"""
    d = detect_drift(conn)
    return {
        "aligned": d["aligned"],
        "drift_pairs": d["drift_pairs"],
        "formal_on_old_key": d["formal_on_old_key"],
        "lock_key": LOCK_KEY,
        "domain": DOMAIN_ENV,
    }


def stale_env_ids(conn: sqlite3.Connection) -> set[int]:
    d = detect_drift(conn)
    return {p["old_env_id"] for p in d["pairs"] if p.get("pending")}


# --------------------------------------------------------------------------- #
# 映射漂移互斥：持有者令牌 + 原子条件 UPSERT
# --------------------------------------------------------------------------- #
def acquire_map_drift_mutex(holder: str, token: str) -> None:
    """占据全局映射漂移互斥。被其他有效 token 持有时写争用痕并抛 409。

    独立短事务：UPSERT 立即提交，锁行在联迁期间持久存在，
    因此并发第二路无需赌时序即可读到有效主。
    """
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = time.time()
        for key in LOCK_KEY_ALIASES:
            conn.execute(
                """
                INSERT INTO row_locks(lock_key, holder, token, expires_at)
                VALUES(?, ?, ?, ?)
                ON CONFLICT(lock_key) DO UPDATE SET
                    holder=excluded.holder,
                    token=excluded.token,
                    expires_at=excluded.expires_at
                WHERE row_locks.expires_at <= ? OR row_locks.token = ?
                """,
                (key, holder, token, now + LOCK_TTL_SECONDS, now, token),
            )
            row = conn.execute(
                "SELECT token, holder FROM row_locks WHERE lock_key=?", (key,)
            ).fetchone()
            if not row or row["token"] != token:
                winner = row["holder"] if row else "unknown"
                conn.execute(
                    "INSERT INTO contention_marks(lock_key, loser, winner, created_at) "
                    "VALUES(?, ?, ?, ?)",
                    (LOCK_KEY, holder, winner, now),
                )
                conn.commit()
                raise HTTPException(
                    status_code=409,
                    detail={
                        "code": "map_drift_mutex_busy",
                        "lock_key": key,
                        "winner": winner,
                        "formal_changed": False,
                        "rolled_back": True,
                        "message": "映射漂移互斥已被另一路占据，败方正式区零增",
                    },
                )
        conn.commit()
    except HTTPException:
        raise
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def release_map_drift_mutex(token: str) -> None:
    conn = connect()
    try:
        conn.execute("DELETE FROM row_locks WHERE token=?", (token,))
        conn.commit()
    except Exception:
        conn.rollback()
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 入参（宽容接收多种命名，供 old_slot/new_slot 叙述与既有 env code 口径）
# --------------------------------------------------------------------------- #
class RepairIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    old_key: str | None = None
    new_key: str | None = None
    old_code: str | None = None
    new_code: str | None = None
    source_key: str | None = None
    target_key: str | None = None
    from_key: str | None = None
    to_key: str | None = None
    old_env_id: int | None = None
    new_env_id: int | None = None
    source_env_id: int | None = None
    target_env_id: int | None = None
    hold_ms: int = 0


def _first(*vals: Any) -> Any:
    for v in vals:
        if v is not None and v != "":
            return v
    return None


def _normalize_repair(body: RepairIn) -> dict[str, Any]:
    extra = body.model_extra or {}
    old_key = _first(
        body.old_key, body.old_code, body.source_key, body.from_key,
        extra.get("from"), extra.get("old"),
    )
    new_key = _first(
        body.new_key, body.new_code, body.target_key, body.to_key,
        extra.get("to"), extra.get("new"),
    )
    old_id = _first(body.old_env_id, body.source_env_id, extra.get("env_id"))
    new_id = _first(body.new_env_id, body.target_env_id)
    return {
        "old_key": str(old_key).strip() if old_key else None,
        "new_key": str(new_key).strip() if new_key else None,
        "old_id": int(old_id) if old_id is not None else None,
        "new_id": int(new_id) if new_id is not None else None,
        "hold_ms": max(0, min(int(body.hold_ms or 0), 2000)),
    }


def _resolve_pair(conn: sqlite3.Connection, p: dict[str, Any]) -> dict[str, Any]:
    old_id, new_id = p["old_id"], p["new_id"]
    old_key, new_key = p["old_key"], p["new_key"]

    if old_id is not None and old_key is None:
        r = conn.execute("SELECT code FROM environments WHERE id=?", (old_id,)).fetchone()
        old_key = r["code"] if r else None
    if new_id is not None and new_key is None:
        r = conn.execute("SELECT code FROM environments WHERE id=?", (new_id,)).fetchone()
        new_key = r["code"] if r else None
    if old_key is not None and old_id is None:
        r = conn.execute("SELECT id FROM environments WHERE code=?", (old_key,)).fetchone()
        old_id = r["id"] if r else None
    if new_key is not None and new_id is None:
        r = conn.execute("SELECT id FROM environments WHERE code=?", (new_key,)).fetchone()
        new_id = r["id"] if r else None

    # 未显式给全：尝试取唯一待处理漂移对
    if old_id is None or new_id is None:
        d = detect_drift(conn)
        pending = [x for x in d["pairs"] if x.get("pending")]
        if len(pending) == 1:
            pair = pending[0]
            old_id = old_id or pair["old_env_id"]
            new_id = new_id or pair["new_env_id"]
            old_key = old_key or pair["old_key"]
            new_key = new_key or pair["new_key"]
        elif not pending and d["pairs"]:
            pair = d["pairs"][0]
            old_id = old_id or pair["old_env_id"]
            new_id = new_id or pair["new_env_id"]
            old_key = old_key or pair["old_key"]
            new_key = new_key or pair["new_key"]

    if old_id is None or new_id is None:
        raise HTTPException(400, detail="无法定位漂移对，请提供 old_key/new_key 或 old_env_id/new_env_id")
    old = conn.execute("SELECT * FROM environments WHERE id=?", (old_id,)).fetchone()
    new = conn.execute("SELECT * FROM environments WHERE id=?", (new_id,)).fetchone()
    if not old or not new:
        raise HTTPException(404, detail="漂移两端环境行不存在")
    return {
        "old_id": old_id, "new_id": new_id,
        "old_key": old_key or old["code"], "new_key": new_key or new["code"],
    }


# --------------------------------------------------------------------------- #
# 甲路径：漂移检测 + 映射联迁同事务
# --------------------------------------------------------------------------- #
def run_repair(user: dict[str, Any], body: RepairIn) -> dict[str, Any]:
    p = _normalize_repair(body)
    token = secrets.token_hex(8)
    acquire_map_drift_mutex(user["username"], token)
    if p["hold_ms"]:
        # 仅用于并发决斗/争用测试，保证两路在互斥窗口内相撞；上限 2s。
        time.sleep(p["hold_ms"] / 1000.0)
    try:
        return _repair_in_txn(user, p)
    finally:
        release_map_drift_mutex(token)


def _repair_in_txn(user: dict[str, Any], p: dict[str, Any]) -> dict[str, Any]:
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        pair = _resolve_pair(conn, p)
        old_id, new_id = pair["old_id"], pair["new_id"]
        old_key, new_key = pair["old_key"], pair["new_key"]
        if old_id == new_id:
            conn.rollback()
            return {
                "ok": True, "mode": "official", "aligned": True,
                "same_ref": True, "old_key": old_key, "new_key": new_key,
                "migrated": {}, "lock_key": LOCK_KEY,
            }

        tkey = ticket_key_for(old_key, new_key, old_id, new_id)
        prior = conn.execute(
            "SELECT id, winner FROM map_drift_tickets WHERE ticket_key=?", (tkey,)
        ).fetchone() if _table_exists(conn, "map_drift_tickets") else None
        if prior:
            conn.rollback()
            raise HTTPException(
                409,
                detail={
                    "code": "map_drift_already_committed",
                    "ticket_key": tkey,
                    "winner": prior["winner"],
                    "formal_changed": False,
                    "rolled_back": True,
                    "message": "该映射漂移同票已联迁，重复/并发败方正式区零增",
                },
            )

        # —— 同事务联迁所有跨表 env_id 账 ——
        migrated: dict[str, int] = {}
        for table in env_id_tables(conn):
            cur = conn.execute(
                f"UPDATE {table} SET env_id=? WHERE env_id=?", (new_id, old_id)
            )
            if cur.rowcount:
                migrated[table] = int(cur.rowcount)

        # —— 跨表账实联查：旧 id 不得再有任何账 ——
        leftover: dict[str, int] = {}
        for table in env_id_tables(conn):
            n = conn.execute(
                f"SELECT COUNT(*) c FROM {table} WHERE env_id=?", (old_id,)
            ).fetchone()["c"]
            if n:
                leftover[table] = int(n)
        if leftover:
            conn.rollback()
            raise HTTPException(
                409,
                detail={
                    "code": "map_drift_cross_table_check_failed",
                    "leftover": leftover,
                    "formal_changed": False,
                    "rolled_back": True,
                },
            )

        now = time.time()
        report = json.dumps(migrated, ensure_ascii=False)
        cur = conn.execute(
            "INSERT INTO map_drift_tickets(ticket_key,domain,old_key,new_key,"
            "old_ref_id,new_ref_id,winner,status,report_json,created_at) "
            "VALUES(?,?,?,?,?,?,?, 'committed', ?, ?)",
            (tkey, DOMAIN_ENV, old_key, new_key, old_id, new_id,
             user["username"], report, now),
        )
        ticket_id = cur.lastrowid
        km = conn.execute(
            "SELECT id FROM key_mappings WHERE domain=? AND old_key=? AND new_key=?",
            (DOMAIN_ENV, old_key, new_key),
        ).fetchone() if _table_exists(conn, "key_mappings") else None
        if km:
            conn.execute(
                "UPDATE key_mappings SET status='committed', ticket_key=?, actor=?, "
                "migrated_json=?, resolved_at=? WHERE id=?",
                (tkey, user["username"], report, now, km["id"]),
            )
        else:
            conn.execute(
                "INSERT INTO key_mappings(domain,old_key,new_key,old_ref_id,new_ref_id,"
                "scope_key,status,ticket_key,actor,migrated_json,created_at,resolved_at) "
                "VALUES(?,?,?,?,?, 'global','committed', ?, ?, ?, ?, ?)",
                (DOMAIN_ENV, old_key, new_key, old_id, new_id, tkey,
                 user["username"], report, now, now),
            )

        write_history(
            conn, user["username"], "map_drift_repair",
            f"映射联迁 {old_key}->{new_key}，同票 {tkey}，跨 {len(migrated)} 表",
            flag_id=None, env_id=new_id,
        )
        write_audit(
            conn, user["username"], "map_drift_repair",
            "map_drift_ticket", ticket_id, tkey,
        )
        conn.commit()
        return {
            "ok": True,
            "mode": "official",
            "path": "jia_detect_and_co_migrate_same_txn",
            "winner": True,
            "aligned": True,
            "lock_key": LOCK_KEY,
            "ticket_key": tkey,
            "old_key": old_key,
            "new_key": new_key,
            "old_env_id": old_id,
            "new_env_id": new_id,
            "migrated": migrated,
            "migrated_total": sum(migrated.values()),
            "rules_migrated": True,
        }
    except HTTPException:
        raise
    except sqlite3.IntegrityError as exc:
        conn.rollback()
        raise HTTPException(
            409,
            detail={
                "code": "map_drift_migration_conflict",
                "error": str(exc),
                "formal_changed": False,
                "rolled_back": True,
                "message": "联迁撞唯一约束，整事务回滚，正式区零增",
            },
        ) from exc
    except Exception as exc:  # noqa: BLE001
        conn.rollback()
        raise HTTPException(500, detail=f"映射联迁失败已回滚: {exc}") from exc
    finally:
        conn.close()


# --------------------------------------------------------------------------- #
# 决斗夹具「映射已漂列表仍旧」
# --------------------------------------------------------------------------- #
def seed_duel_case(
    conn: sqlite3.Connection,
    old_key: str = "old_slot",
    new_key: str = "new_slot",
) -> dict[str, Any]:
    """幂等构造/重置决斗漂移夹具：正式规则挂 old 行，new 行空映射。"""
    now = time.time()

    def env_by_code(code: str) -> int:
        row = conn.execute("SELECT id FROM environments WHERE code=?", (code,)).fetchone()
        if row:
            return row["id"]
        return conn.execute(
            "INSERT INTO environments(code,title,risk_level) VALUES(?,?,2)",
            (code, f"决斗映射槽 {code}"),
        ).lastrowid

    old_id = env_by_code(old_key)
    new_id = env_by_code(new_key)

    flag = conn.execute("SELECT id FROM flags WHERE key=?", (DUEL_FLAG_KEY,)).fetchone()
    if flag:
        fid = flag["id"]
    else:
        fid = conn.execute(
            "INSERT INTO flags(key,title,description,owner,status,created_at) "
            "VALUES(?,?,?, 'admin','active',?)",
            (DUEL_FLAG_KEY, "映射键漂移决斗", "fixture 映射已漂列表仍旧", now),
        ).lastrowid

    # 重置正式规则：new 上的决斗规则删掉，old 上保证一条 percent=100
    conn.execute(
        "DELETE FROM flag_rules WHERE flag_id=? AND env_id=? AND official=1",
        (fid, new_id),
    )
    old_rule = conn.execute(
        "SELECT id FROM flag_rules WHERE flag_id=? AND env_id=? AND official=1",
        (fid, old_id),
    ).fetchone()
    if old_rule:
        conn.execute(
            "UPDATE flag_rules SET kind='percent', percent=100, cohort_id=NULL, updated_at=? "
            "WHERE id=?",
            (now, old_rule["id"]),
        )
    else:
        conn.execute(
            "INSERT INTO flag_rules(flag_id,env_id,kind,percent,cohort_id,version,"
            "official,updated_at) VALUES(?,?,'percent',100,NULL,1,1,?)",
            (fid, old_id, now),
        )

    tkey = ticket_key_for(old_key, new_key, old_id, new_id)
    conn.execute("DELETE FROM map_drift_tickets WHERE ticket_key=?", (tkey,))
    conn.execute(
        "DELETE FROM key_mappings WHERE domain=? AND old_key=? AND new_key=?",
        (DOMAIN_ENV, old_key, new_key),
    )
    conn.execute(
        "INSERT INTO key_mappings(domain,old_key,new_key,old_ref_id,new_ref_id,"
        "scope_key,status,actor,created_at) "
        "VALUES(?,?,?,?,?, 'global','drifted','duel-setup',?)",
        (DOMAIN_ENV, old_key, new_key, old_id, new_id, now),
    )
    conn.execute("DELETE FROM row_locks WHERE lock_key IN (?,?)", LOCK_KEY_ALIASES)
    return {
        "flag_id": fid, "old_env_id": old_id, "new_env_id": new_id,
        "old_key": old_key, "new_key": new_key, "ticket_key": tkey,
    }


# --------------------------------------------------------------------------- #
# HTTP 接口
# --------------------------------------------------------------------------- #
@router.get("")
@router.get("/status")
@router.get("/detect")
def map_drift_status(authorization: str | None = Header(default=None)):
    current_user(authorization)
    with connect() as conn:
        return detect_drift(conn)


@router.get("/snapshot")
def map_drift_snapshot(
    old_key: str = "old_slot",
    new_key: str = "new_slot",
    authorization: str | None = Header(default=None),
):
    current_user(authorization)
    with connect() as conn:
        old = conn.execute("SELECT id FROM environments WHERE code=?", (old_key,)).fetchone()
        new = conn.execute("SELECT id FROM environments WHERE code=?", (new_key,)).fetchone()
        snap: dict[str, Any] = {"old_key": old_key, "new_key": new_key}
        if old:
            snap["old_env_id"] = old["id"]
            snap["rows_on_old"] = _pair_counts(conn, old["id"])
        if new:
            snap["new_env_id"] = new["id"]
            snap["rows_on_new"] = _pair_counts(conn, new["id"])
        totals = {}
        for table in FORMAL_TABLES:
            if _table_exists(conn, table):
                totals[table] = conn.execute(
                    f"SELECT COUNT(*) c FROM {table}"
                ).fetchone()["c"]
        snap["formal_totals"] = totals
        snap["alignment"] = alignment_snapshot(conn)
        return snap


class DuelSetupIn(BaseModel):
    old_key: str = "old_slot"
    new_key: str = "new_slot"


@router.post("/duel-setup")
def map_drift_duel_setup(
    body: DuelSetupIn, authorization: str | None = Header(default=None)
):
    user = current_user(authorization)
    require_writer(user)
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        info = seed_duel_case(conn, body.old_key, body.new_key)
        write_history(
            conn, user["username"], "map_drift_duel_setup",
            f"布置决斗夹具：{body.old_key} 已漂 / 列表仍旧", env_id=info["old_env_id"],
        )
        conn.commit()
        result = dict(info)
        result["snapshot"] = {
            "rows_on_old": _pair_counts(conn, info["old_env_id"]),
        }
        return result


@router.post("/repair")
@router.post("/migrate")
def map_drift_repair(
    body: RepairIn, authorization: str | None = Header(default=None)
):
    user = current_user(authorization)
    require_writer(user)
    return run_repair(user, body)


# 同义命名空间，兼容 mapping/drift 与 map-key-drift 叫法
alias_router = APIRouter(prefix="/api/mapping", tags=["mapping-alias"])
alias_router.add_api_route("/drift", map_drift_status, methods=["GET"])
alias_router.add_api_route("/repair", map_drift_repair, methods=["POST"])
alias_router.add_api_route("/migrate", map_drift_repair, methods=["POST"])

key_drift_router = APIRouter(prefix="/api/map-key-drift", tags=["map-key-drift-alias"])
key_drift_router.add_api_route("/status", map_drift_status, methods=["GET"])
key_drift_router.add_api_route("/detect", map_drift_status, methods=["GET"])
key_drift_router.add_api_route("/repair", map_drift_repair, methods=["POST"])
key_drift_router.add_api_route("/migrate", map_drift_repair, methods=["POST"])
key_drift_router.add_api_route("/duel-setup", map_drift_duel_setup, methods=["POST"])
