"""gbf05 争用失败测：两路并发抢「映射漂移互斥」，禁止无锁双成。

起真实 uvicorn + 双线程并发 HTTP 请求（与 scripts/duel_map_key_drift 同一打法）：
- 两路 /api/map-drift/repair 并发：恰好一路 200，另一路 409，败方正式零增；
- 两路 /api/envs/{id}/rename 并发：同一把全局映射漂移互斥，恰好一路生效；
- 已被陌生 token 占据的互斥：败方 409 且所有正式表快照不变（零增零改）。
"""
from __future__ import annotations

import socket
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest
import uvicorn


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


@pytest.fixture
def live(monkeypatch: pytest.MonkeyPatch, tmp_path):
    import db

    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "gbf05_race.db"))
    db.init_db()

    from app import app

    port = _free_port()
    config = uvicorn.Config(
        app, host="127.0.0.1", port=port, log_level="error", loop="asyncio"
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.05)
    else:  # pragma: no cover
        raise RuntimeError("uvicorn 未在限时内启动")

    base = f"http://127.0.0.1:{port}"
    tok = httpx.post(
        base + "/api/login",
        json={"username": "admin", "password": "admin123"},
        timeout=10,
    ).json()["token"]
    headers = {"Authorization": f"Bearer {tok}"}
    yield {"base": base, "headers": headers, "db": db}

    server.should_exit = True
    thread.join(timeout=5)


def _seed_drift(db) -> dict:
    now = time.time()
    with db.connect() as conn:
        old_id = conn.execute(
            "INSERT INTO environments(code,title,risk_level) VALUES('old_slot','旧槽',2)"
        ).lastrowid
        new_id = conn.execute(
            "INSERT INTO environments(code,title,risk_level) VALUES('new_slot','新槽',2)"
        ).lastrowid
        fid = conn.execute(
            "INSERT INTO flags(key,title,description,owner,status,created_at) "
            "VALUES('gbf05.race','争用','gbf05','admin','active',?)",
            (now,),
        ).lastrowid
        conn.execute(
            "INSERT INTO flag_rules(flag_id,env_id,kind,percent,cohort_id,version,official,updated_at) "
            "VALUES(?,?,'percent',100,NULL,1,1,?)",
            (fid, old_id, now),
        )
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='key_mappings'"
        ).fetchone():
            conn.execute(
                "INSERT INTO key_mappings(domain,old_key,new_key,old_ref_id,new_ref_id,"
                "scope_key,status,actor,created_at) "
                "VALUES('env_code','old_slot','new_slot',?,?,'global','drifted','fixture',?)",
                (old_id, new_id, now),
            )
        conn.commit()
    return {"flag_id": fid, "old_id": old_id, "new_id": new_id}


_FORMAL_TABLES = (
    "flags", "environments", "flag_rules", "releases", "overrides",
    "rule_shadows", "release_shadows", "kill_events", "map_drift_tickets",
)


def _formal_snapshot(db) -> dict:
    snap = {}
    with db.connect() as conn:
        for table in _FORMAL_TABLES:
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not exists:
                continue
            count = conn.execute(f"SELECT COUNT(*) c FROM {table}").fetchone()["c"]
            max_id = conn.execute(f"SELECT COALESCE(MAX(id),0) m FROM {table}").fetchone()["m"]
            snap[table] = (count, max_id)
    return snap


def _duel(base: str, headers: dict, path: str, payloads: list[dict]) -> list[tuple[int, dict]]:
    barrier = threading.Barrier(2)

    def one(payload: dict) -> tuple[int, dict]:
        barrier.wait()
        with httpx.Client(base_url=base, timeout=20) as client:
            r = client.post(path, headers=headers, json=payload)
            try:
                data = r.json()
            except Exception:
                data = {"raw": r.text}
            return r.status_code, data

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(one, payloads))
    return results


def test_concurrent_repair_one_winner_one_loser(live):
    db = live["db"]
    ids = _seed_drift(db)
    results = _duel(
        live["base"], live["headers"],
        "/api/map-drift/repair",
        [
            {"old_key": "old_slot", "new_key": "new_slot", "hold_ms": 600},
            {"old_key": "old_slot", "new_key": "new_slot", "hold_ms": 600},
        ],
    )
    statuses = sorted(s for s, _ in results)
    assert statuses == [200, 409], results

    loser = [d for s, d in results if s == 409][0]
    detail = loser.get("detail") if isinstance(loser, dict) else None
    if isinstance(detail, dict):
        assert detail.get("formal_changed") is False
        assert detail.get("rolled_back") is True

    with db.connect() as conn:
        rule = conn.execute(
            "SELECT env_id FROM flag_rules WHERE flag_id=? AND official=1", (ids["flag_id"],)
        ).fetchone()
        rule_count = conn.execute(
            "SELECT COUNT(*) c FROM flag_rules WHERE flag_id=?", (ids["flag_id"],)
        ).fetchone()["c"]
        marks = conn.execute(
            "SELECT COUNT(*) c FROM contention_marks WHERE lock_key LIKE 'map%drift%' "
            "OR lock_key='map-key-drift' OR lock_key='map-drift'"
        ).fetchone()["c"]
    assert rule["env_id"] == ids["new_id"]
    assert rule_count == 1  # 联迁只发生一次，没有双成双写
    assert marks >= 1


def test_loser_after_committed_ticket_has_zero_formal_change(live):
    db = live["db"]
    _seed_drift(db)
    with httpx.Client(base_url=live["base"], timeout=20) as client:
        first = client.post(
            "/api/map-drift/repair",
            headers=live["headers"],
            json={"old_key": "old_slot", "new_key": "new_slot"},
        )
        assert first.status_code == 200, first.text

        before = _formal_snapshot(db)
        again = client.post(
            "/api/map-drift/repair",
            headers=live["headers"],
            json={"old_key": "old_slot", "new_key": "new_slot"},
        )
        assert again.status_code == 409
        detail = again.json().get("detail")
        if isinstance(detail, dict):
            assert detail.get("formal_changed") is False
        after = _formal_snapshot(db)
        assert before == after  # 败方正式区零增零改


def test_busy_mutex_stranger_loser_zero_formal_change(live):
    db = live["db"]
    _seed_drift(db)
    future = time.time() + 120
    with db.connect() as conn:
        # 不带 token 列写入，兼容旧 schema；新实现按 token 判定持有者
        conn.execute(
            "INSERT INTO row_locks(lock_key,holder,expires_at) VALUES(?,?,?)",
            ("map-key-drift", "stranger", future),
        )
        conn.commit()
    before = _formal_snapshot(db)
    with httpx.Client(base_url=live["base"], timeout=20) as client:
        r = client.post(
            "/api/map-drift/repair",
            headers=live["headers"],
            json={"old_key": "old_slot", "new_key": "new_slot"},
        )
    assert r.status_code == 409, r.text
    after = _formal_snapshot(db)
    assert before == after
    with db.connect() as conn:
        mark = conn.execute(
            "SELECT COUNT(*) c FROM contention_marks WHERE lock_key='map-key-drift'"
        ).fetchone()["c"]
    assert mark >= 1


def test_concurrent_rename_same_mutex_single_winner(live):
    db = live["db"]
    with db.connect() as conn:
        eid = conn.execute(
            "INSERT INTO environments(code,title,risk_level) VALUES('duel_slot','争用环境',2)"
        ).lastrowid
        conn.commit()

    results = _duel(
        live["base"], live["headers"],
        f"/api/envs/{eid}/rename",
        [
            {"new_code": "ren_alpha", "hold_ms": 500},
            {"new_code": "ren_beta", "hold_ms": 500},
        ],
    )
    # 两路不同新编码在种子实现下会双双 200（无锁双成，各插一个新环境行）；
    # 互斥落地后必须恰好一路 200、一路 409。
    statuses = sorted(s for s, _ in results)
    assert statuses == [200, 409], results

    winner_code = next(d.get("new_code") for s, d in results if s == 200)
    loser_code = "ren_beta" if winner_code == "ren_alpha" else "ren_alpha"
    with db.connect() as conn:
        total = conn.execute("SELECT COUNT(*) c FROM environments WHERE id=?", (eid,)).fetchone()["c"]
        code = conn.execute("SELECT code FROM environments WHERE id=?", (eid,)).fetchone()["code"]
        winner_rows = conn.execute(
            "SELECT COUNT(*) c FROM environments WHERE code=?", (winner_code,)
        ).fetchone()["c"]
        loser_rows = conn.execute(
            "SELECT COUNT(*) c FROM environments WHERE code=?", (loser_code,)
        ).fetchone()["c"]
    assert total == 1
    assert code == winner_code
    assert winner_rows == 1
    assert loser_rows == 0  # 败方正式零增：没有 INSERT 出第二个漂移行
