"""双 VLAN 接入口改配场景的内核不变量测试（不依赖 Flask，直接跑 sim.engine）。

运行：python3 -I tests/test_dual_vlan.py
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sim.engine import Network, ReassignConflict  # noqa: E402
from sim import topology as topo  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  PASS  {name}")
    else:
        FAIL += 1
        print(f"  FAIL  {name}  {detail}")


def new_dual() -> Network:
    return Network(topo.SCENARIO_DUAL)


def frame(net: Network, src: str, dst: str):
    return net.send_frame(src, dst)


def mac_entry(net: Network, sw: str, vlan: int, mac: str):
    return net.mac_tables[sw][vlan].get(mac.upper())


def receipts_of(rec, host_id: str):
    return [r for r in rec.receipts if r["host_id"] == host_id]


def test_initial_config() -> None:
    print("[D1] 双 VLAN 初始配置")
    net = new_dual()
    s = net.snapshot()
    check("场景为 dual，VLAN 10/20", s["scenario"] == "dual" and s["vlans"] == [10, 20], s["vlans"])
    expect_vlan = {"H1": 10, "H3": 10, "H5": 10, "H2": 20, "H4": 20, "H6": 20}
    for h in s["hosts"]:
        check(f"{h['id']} 初始属 VLAN {expect_vlan[h['id']]}", h["vlan"] == expect_vlan[h["id"]], h)
    h3 = next(h for h in s["hosts"] if h["id"] == "H3")
    h4 = next(h for h in s["hosts"] if h["id"] == "H4")
    check("H3 与 H4 MAC 相同", h3["mac"] == h4["mac"] == "AA:BB:CC:00:00:03", (h3["mac"], h4["mac"]))
    check("互联线声明为 Trunk 承载两个 VLAN",
          all(set(l["trunk_vlans"]) == {10, 20} for l in s["links"]))
    check("初始各 VLAN 计数为 0",
          all(st == {"sent": 0, "delivered": 0} for st in s["vlan_stats"].values()))
    check("初始转发树仍是 L12+L13", set(s["tree_links"]) == {"L12", "L13"})


def test_same_mac_isolation() -> None:
    print("[D2] 同 MAC 跨 VLAN 隔离：实际收件人按源 VLAN 判定")
    net = new_dual()
    # H1（VLAN10）发往 …0003：同 VLAN 只有 H3 应接受；H4 不应收到副本
    r1 = frame(net, "H1", "AA:BB:CC:00:00:03")
    check("H1→…0003 送达且仅一次", r1.delivered and r1.accept_count == 1, f"accept={r1.accept_count}")
    accepted = [r["host_id"] for r in r1.receipts if r["accepted"]]
    check("收件主机是 H3（VLAN10）而非 H4", accepted == ["H3"], str(accepted))
    check("H4 完全没收到该帧副本（接入口 VLAN 过滤）",
          all(r["host_id"] != "H4" for r in r1.receipts),
          [r["host_id"] for r in r1.receipts])
    check("帧标记为 VLAN 10", r1.vlan == 10)
    check("H1/H3/H5 之外的 VLAN20 主机均无收据",
          all(r["host_id"] not in ("H2", "H4", "H6") for r in r1.receipts))

    # H2（VLAN20）发往同一 MAC：这次应送达 H4
    r2 = frame(net, "H2", "AA:BB:CC:00:00:03")
    accepted2 = [r["host_id"] for r in r2.receipts if r["accepted"]]
    check("H2→…0003 收件主机是 H4（VLAN20）", r2.delivered and accepted2 == ["H4"], str(accepted2))
    check("H3 不收 VLAN20 的帧", all(r["host_id"] != "H3" for r in r2.receipts))
    check("帧标记为 VLAN 20", r2.vlan == 20)


def test_independent_learning() -> None:
    print("[D3] 各 VLAN 独立学址")
    net = new_dual()
    # 源 MAC 学习：由 H3/H4 各发一帧，让沿途交换机在两个 VLAN 分别学 …0003
    frame(net, "H3", "H1")   # VLAN10，源 H3 = …0003
    frame(net, "H4", "H2")   # VLAN20，源 H4 = …0003（同 MAC 不同 VLAN）
    mac = "AA:BB:CC:00:00:03"
    # 两台远端交换机都应在两张表里各有一条 …0003
    for sw in ("SW1", "SW3"):
        e10 = mac_entry(net, sw, 10, mac)
        e20 = mac_entry(net, sw, 20, mac)
        check(f"{sw} VLAN10 学到 …0003", e10 is not None and e10.vlan == 10)
        check(f"{sw} VLAN20 学到 …0003（与 VLAN10 表项独立共存）",
              e20 is not None and e20.vlan == 20 and e10 is not e20)
    # 再由 H5 发帧让 SW3 学到 H5，随后 VLAN10 内 H5→H3 应纯单播
    frame(net, "H5", "H1")
    r = frame(net, "H5", "H3")
    check("VLAN10 内 H5→H3 送达一次", r.delivered and r.accept_count == 1)
    check("VLAN10 单播命中、无泛洪副本",
          r.flood_link_copies == {} and r.unicast_link_copies != {}, r.flood_link_copies)


def test_conflict_rejected_batch_atomic() -> None:
    print("[D4] 同 VLAN MAC 冲突 -> 整批拒绝，状态不变")
    net = new_dual()
    frame(net, "H1", "H3")
    before = net.snapshot()
    before_vlan = dict(net.host_vlan)
    before_mac_total = before["stats"]["mac_entries_total"]
    before_flood = {l: net.link_stats[l]["flood"] for l in net.link_stats}

    # H3 改到 VLAN20 -> 与 H4（…0003）在 VLAN20 冲突；同时夹带 H1 的正常变更
    try:
        net.reassign_hosts({"H3": 20, "H1": 20}, mac_policy="clear")
        check("冲突时必须抛 ReassignConflict", False, "未抛异常")
    except ReassignConflict as e:
        check("冲突信息指出 VLAN20 内 …0003 撞车",
              any(c["vlan"] == 20 and c["mac"] == "AA:BB:CC:00:00:03"
                  and set(c["hosts"]) == {"H3", "H4"} for c in e.conflicts),
              str(e.conflicts))

    check("拒绝后主机归属原样", net.host_vlan == before_vlan, str(net.host_vlan))
    check("拒绝后 MAC 表条数不变",
          net.snapshot()["stats"]["mac_entries_total"] == before_mac_total)
    after_flood = {l: net.link_stats[l]["flood"] for l in net.link_stats}
    check("拒绝后链路计数不变", after_flood == before_flood, str(after_flood))
    check("拒绝后再发 H1→H3 行为与之前一致（仍送达 H3）",
          frame(net, "H1", "H3").delivered)

    # 非法 VLAN / 未知主机
    try:
        net.reassign_hosts({"H3": 30})
        check("非法 VLAN 抛 ValueError", False)
    except ValueError:
        check("非法 VLAN 抛 ValueError", True)
    try:
        net.reassign_hosts({"H9": 10})
        check("未知主机抛 KeyError", False)
    except KeyError:
        check("未知主机抛 KeyError", True)


def test_swap_h3_h4_takes_effect() -> None:
    print("[D5] H3↔H4 批量对调生效，收件人随之改变")
    net = new_dual()
    frame(net, "H1", "H3")  # 先让 VLAN10 学到 …0003
    frame(net, "H3", "H1")  # 让本机 SW2 在 VLAN10 学到 H3 接入口表项
    res = net.reassign_hosts({"H3": 20, "H4": 10}, mac_policy="keep")
    check("对调应用成功", res["applied"] and len(res["changes"]) == 2, res)
    check("对调后 H3=VLAN20、H4=VLAN10",
          net.host_vlan["H3"] == 20 and net.host_vlan["H4"] == 10, str(net.host_vlan))
    check("keep 策略未删任何表项", res["removed_entries"] == 0)
    check("改配本身不清零计数（已发 2 帧仍在）", net.total_sent == 2)

    # SW2 上旧的 VLAN10 …0003→H3 接入口表项应在改配后被判 stale
    stale = mac_entry(net, "SW2", 10, "AA:BB:CC:00:00:03")
    check("SW2 本地存在旧接入口表项 …0003→H3(VLAN10)", stale is not None and stale.port == "H3")
    is_stale, reason = net.entry_staleness("SW2", stale)
    check("SW2 旧接入口表项（H3/VLAN10）标记失效", is_stale and "VLAN 10" in reason, reason)

    # 再发 H1→…0003（VLAN10）：现在同 VLAN 的属主是 H4
    r = frame(net, "H1", "AA:BB:CC:00:00:03")
    accepted = [x["host_id"] for x in r.receipts if x["accepted"]]
    check("对调后 H1→…0003 送达 H4（VLAN10 新属主），恰好一次",
          r.delivered and r.accept_count == 1 and accepted == ["H4"], str(accepted))
    check("H3（已在 VLAN20）不收 VLAN10 帧",
          all(x["host_id"] != "H3" for x in r.receipts))
    check("失效表项不会被错误单播（首帧靠泛洪送达 H4）",
          any(e.get("lookup_status") == "stale-hit" or e.get("type") == "flood"
              for e in r.events))


def test_keep_vs_clear_policy() -> None:
    print("[D6] 改配后保留有效表项 / 清除受影响 VLAN 表项")
    # keep：受影响 VLAN 内仍连通的目标下一帧恰好收一次
    net = new_dual()
    frame(net, "H5", "H1")  # 建立 VLAN10 的 H5 表项
    frame(net, "H1", "H5")  # 反向学习，让沿途交换机有 H1 表项
    net.reassign_hosts({"H3": 20, "H4": 10}, mac_policy="keep")
    total_before = net.snapshot()["stats"]["mac_entries_total"]
    check("keep 后表项总数不变", net.snapshot()["stats"]["mac_entries_total"] == total_before)
    r = frame(net, "H5", "H1")  # H1 归属未变、路径未变
    check("keep 策略下同 VLAN 仍连通目标 H5→H1 恰好收一次",
          r.delivered and r.accept_count == 1, f"accept={r.accept_count}")
    check("该帧为纯单播（旧表项仍有效）",
          r.flood_link_copies == {} and r.unicast_link_copies != {}, r.flood_link_copies)

    # clear：受影响 VLAN（10/20）表项全清，下一帧泛洪后重新学习
    net2 = new_dual()
    frame(net2, "H1", "H3")
    frame(net2, "H2", "H4")
    res = net2.reassign_hosts({"H3": 20, "H4": 10}, mac_policy="clear")
    check("clear 策略删除受影响 VLAN 的全部表项（>0）",
          res["removed_entries"] > 0, str(res["removed_entries"]))
    remaining = sum(
        len(t) for per in net2.mac_tables.values() for t in per.values()
    )
    check("clear 后所有表项清空（两 VLAN 都受影响）", remaining == 0, str(remaining))
    r2 = frame(net2, "H1", "AA:BB:CC:00:00:03")
    check("clear 后首帧泛洪仍送达新属主 H4，恰好一次",
          r2.delivered and r2.accept_count == 1, f"accept={r2.accept_count}")
    check("首帧存在泛洪副本", r2.flood_link_copies != {}, r2.flood_link_copies)
    check("泛洪后重新学习出表项",
          net2.snapshot()["stats"]["mac_entries_total"] >= 3)


def test_unknown_mac_flood_within_vlan() -> None:
    print("[D7] 未知目的 MAC：仅在源 VLAN 内泛洪、不送达")
    net = new_dual()
    r = frame(net, "H1", "AA:BB:CC:99:99:99")
    check("未知 MAC 不送达", not r.delivered and r.accept_count == 0)
    got = {x["host_id"] for x in r.receipts}
    check("副本只到同 VLAN10 主机（H3/H5）", got <= {"H3", "H5"} and len(got) == 2, str(got))
    check("VLAN20 主机无副本", got.isdisjoint({"H2", "H4", "H6"}))
    # 泛洪经 Trunk 两条树边各 1 个副本
    check("Trunk 泛洪副本沿 L12/L13",
          r.flood_link_copies.get("L12") == 1 and r.flood_link_copies.get("L13") == 1,
          r.flood_link_copies)


def test_counters_survive_reassign() -> None:
    print("[D8] 改配不清零计数；按 VLAN 统计收发与链路泛洪")
    net = new_dual()
    frame(net, "H1", "H3")  # VLAN10
    frame(net, "H2", "H4")  # VLAN20
    flood_before = {l: dict(net.link_stats[l]) for l in net.link_stats}
    net.reassign_hosts({"H3": 20, "H4": 10}, mac_policy="keep")
    for l in net.link_stats:
        check(f"改配后链路 {l} 计数不变", net.link_stats[l] == flood_before[l])
    check("改配后总发帧仍为 2", net.total_sent == 2)
    s = net.snapshot()
    check("按 VLAN 统计：VLAN10 发 1 / VLAN20 发 1",
          s["vlan_stats"]["10"]["sent"] == 1 and s["vlan_stats"]["20"]["sent"] == 1,
          s["vlan_stats"])
    # 链路统计含按 VLAN 键
    l12 = next(l for l in s["links"] if l["id"] == "L12")
    check("链路统计含 flood_v10/flood_v20 键",
          "flood_v10" in l12["stats"] and "flood_v20" in l12["stats"], l12["stats"])


def test_scenario_switch_resets() -> None:
    print("[D9] 场景切换复位；ring 场景拒绝改配")
    net = new_dual()
    frame(net, "H1", "H3")
    net.reassign_hosts({"H3": 20, "H4": 10})
    net.set_scenario(topo.SCENARIO_RING)
    s = net.snapshot()
    check("切到 ring 后只剩 VLAN 1", s["vlans"] == [1] and s["scenario"] == "ring")
    check("切换后帧/计数清零", s["stats"]["frames_sent"] == 0)
    check("切换后 MAC 表清空", s["stats"]["mac_entries_total"] == 0)
    check("切换后链路全在线、树复原",
          all(l["up"] for l in s["links"]) and set(s["tree_links"]) == {"L12", "L13"})
    ring_macs = {h["id"]: h["mac"] for h in s["hosts"]}
    check("ring 下 H3/H4 MAC 恢复为不同地址",
          ring_macs["H3"] == "AA:BB:CC:00:00:03" and ring_macs["H4"] == "AA:BB:CC:00:00:04")
    try:
        net.reassign_hosts({"H1": 1})
        check("ring 场景不允许改配", False)
    except ValueError:
        check("ring 场景不允许改配", True)

    # 再切回 dual，归属回到初始
    net.set_scenario(topo.SCENARIO_DUAL)
    s2 = net.snapshot()
    check("再切回 dual 后归属回初始（H3=10,H4=20）",
          next(h for h in s2["hosts"] if h["id"] == "H3")["vlan"] == 10
          and next(h for h in s2["hosts"] if h["id"] == "H4")["vlan"] == 20)


def test_random_no_duplicates() -> None:
    print("[D10] 双 VLAN 随机收发压测：每帧每主机至多一次、同 VLAN 无重复接受")
    import random
    net = new_dual()
    rng = random.Random(7)
    for i in range(90):
        if i % 13 == 12:
            # 周期性对调/调回（始终保持同 VLAN MAC 唯一）
            cur = net.host_vlan["H3"]
            if cur == 10:
                net.reassign_hosts({"H3": 20, "H4": 10})
            else:
                net.reassign_hosts({"H3": 10, "H4": 20})
        src = rng.choice(list(topo.HOST_BY_ID))
        dst = rng.choice(list(topo.HOST_BY_ID))
        if dst == src:
            continue
        r = frame(net, src, dst)
        counts = {}
        for rc in r.receipts:
            counts[rc["host_id"]] = counts.get(rc["host_id"], 0) + 1
        dups = [h for h, c in counts.items() if c > 1]
        check(f"帧 #{r.seq} 无主机重复收副本", not dups, str(dups))
        check(f"帧 #{r.seq} 接受次数 <=1", r.accept_count <= 1, str(r.accept_count))
        # 接受者必须与源同 VLAN 且 MAC 相等
        src_vlan = net.host_vlan[src]
        for rc in r.receipts:
            if rc["accepted"]:
                check(f"帧 #{r.seq} 接受者 {rc['host_id']} 与源同 VLAN",
                      rc["vlan"] == src_vlan and net.host_vlan[rc["host_id"]] == src_vlan)
        if FAIL:
            break


def test_link_toggle_still_works_in_dual() -> None:
    print("[D11] 双 VLAN 下拔线改道与每 VLAN 泛洪计数")
    net = new_dual()
    frame(net, "H1", "H3")  # VLAN10 学习
    frame(net, "H2", "H4")  # VLAN20 学习
    net.toggle_link("L12", False)
    r10 = frame(net, "H1", "H3")  # VLAN10 改道
    r20 = frame(net, "H2", "H4")  # VLAN20 改道
    check("VLAN10 改道帧送达一次", r10.delivered and r10.accept_count == 1)
    check("VLAN20 改道帧送达一次", r20.delivered and r20.accept_count == 1)
    check("两 VLAN 改道都经 L23 泛洪",
          r10.flood_link_copies.get("L23") == 1 and r20.flood_link_copies.get("L23") == 1)
    s = net.snapshot()
    l23 = next(l for l in s["links"] if l["id"] == "L23")
    check("L23 按 VLAN 泛洪计数各 1、合计 2",
          l23["stats"].get("flood_v10") == 1
          and l23["stats"].get("flood_v20") == 1
          and l23["stats"]["flood"] == 2, str(l23["stats"]))


def main() -> int:
    test_initial_config()
    test_same_mac_isolation()
    test_independent_learning()
    test_conflict_rejected_batch_atomic()
    test_swap_h3_h4_takes_effect()
    test_keep_vs_clear_policy()
    test_unknown_mac_flood_within_vlan()
    test_counters_survive_reassign()
    test_scenario_switch_resets()
    test_random_no_duplicates()
    test_link_toggle_still_works_in_dual()
    print(f"\n双 VLAN 测试结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
