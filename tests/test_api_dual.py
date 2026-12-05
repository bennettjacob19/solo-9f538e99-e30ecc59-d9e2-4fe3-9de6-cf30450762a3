"""双 VLAN 场景 Flask 路由层测试（用 test_client，不占端口）。

运行：python3 -I tests/test_api_dual.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from server import create_app  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def main():
    app = create_app()
    app.testing = True
    client = app.test_client()

    print("[G] 场景切换与初始快照")
    r = client.post("/api/scenario", json={"scenario": "dual"})
    d = r.get_json()
    check("切 dual 返回 200", r.status_code == 200, r.status_code)
    s = d["state"]
    check("快照 scenario=dual、vlans=[10,20]",
          s["scenario"] == "dual" and s["vlans"] == [10, 20])
    check("H3/H4 同 MAC",
          next(h for h in s["hosts"] if h["id"] == "H3")["mac"]
          == next(h for h in s["hosts"] if h["id"] == "H4")["mac"])
    r = client.post("/api/scenario", json={"scenario": "nope"})
    check("未知场景 404", r.status_code == 404, r.status_code)

    print("[H] 同地址收发与 VLAN 判定")
    r = client.post("/api/frames", json={"src": "H1", "dst": "AA:BB:CC:00:00:03"})
    f = r.get_json()["frame"]
    check("H1→…0003 送达 1 次", r.status_code == 200 and f["delivered"] and f["accept_count"] == 1)
    check("帧 vlan=10", f["vlan"] == 10)
    accepted = [x["host_id"] for x in f["receipts"] if x["accepted"]]
    check("收件人是 H3", accepted == ["H3"], str(accepted))
    check("H4 无收据", all(x["host_id"] != "H4" for x in f["receipts"]))
    r = client.post("/api/frames", json={"src": "H2", "dst": "AA:BB:CC:00:00:03"})
    f2 = r.get_json()["frame"]
    accepted2 = [x["host_id"] for x in f2["receipts"] if x["accepted"]]
    check("H2→…0003（VLAN20）收件人是 H4", f2["vlan"] == 20 and accepted2 == ["H4"], str(accepted2))
    r = client.post("/api/frames", json={"src": "H1", "dst": "AA:BB:CC:99:99:99"})
    f3 = r.get_json()["frame"]
    check("未知 MAC 不送达", not f3["delivered"] and f3["accept_count"] == 0)
    r = client.post("/api/frames", json={"src": "H1", "dst": "ZZ"})
    check("非法目的 404", r.status_code == 404, r.status_code)

    print("[I] 改配冲突整批拒绝")
    r = client.post("/api/vlan/reassign",
                    json={"assignments": {"H3": 20, "H1": 20}, "mac_policy": "clear"})
    check("冲突返回 409", r.status_code == 409, r.status_code)
    payload = r.get_json()
    check("返回 conflicts 明细",
          any(c["vlan"] == 20 and c["mac"] == "AA:BB:CC:00:00:03" for c in payload["conflicts"]),
          str(payload.get("conflicts")))
    s = client.get("/api/state").get_json()
    check("拒绝后 H3 仍属 VLAN10",
          next(h for h in s["hosts"] if h["id"] == "H3")["vlan"] == 10)
    check("拒绝后计数不变（已发 3 帧）", s["stats"]["frames_sent"] == 3, s["stats"]["frames_sent"])
    r = client.post("/api/vlan/reassign", json={"assignments": {"H3": 30}})
    check("非法 VLAN 返回 400", r.status_code == 400, r.status_code)
    r = client.post("/api/vlan/reassign", json={"assignments": {}})
    check("空 assignments 返回 400", r.status_code == 400, r.status_code)

    print("[J] H3↔H4 对调生效与改配后通信")
    r = client.post("/api/vlan/reassign",
                    json={"assignments": {"H3": 20, "H4": 10}, "mac_policy": "keep"})
    d = r.get_json()
    check("对调 200 且 applied", r.status_code == 200 and d["action"]["applied"] is True)
    check("受影响 VLAN 为 [10,20]", d["action"]["affected_vlans"] == [10, 20])
    s = d["state"]
    check("快照 H3=20/H4=10",
          next(h for h in s["hosts"] if h["id"] == "H3")["vlan"] == 20
          and next(h for h in s["hosts"] if h["id"] == "H4")["vlan"] == 10)
    check("keep 策略未删表项", d["action"]["removed_entries"] == 0)
    r = client.post("/api/frames", json={"src": "H1", "dst": "AA:BB:CC:00:00:03"})
    f4 = r.get_json()["frame"]
    accepted4 = [x["host_id"] for x in f4["receipts"] if x["accepted"]]
    check("对调后 H1→…0003 收件人变为 H4、恰好一次",
          f4["delivered"] and f4["accept_count"] == 1 and accepted4 == ["H4"], str(accepted4))

    print("[K] clear 策略与按 VLAN 清表")
    client.post("/api/vlan/reassign",
                json={"assignments": {"H3": 10, "H4": 20}, "mac_policy": "clear"})
    s = client.get("/api/state").get_json()
    check("clear 对调后受影响 VLAN 表项清空", s["stats"]["mac_entries_total"] == 0,
          s["stats"]["mac_entries_total"])
    client.post("/api/frames", json={"src": "H1", "dst": "H3"})
    r = client.post("/api/mac/clear", json={"vlan": 20})
    check("按 VLAN20 清表 200", r.status_code == 200)
    r = client.post("/api/mac/clear", json={"vlan": 99})
    check("未知 VLAN 清表 400", r.status_code == 400, r.status_code)
    r = client.post("/api/mac/prune", json={})
    check("prune 可调用且含 removed_count",
          r.status_code == 200 and "removed_count" in r.get_json()["action"])

    print("[L] 复位与切回 ring")
    r = client.post("/api/reset", json={})
    s = r.get_json()["state"]
    check("复位后仍在 dual 且归属回初始",
          s["scenario"] == "dual"
          and next(h for h in s["hosts"] if h["id"] == "H3")["vlan"] == 10
          and s["stats"]["frames_sent"] == 0)
    client.post("/api/scenario", json={"scenario": "ring"})
    s = client.get("/api/state").get_json()
    check("切回 ring：单 VLAN、H4 MAC 恢复",
          s["vlans"] == [1]
          and next(h for h in s["hosts"] if h["id"] == "H4")["mac"] == "AA:BB:CC:00:00:04")
    r = client.post("/api/vlan/reassign", json={"assignments": {"H1": 1}})
    check("ring 下改配被拒 400", r.status_code == 400, r.status_code)

    print(f"\n双 VLAN API 测试结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
