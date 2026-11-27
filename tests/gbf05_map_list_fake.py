"""gbf05 失败测乙：列表不得把旧映射当成「已对齐」假绿。

展示层（规则/求值/历史/发布/总览五个读面）各自缓存了一份映射 JOIN，
漂移后列表仍渲染旧键且没有任何失配信号 = 假绿。
修复后五个读面给出同一个 alignment 结论；联迁后列表与求值同源 new_slot。
"""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from app import app


def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path):
    import db

    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "gbf05_fake.db"))
    db.init_db()
    return db


def _headers(client: TestClient) -> dict:
    tok = client.post(
        "/api/login", json={"username": "admin", "password": "admin123"}
    ).json()["token"]
    return {"Authorization": f"Bearer {tok}"}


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
            "VALUES('gbf05.list_fake','列表假绿','gbf05','admin','active',?)",
            (now,),
        ).lastrowid
        conn.execute(
            "INSERT INTO flag_rules(flag_id,env_id,kind,percent,cohort_id,version,official,updated_at) "
            "VALUES(?,?,'percent',100,NULL,1,1,?)",
            (fid, old_id, now),
        )
        conn.execute(
            "INSERT INTO releases(flag_id,env_id,version,summary,status,official,published_at,published_by) "
            "VALUES(?,? ,1,'漂移前发布','published',1,?,'admin')",
            (fid, old_id, now),
        )
        conn.execute(
            "INSERT INTO change_history(flag_id,env_id,action,detail,actor,created_at) "
            "VALUES(?,?,'publish','漂移前历史','admin',?)",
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


def test_rules_list_flags_drift_instead_of_fake_aligned(monkeypatch, tmp_path):
    db = _isolated(monkeypatch, tmp_path)
    ids = _seed_drift(db)
    with TestClient(app) as client:
        h = _headers(client)
        body = client.get("/api/rules", headers=h).json()
        mapping = body.get("mapping") or {}
        assert mapping.get("aligned") is False, "漂移未检出，列表在假绿"
        assert mapping.get("formal_on_old_key", 0) >= 1
        row = [x for x in body["official"] if x["flag_id"] == ids["flag_id"]][0]
        assert row["env_code"] == "old_slot"
        assert row.get("mapping_stale") is True, "旧键行必须被标 stale，而不是冒充已对齐"


def test_all_five_surfaces_report_same_drift(monkeypatch, tmp_path):
    """假绿分属不同服务：五个读面都必须承认漂移，禁止单点凑齐三红。"""
    db = _isolated(monkeypatch, tmp_path)
    _seed_drift(db)
    with TestClient(app) as client:
        h = _headers(client)
        rules = client.get("/api/rules", headers=h).json()
        board = client.get("/api/evaluate/board", headers=h).json()
        history = client.get("/api/history", headers=h).json()
        releases = client.get("/api/releases", headers=h).json()
        dashboard = client.get("/api/dashboard", headers=h).json()

        assert rules["mapping"]["aligned"] is False
        assert board["mapping"]["aligned"] is False
        assert history["mapping"]["aligned"] is False
        assert releases["mapping"]["aligned"] is False
        assert dashboard["map_drift"]["aligned"] is False
        # 同源的漂移对数口径一致
        assert rules["mapping"]["drift_pairs"] == dashboard["map_drift"]["drift_pairs"]


def test_after_migration_list_and_eval_share_source(monkeypatch, tmp_path):
    db = _isolated(monkeypatch, tmp_path)
    ids = _seed_drift(db)
    with TestClient(app) as client:
        h = _headers(client)
        r = client.post(
            "/api/map-drift/repair",
            headers=h,
            json={"old_key": "old_slot", "new_key": "new_slot"},
        )
        assert r.status_code == 200, r.text

        rules = client.get("/api/rules", headers=h).json()
        assert rules["mapping"]["aligned"] is True
        row = [x for x in rules["official"] if x["flag_id"] == ids["flag_id"]][0]
        assert row["env_code"] == "new_slot"
        assert row.get("mapping_stale") is False

        ev = client.post(
            "/api/evaluate",
            headers=h,
            json={"flag_key": "gbf05.list_fake", "env_code": "new_slot", "subject_key": "u-9"},
        ).json()
        assert ev["reason"] == "rule"
        # 列表渲染的环境键 与 求值解析出的规范环境键 必须同源相等
        assert row["env_code"] == ev["canonical_env_code"] == "new_slot"
        assert ev["mapping_aligned"] is True

        assert client.get("/api/evaluate/board", headers=h).json()["mapping"]["aligned"] is True
        assert client.get("/api/history", headers=h).json()["mapping"]["aligned"] is True
        assert client.get("/api/releases", headers=h).json()["mapping"]["aligned"] is True
        dash = client.get("/api/dashboard", headers=h).json()
        assert dash["map_drift"]["aligned"] is True

        rel = client.get("/api/releases", headers=h).json()
        rel_row = [x for x in rel["official"] if x["flag_id"] == ids["flag_id"]][0]
        assert rel_row["env_code"] == "new_slot"
        hist = client.get("/api/history", headers=h).json()["items"]
        assert any(x.get("env_code") == "new_slot" and x["detail"] == "漂移前历史" for x in hist)
