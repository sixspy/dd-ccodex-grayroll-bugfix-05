#!/usr/bin/env python3
"""gbf05 脚本并发双请求 duel_map_key_drift。

对运行中的 grayroll 服务发起两路并发的「映射漂移联迁」请求，验证：
  1. 恰好一路 200（赢家同事务联迁），另一路 409（映射漂移互斥败方）；
  2. 败方响应 formal_changed=false / rolled_back=true，正式区零增；
  3. 联迁后 /api/map-drift/status aligned=true，列表与求值同源 new_slot；
  4. 再补一发同票败请求，正式表计数/最大 id 快照前后逐表相等。

仅用标准库，系统 python3 即可运行：
  python3 scripts/duel_map_key_drift.py --base-url http://127.0.0.1:8020
退出码 0 表示互斥与零增口径全部成立，1 表示口径被违反，2 表示环境/连接问题。
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

DEFAULT_BASE = os.environ.get("GRAYROLL_BASE_URL", "http://127.0.0.1:8020")


def call(method: str, url: str, token: str | None = None, payload: dict | None = None,
         timeout: float = 20.0):
    data = None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8") or "null")
    except urllib.error.HTTPError as exc:
        try:
            body = json.loads(exc.read().decode("utf-8") or "null")
        except Exception:
            body = None
        return exc.code, body
    except Exception as exc:  # connection refused etc.
        raise SystemExit(f"[duel] 无法连接 {url}：{exc}（可用 --base-url 指定地址）")


def login(base: str, user: str, password: str) -> str:
    status, body = call("POST", f"{base}/api/login",
                        payload={"username": user, "password": password})
    if status != 200 or not body or "token" not in body:
        raise SystemExit(f"[duel] 登录失败 status={status} body={body}")
    return body["token"]


def duel_repair(base: str, token: str, old_key: str, new_key: str, hold_ms: int):
    barrier = threading.Barrier(2)

    def one(_idx: int):
        barrier.wait()  # 尽量同时发出，钉死并发
        return call("POST", f"{base}/api/map-drift/repair", token, {
            "old_key": old_key, "new_key": new_key, "hold_ms": hold_ms,
        })

    with ThreadPoolExecutor(max_workers=2) as pool:
        return list(pool.map(one, [0, 1]))


def main() -> int:
    ap = argparse.ArgumentParser(description="gbf05 映射键漂移互斥并发决斗")
    ap.add_argument("--base-url", default=DEFAULT_BASE)
    ap.add_argument("--user", default="admin")
    ap.add_argument("--password", default="admin123")
    ap.add_argument("--old-key", default="old_slot")
    ap.add_argument("--new-key", default="new_slot")
    ap.add_argument("--hold-ms", type=int, default=600)
    args = ap.parse_args()
    base = args.base_url.rstrip("/")
    failures: list[str] = []

    print(f"[duel] 目标 {base}  映射键 {args.old_key} -> {args.new_key}")
    token = login(base, args.user, args.password)
    print("[duel] 登录保持：已取得 Bearer token")

    st, setup = call("POST", f"{base}/api/map-drift/duel-setup", token, {
        "old_key": args.old_key, "new_key": args.new_key,
    })
    if st != 200:
        print(f"[duel] 决斗夹具布置失败 {st} {setup}")
        return 2
    print(f"[duel] 夹具「映射已漂列表仍旧」已布置 old_env={setup['old_env_id']} "
          f"new_env={setup['new_env_id']} ticket={setup['ticket_key']}")

    results = duel_repair(base, token, args.old_key, args.new_key, args.hold_ms)
    statuses = sorted(s for s, _ in results)
    print(f"[duel] 两路并发 /api/map-drift/repair 状态码：{statuses}")
    for i, (s, b) in enumerate(results):
        code = (b or {}).get("detail", {}).get("code") if isinstance(b, dict) else None
        print(f"        route#{i} -> {s} code={code}")

    if statuses != [200, 409]:
        failures.append(f"期望恰好 [200,409]，实际 {statuses}（疑似无锁双成或双败）")

    loser = next(((s, b) for s, b in results if s == 409), None)
    if loser:
        detail = (loser[1] or {}).get("detail") or {}
        if detail.get("formal_changed") is not False:
            failures.append("争用败方未声明 formal_changed=false")
        if detail.get("rolled_back") is not True:
            failures.append("争用败方未声明 rolled_back=true")

    st, status = call("GET", f"{base}/api/map-drift/status", token)
    if st == 200:
        print(f"[duel] 漂移检测 aligned={status.get('aligned')} "
              f"drift_pairs={status.get('drift_pairs')} formal_on_old={status.get('formal_on_old_key')}")
        if status.get("aligned") is not True:
            failures.append("联迁后 /status 仍未 aligned")
    else:
        failures.append(f"/status 异常 {st}")

    # 列表与求值同源核验
    st, rules = call("GET", f"{base}/api/rules", token)
    if st == 200:
        duel_rows = [r for r in rules.get("official", []) if r.get("flag_key") == "gbf05.map_key_drift_duel"]
        env_code = duel_rows[0]["env_code"] if duel_rows else None
        print(f"[duel] 规则列表中决斗规则的环境键：{env_code}")
        if env_code != args.new_key:
            failures.append(f"列表仍显示 {env_code}，未与新键 {args.new_key} 同源")

    st, ev = call("POST", f"{base}/api/evaluate", token, {
        "flag_key": "gbf05.map_key_drift_duel",
        "env_code": args.new_key, "subject_key": "duel-subject",
    })
    if st == 200:
        print(f"[duel] 求值按新键：reason={ev.get('reason')} enabled={ev.get('enabled')} "
              f"canonical={ev.get('canonical_env_code')}")
        if ev.get("reason") != "rule":
            failures.append("求值按新键仍读不到正式规则")
        if ev.get("canonical_env_code") != args.new_key:
            failures.append("求值规范环境键与新键不同源")
    else:
        failures.append(f"求值请求失败 {st} {ev}")

    # 补一发同票败请求：逐表 formal 快照必须零变化
    st, snap_before = call("GET", f"{base}/api/map-drift/snapshot?old_key={args.old_key}&new_key={args.new_key}", token)
    totals_before = (snap_before or {}).get("formal_totals", {})
    st2, solo_loser = call("POST", f"{base}/api/map-drift/repair", token, {
        "old_key": args.old_key, "new_key": args.new_key,
    })
    time.sleep(0.05)
    st3, snap_after = call("GET", f"{base}/api/map-drift/snapshot?old_key={args.old_key}&new_key={args.new_key}", token)
    totals_after = (snap_after or {}).get("formal_totals", {})
    print(f"[duel] 同票补刀状态={st2}（期望 409）；正式表快照一致={totals_before == totals_after}")
    if st2 != 409:
        failures.append(f"同票重复联迁应 409，实际 {st2}")
    if totals_before != totals_after:
        failures.append(f"败方造成正式表变化：before={totals_before} after={totals_after}")

    print()
    print("【争用叙述】")
    print("两路请求在 Barrier 后同时撞向全局「映射漂移互斥」(map-key-drift/map-drift)。")
    print("互斥以持有者令牌 + 原子条件 UPSERT 占据：赢家提交联迁票并在 hold 窗口内持锁，")
    print("败方的条件 UPSERT 不命中自身 token，遂写 contention_marks 并退回 409；败方事务在")
    print("任何正式写之前即终止（同票路径则在联查命中已 committed 票后整体 rollback），故正式")
    print(f"映射、规则、发布、历史等账表零增零改。本次并发状态码 {statuses}，"
          f"同票补刀 {st2}，快照逐表相等={totals_before == totals_after}。")
    print()
    if failures:
        print("[duel] 未通过：")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("[duel] 通过：漂移后列表与求值同源；争用败方正式零增。grayroll-bugfix-05 口径成立。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
