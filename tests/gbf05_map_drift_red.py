"""gbf05 失败测甲：映射键 old_slot -> new_slot 漂移后，正式映射不得仍挂旧键。

复现链夹具「映射已漂列表仍旧」：
- environments 里 old_slot / new_slot 一对漂移行；
- 正式 flag_rules / releases / change_history 仍挂 old_env_id；
- 列表 JOIN 旧行显示旧键，求值按 new_slot 命中新空行读空。

甲路径口径：漂移检测与映射联迁必须同一事务完成，否则正式区零增回滚。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app import app


def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path):
    import db

    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "gbf05_red.db"))
    db.init_db()
    return db


def _headers(client: TestClient) -> dict:
    tok = client.post(
        "/api/login", json={"username": "admin", "password": "admin123"}
    ).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


def _seed_drift(db, old_key: str = "old_slot", new_key: str = "new_slot") -> dict:
    """夹具「映射已漂列表仍旧」。直接落库，不依赖待建的修复接口。"""
    now = time.time()
    with db.connect() as conn:
        old_id = conn.execute(
            "INSERT INTO environments(code,title,risk_level) VALUES(?,?,?)",
            (old_key, "映射旧槽", 2),
        ).lastrowid
        new_id = conn.execute(
            "INSERT INTO environments(code,title,risk_level) VALUES(?,?,?)",
            (new_key, "映射新槽", 2),
        ).lastrowid
        fid = conn.execute(
            "INSERT INTO flags(key,title,description,owner,status,created_at) "
            "VALUES(?,?,?,?,?,?)",
            ("gbf05.map_slot", "映射槽漂移", "gbf05 fixture", "admin", "active", now),
        ).lastrowid
        conn.execute(
            "INSERT INTO flag_rules(flag_id,env_id,kind,percent,cohort_id,version,official,updated_at) "
            "VALUES(?,?, 'percent', 100, NULL, 1, 1, ?)",
            (fid, old_id, now),
        )
        conn.execute(
            "INSERT INTO releases(flag_id,env_id,version,summary,status,official,published_at,published_by) "
            "VALUES(?,?,1,'漂移前发布','published',1,?,'admin')",
            (fid, old_id, now),
        )
        conn.execute(
            "INSERT INTO change_history(flag_id,env_id,action,detail,actor,created_at) "
            "VALUES(?,?,'publish','漂移前历史','admin',?)",
            (fid, old_id, now),
        )
        has_km = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='key_mappings'"
        ).fetchone()
        if has_km:
            conn.execute(
                "INSERT INTO key_mappings(domain,old_key,new_key,old_ref_id,new_ref_id,"
                "scope_key,status,actor,created_at) "
                "VALUES('env_code',?,?,?,?,'global','drifted','fixture',?)",
                (old_key, new_key, old_id, new_id, now),
            )
        conn.commit()
    return {"flag_id": fid, "old_id": old_id, "new_id": new_id,
            "flag_key": "gbf05.map_slot", "old_key": old_key, "new_key": new_key}


def test_fixture_leaves_formal_mapping_on_old_key(monkeypatch, tmp_path):
    """见红基线：夹具本身确实漂移——规则挂旧 id，求值按新键读空。"""
    db = _isolated(monkeypatch, tmp_path)
    ids = _seed_drift(db)
    with TestClient(app) as client:
        h = _headers(client)
        ev = client.post(
            "/api/evaluate",
            headers=h,
            json={"flag_key": ids["flag_key"], "env_code": ids["new_key"], "subject_key": "u-1"},
        )
        assert ev.status_code == 200
        assert ev.json()["reason"] == "no_official_rule"  # 新键读空 = 病征


def test_official_mapping_co_migrates_off_old_key(monkeypatch, tmp_path):
    """失败测甲主测：联迁后正式映射（规则/发布/历史）全部离开旧键。"""
    db = _isolated(monkeypatch, tmp_path)
    ids = _seed_drift(db)
    with TestClient(app) as client:
        h = _headers(client)
        r = client.post(
            "/api/map-drift/repair",
            headers=h,
            json={"old_key": ids["old_key"], "new_key": ids["new_key"]},
        )
        assert r.status_code == 200, r.text
        body = r.json()
        assert body.get("mode") == "official"
        assert body.get("aligned") is True

        with db.connect() as conn:
            rule = conn.execute(
                "SELECT env_id FROM flag_rules WHERE flag_id=? AND official=1",
                (ids["flag_id"],),
            ).fetchone()
            rel = conn.execute(
                "SELECT env_id FROM releases WHERE flag_id=?", (ids["flag_id"],)
            ).fetchone()
            hist = conn.execute(
                "SELECT env_id FROM change_history WHERE flag_id=? AND detail='漂移前历史'",
                (ids["flag_id"],),
            ).fetchone()
        assert rule["env_id"] == ids["new_id"]
        assert rel["env_id"] == ids["new_id"]
        assert hist["env_id"] == ids["new_id"]

        rules = client.get("/api/rules", headers=h).json()["official"]
        row = [x for x in rules if x["flag_id"] == ids["flag_id"]][0]
        assert row["env_code"] == ids["new_key"]

        ev = client.post(
            "/api/evaluate",
            headers=h,
            json={"flag_key": ids["flag_key"], "env_code": ids["new_key"], "subject_key": "u-1"},
        ).json()
        assert ev["reason"] == "rule"
        assert ev["enabled"] is True


def test_migration_conflict_rolls_back_with_zero_formal_change(monkeypatch, tmp_path):
    """同事务口径：联迁撞唯一约束时整体回滚，正式区零增零改。"""
    db = _isolated(monkeypatch, tmp_path)
    ids = _seed_drift(db)
    now = time.time()
    with db.connect() as conn:
        # 在新 env 上预先放一条同 (flag, official=1) 规则，制造联迁唯一键冲突
        conn.execute(
            "INSERT INTO flag_rules(flag_id,env_id,kind,percent,cohort_id,version,official,updated_at) "
            "VALUES(?,?,'percent',0,NULL,9,1,?)",
            (ids["flag_id"], ids["new_id"], now),
        )
        conn.commit()

    def snapshot():
        with db.connect() as conn:
            return {
                "rules": conn.execute("SELECT COUNT(*) c FROM flag_rules").fetchone()["c"],
                "old": dict(conn.execute(
                    "SELECT env_id, percent FROM flag_rules WHERE flag_id=? AND env_id=?",
                    (ids["flag_id"], ids["old_id"])).fetchone()),
                "new": dict(conn.execute(
                    "SELECT env_id, percent FROM flag_rules WHERE flag_id=? AND env_id=?",
                    (ids["flag_id"], ids["new_id"])).fetchone()),
                "hist_old": conn.execute(
                    "SELECT COUNT(*) c FROM change_history WHERE env_id=?", (ids["old_id"],)
                ).fetchone()["c"],
                "tickets": conn.execute(
                    "SELECT COUNT(*) c FROM sqlite_master WHERE type='table' AND name='map_drift_tickets'"
                ).fetchone()["c"],
            }

    before = snapshot()
    with TestClient(app) as client:
        h = _headers(client)
        r = client.post(
            "/api/map-drift/repair",
            headers=h,
            json={"old_key": ids["old_key"], "new_key": ids["new_key"]},
        )
        assert r.status_code in (400, 409), r.text
    after = snapshot()
    assert before["rules"] >= 2
    assert after["rules"] == before["rules"]  # 整体回滚，规则总数零增
    assert after["old"] == {"env_id": ids["old_id"], "percent": 100}
    assert after["new"] == {"env_id": ids["new_id"], "percent": 0}
    assert after["hist_old"] == 1  # 连历史表的联迁也随事务回滚


def test_rename_in_place_no_longer_splits_mapping(monkeypatch, tmp_path):
    """埋雷端点正本清源：更名原地改码，不再插新行把规则留在旧 id。"""
    db = _isolated(monkeypatch, tmp_path)
    with TestClient(app) as client:
        h = _headers(client)
        r = client.post("/api/envs/2/rename", headers=h, json={"new_code": "pre"})
        assert r.status_code == 200, r.text
        assert r.json().get("rules_migrated") is True
        with db.connect() as conn:
            env2 = conn.execute("SELECT code FROM environments WHERE id=2").fetchone()["code"]
            pre = conn.execute("SELECT COUNT(*) c FROM environments WHERE code='pre'").fetchone()["c"]
            old_mark = conn.execute(
                "SELECT COUNT(*) c FROM environments WHERE code LIKE '%__old'"
            ).fetchone()["c"]
        assert env2 == "pre"
        assert pre == 1
        assert old_mark == 0
        rules = client.get("/api/rules", headers=h).json()["official"]
        row = [x for x in rules if x["flag_key"] == "search.vector_recall"][0]
        assert row["env_code"] == "pre"
        ev = client.post(
            "/api/evaluate",
            headers=h,
            json={"flag_key": "search.vector_recall", "env_code": "pre", "subject_key": "u-1"},
        )
        assert ev.status_code == 200
        assert ev.json()["reason"] == "rule"


def test_legacy_split_rename_fingerprint_auto_migrates(monkeypatch, tmp_path):
    """真实历史埋雷数据：staging__old 旧行 + 同 title 的 pre 新行，空 body 也能检测并联迁。"""
    db = _isolated(monkeypatch, tmp_path)
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO environments(code,title,risk_level) VALUES('pre','预发环境',2)"
        )
        conn.execute("UPDATE environments SET code='staging__old' WHERE id=2")
        conn.commit()
    with TestClient(app) as client:
        h = _headers(client)
        det = client.get("/api/map-drift/status", headers=h).json()
        pair = [p for p in det["pairs"] if p["pending"]][0]
        assert pair["old_key"] == "staging__old"
        assert pair["new_key"] == "pre"
        assert pair["formal_on_old_key"] >= 1

        r = client.post("/api/map-drift/repair", headers=h, json={})
        assert r.status_code == 200, r.text
        assert r.json()["new_key"] == "pre"

        row = [
            x for x in client.get("/api/rules", headers=h).json()["official"]
            if x["flag_key"] == "search.vector_recall"
        ][0]
        assert row["env_code"] == "pre"
        ev = client.post(
            "/api/evaluate",
            headers=h,
            json={"flag_key": "search.vector_recall", "env_code": "pre", "subject_key": "u-1"},
        ).json()
        assert ev["reason"] == "rule"
        assert ev["canonical_env_code"] == "pre"
        assert client.get("/api/map-drift/status", headers=h).json()["aligned"] is True
