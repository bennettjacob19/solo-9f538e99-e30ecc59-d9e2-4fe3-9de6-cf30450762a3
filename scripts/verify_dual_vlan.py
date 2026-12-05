#!/usr/bin/env python3
"""双 VLAN 接入口改配场景的端到端核对脚本：通过 HTTP 驱动演练台。

核对顺序（与任务要求一一对应）：
  0. 切到 dual 并核对初始配置（VLAN 10/20、H3/H4 同 MAC、Trunk）
  1. 同地址收发：H1→…0003 只送达 H3；H2→…0003 只送达 H4（按源 VLAN 判定）
  2. 各 VLAN 独立学址：两张 MAC 表共存、互不覆盖
  3. 冲突拒绝：把 H3 改到 VLAN20 触发同 MAC 冲突，整批拒绝且状态不变
  4. 批量对调：H3↔H4 对调生效，改配后 H1→…0003 收件人变为 H4、恰好一次
  5. 表项策略：keep 保留有效表项（仍连通目标纯单播）/ clear 清受影响 VLAN
  6. 按 VLAN 核对 MAC 表、实际收帧与链路泛洪数；改配不清零计数
  7. 切回 ring 场景确认复位；证据落盘 verification/dual_*

仅用标准库：python3 -I scripts/verify_dual_vlan.py
默认 http://127.0.0.1:8000，可用 --base 或 DRILL_BASE_URL 覆盖。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "verification"

DUP_MAC = "AA:BB:CC:00:00:03"
UNKNOWN_MAC = "AA:BB:CC:99:99:99"


class Client:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def call(self, method: str, path: str, body: Optional[Dict[str, Any]] = None) -> Any:
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")
            try:
                parsed = json.loads(detail)
            except json.JSONDecodeError:
                parsed = {"raw": detail}
            parsed["_status"] = e.code
            return parsed
        except urllib.error.URLError as e:
            raise RuntimeError(
                f"无法连接 {self.base}：{e.reason}。请先启动服务（python3 server.py 或 docker compose up）。"
            ) from None

    def state(self) -> Dict[str, Any]:
        return self.call("GET", "/api/state")

    def scenario(self, sid: str) -> Dict[str, Any]:
        return self.call("POST", "/api/scenario", {"scenario": sid})

    def send(self, src: str, dst: str) -> Dict[str, Any]:
        return self.call("POST", "/api/frames", {"src": src, "dst": dst})["frame"]

    def reassign(self, assignments: Dict[str, int], policy: str = "keep") -> Dict[str, Any]:
        return self.call("POST", "/api/vlan/reassign",
                         {"assignments": assignments, "mac_policy": policy})

    def clear(self, body: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        return self.call("POST", "/api/mac/clear", body or {})


class Recorder:
    def __init__(self) -> None:
        self.checks: List[Dict[str, Any]] = []
        self.frames_log: List[Dict[str, Any]] = []
        self.current_phase = ""

    def phase(self, name: str) -> None:
        self.current_phase = name
        print(f"\n===== {name} =====")

    def check(self, name: str, cond: bool, detail: str = "") -> bool:
        rec = {"phase": self.current_phase, "name": name, "ok": bool(cond), "detail": detail}
        self.checks.append(rec)
        mark = "PASS" if cond else "FAIL"
        print(f"  [{mark}] {name}" + (f" — {detail}" if detail and not cond else ""))
        return bool(cond)

    def log_frame(self, tag: str, f: Dict[str, Any]) -> None:
        accepted = [r["host_id"] for r in f.get("receipts", []) if r.get("accepted")]
        entry = {
            "tag": tag, "seq": f["seq"], "vlan": f["vlan"],
            "src": f["src_host"], "dst_mac": f["dst_mac"],
            "delivered": f["delivered"], "accept_count": f["accept_count"],
            "accepted_by": accepted,
            "flood": f["flood_link_copies"], "unicast": f["unicast_link_copies"],
        }
        self.frames_log.append(entry)
        print(f"  帧#{f['seq']} VLAN{f['vlan']} {f['src_host']}→{f['dst_mac']} "
              f"送达={f['delivered']} 收件={accepted} 泛洪={f['flood_link_copies']} 单播={f['unicast_link_copies']}")


def host_map(state: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    return {h["id"]: h for h in state["hosts"]}


def mac_entries(state: Dict[str, Any], sw: str, vlan: int) -> List[Dict[str, Any]]:
    panel = next(x for x in state["switches"] if x["id"] == sw)
    return [e for e in panel["mac_entries"] if e["vlan"] == vlan]


def link_stat(state: Dict[str, Any], lid: str, key: str) -> int:
    return next(l for l in state["links"] if l["id"] == lid)["stats"].get(key, 0)


def run(base: str) -> int:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    c = Client(base)
    r = Recorder()

    # 0. 初始 ---------------------------------------------------------------
    r.phase("阶段 0：切换 dual 场景并核对初始配置")
    health = c.call("GET", "/healthz")
    r.check("/healthz 正常", health.get("ok") is True, str(health))
    d = c.scenario("dual")
    r.check("切换 dual 成功", d.get("ok") is True and d["state"]["scenario"] == "dual", str(d)[:200])
    s0 = c.state()
    r.check("VLAN 集合为 [10,20]", s0["vlans"] == [10, 20], str(s0["vlans"]))
    hm = host_map(s0)
    for hid, v in (("H1", 10), ("H3", 10), ("H5", 10), ("H2", 20), ("H4", 20), ("H6", 20)):
        r.check(f"{hid} 初始属 VLAN {v}", hm[hid]["vlan"] == v, str(hm[hid]))
    r.check("H3 与 H4 MAC 相同（…0003）",
            hm["H3"]["mac"] == hm["H4"]["mac"] == DUP_MAC, (hm["H3"]["mac"], hm["H4"]["mac"]))
    r.check("互联线为 Trunk 承载 VLAN10/20",
            all(set(l["trunk_vlans"]) == {10, 20} for l in s0["links"]))
    r.check("初始转发树 L12+L13", set(s0["tree_links"]) == {"L12", "L13"})
    r.check("初始计数全 0", s0["stats"]["frames_sent"] == 0 and s0["stats"]["link_flood_total"] == 0)

    # 1. 同地址收发 ----------------------------------------------------------
    r.phase("阶段 1：同 MAC 跨 VLAN，实际收件人按源 VLAN 判定")
    f1 = c.send("H1", DUP_MAC)
    r.log_frame("same-mac-v10", f1)
    r.check("H1→…0003 送达且目标仅收 1 次",
            f1["delivered"] and f1["accept_count"] == 1, str(f1.get("error")))
    acc1 = [x["host_id"] for x in f1["receipts"] if x["accepted"]]
    r.check("VLAN10 帧只由 H3 接受", acc1 == ["H3"], str(acc1))
    r.check("H4 收不到任何副本（接入口 VLAN 过滤）",
            all(x["host_id"] != "H4" for x in f1["receipts"]))
    r.check("收据只含 VLAN10 主机", all(x["vlan"] == 10 for x in f1["receipts"]))

    f2 = c.send("H2", DUP_MAC)
    r.log_frame("same-mac-v20", f2)
    acc2 = [x["host_id"] for x in f2["receipts"] if x["accepted"]]
    r.check("H2→…0003（VLAN20）只由 H4 接受、仅 1 次",
            f2["delivered"] and f2["accept_count"] == 1 and acc2 == ["H4"], str(acc2))
    r.check("H3 不收 VLAN20 帧", all(x["host_id"] != "H3" for x in f2["receipts"]))

    f_unknown = c.send("H1", UNKNOWN_MAC)
    r.log_frame("unknown-mac", f_unknown)
    r.check("未知 MAC 泛洪但不送达", not f_unknown["delivered"] and f_unknown["accept_count"] == 0)
    got = {x["host_id"] for x in f_unknown["receipts"]}
    r.check("未知 MAC 副本仅限同 VLAN10（H3/H5）", got == {"H3", "H5"}, str(got))

    # 2. 独立学址 ------------------------------------------------------------
    r.phase("阶段 2：各 VLAN 独立学址")
    c.send("H3", "H1")  # VLAN10 源 …0003，经 SW2→SW1
    c.send("H4", "H2")  # VLAN20 源 …0003，经 SW2→SW1
    c.send("H3", "H5")  # VLAN10：经 SW2→SW1→SW3，让 SW3 学到 H3
    c.send("H4", "H6")  # VLAN20：让 SW3 在 VLAN20 学到 H4（同 MAC …0003）
    s_learn = c.state()
    for sw in ("SW1", "SW3"):
        e10 = next((e for e in mac_entries(s_learn, sw, 10) if e["mac"] == DUP_MAC), None)
        e20 = next((e for e in mac_entries(s_learn, sw, 20) if e["mac"] == DUP_MAC), None)
        r.check(f"{sw} 的 VLAN10 表含 …0003", e10 is not None and e10["status"] == "fresh")
        r.check(f"{sw} 的 VLAN20 表含 …0003（独立共存）", e20 is not None and e20["status"] == "fresh")
    # 双向学习后，VLAN10 内 H5→H3 应命中纯单播
    c.send("H5", "H3")  # 沿途学习 H5（SW1/SW2 获得 H5 表项）
    f_uni = c.send("H5", "H3")
    r.log_frame("v10-unicast", f_uni)
    r.check("VLAN10 H5→H3 纯单播送达（无泛洪副本、有单播副本）",
            f_uni["delivered"] and f_uni["accept_count"] == 1
            and f_uni["flood_link_copies"] == {} and f_uni["unicast_link_copies"] != {},
            str(f_uni["flood_link_copies"]))

    # 3. 冲突拒绝 ------------------------------------------------------------
    r.phase("阶段 3：同 VLAN MAC 冲突整批拒绝")
    sent_before = c.state()["stats"]["frames_sent"]
    mac_before = c.state()["stats"]["mac_entries_total"]
    flood_before = {l["id"]: l["stats"]["flood"] for l in c.state()["links"]}
    rej = c.reassign({"H3": 20, "H1": 20}, "clear")
    r.check("冲突返回 HTTP 409", rej.get("_status") == 409, str(rej.get("_status")))
    r.check("冲突明细定位 VLAN20/…0003/H3+H4",
            any(x["vlan"] == 20 and x["mac"] == DUP_MAC and set(x["hosts"]) == {"H3", "H4"}
                for x in rej.get("conflicts", [])), str(rej.get("conflicts")))
    s_rej = c.state()
    r.check("拒绝后 H3/H1 归属不变",
            host_map(s_rej)["H3"]["vlan"] == 10 and host_map(s_rej)["H1"]["vlan"] == 10)
    r.check("拒绝后 MAC 表条数不变", s_rej["stats"]["mac_entries_total"] == mac_before)
    r.check("拒绝后帧计数不变", s_rej["stats"]["frames_sent"] == sent_before)
    flood_after = {l["id"]: l["stats"]["flood"] for l in s_rej["links"]}
    r.check("拒绝后链路泛洪计数不变", flood_after == flood_before, str(flood_after))

    # 4. 批量对调 ------------------------------------------------------------
    r.phase("阶段 4：H3↔H4 批量对调生效（keep 策略）")
    swap = c.reassign({"H3": 20, "H4": 10}, "keep")
    r.check("对调应用成功 applied=True",
            swap.get("ok") and swap["action"]["applied"] is True, str(swap)[:200])
    r.check("受影响 VLAN = [10,20]，keep 不删表项",
            swap["action"]["affected_vlans"] == [10, 20]
            and swap["action"]["removed_entries"] == 0)
    s_swap = swap["state"]
    r.check("快照 H3=VLAN20、H4=VLAN10",
            host_map(s_swap)["H3"]["vlan"] == 20 and host_map(s_swap)["H4"]["vlan"] == 10)
    r.check("改配不清零计数（历史帧仍在）", s_swap["stats"]["frames_sent"] == sent_before)
    stale_local = next((e for e in mac_entries(s_swap, "SW2", 10)
                        if e["mac"] == DUP_MAC and e["port"] == "H3"), None)
    r.check("SW2 旧接入口表项 H3/VLAN10 标记失效",
            stale_local is not None and stale_local["status"] == "stale"
            and "VLAN 10" in (stale_local.get("stale_reason") or ""), str(stale_local))

    f3 = c.send("H1", DUP_MAC)
    r.log_frame("after-swap", f3)
    acc3 = [x["host_id"] for x in f3["receipts"] if x["accepted"]]
    r.check("对调后 H1→…0003 收件人变为 H4、恰好一次",
            f3["delivered"] and f3["accept_count"] == 1 and acc3 == ["H4"], str(acc3))
    r.check("H3 已在 VLAN20，不收该 VLAN10 帧",
            all(x["host_id"] != "H3" for x in f3["receipts"]))

    # 5. 表项策略 ------------------------------------------------------------
    r.phase("阶段 5：keep 保留有效表项 / clear 清受影响 VLAN")
    # 当前 keep：H1/H5 等未迁移主机的表项仍有效，H5→H1 应纯单播
    f_keep = c.send("H5", "H1")
    r.log_frame("keep-unicast", f_keep)
    r.check("keep 下同 VLAN 仍连通目标 H5→H1 恰好收一次且纯单播",
            f_keep["delivered"] and f_keep["accept_count"] == 1
            and f_keep["flood_link_copies"] == {}, str(f_keep["flood_link_copies"]))

    clear_res = c.reassign({"H3": 10, "H4": 20}, "clear")  # 调回初始并清表
    r.check("clear 对调 applied 且删除表项 >0",
            clear_res.get("ok") and clear_res["action"]["removed_entries"] > 0,
            str(clear_res)[:200])
    s_clear = c.state()
    r.check("clear 后 MAC 表为空（VLAN10/20 都受影响）",
            s_clear["stats"]["mac_entries_total"] == 0, str(s_clear["stats"]["mac_entries_total"]))
    f_clear = c.send("H1", DUP_MAC)
    r.log_frame("after-clear", f_clear)
    r.check("清表后首帧泛洪送达 H3（归属已调回）、恰好一次",
            f_clear["delivered"] and f_clear["accept_count"] == 1
            and [x["host_id"] for x in f_clear["receipts"] if x["accepted"]] == ["H3"])
    r.check("清表后首帧确有泛洪副本", f_clear["flood_link_copies"] != {})

    # 6. 按 VLAN 核对 --------------------------------------------------------
    r.phase("阶段 6：按 VLAN 的 MAC 表 / 收帧 / 链路泛洪计数")
    s6 = c.state()
    r.check("vlan_stats 分别统计 VLAN10/20 发帧",
            set(s6["vlan_stats"].keys()) == {"10", "20"}, str(s6["vlan_stats"]))
    l12 = next(l for l in s6["links"] if l["id"] == "L12")
    r.check("链路统计含按 VLAN 键 flood_v10/flood_v20",
            "flood_v10" in l12["stats"] and "flood_v20" in l12["stats"], str(l12["stats"]))
    r.check("按 VLAN 计数之和等于总量",
            all(l["stats"].get("flood_v10", 0) + l["stats"].get("flood_v20", 0)
                == l["stats"]["flood"]
                and l["stats"].get("unicast_v10", 0) + l["stats"].get("unicast_v20", 0)
                == l["stats"]["unicast"]
                for l in s6["links"]))
    v10_frames = [f for f in s6["frames"] if f["vlan"] == 10]
    v20_frames = [f for f in s6["frames"] if f["vlan"] == 20]
    r.check("帧记录可按 VLAN 过滤（两类都存在）", v10_frames and v20_frames)
    r.check("所有 VLAN20 帧的收据不含 VLAN10 主机",
            all(all(x["vlan"] == 20 for x in f["receipts"]) for f in v20_frames))

    # 7. 场景复位 ------------------------------------------------------------
    r.phase("阶段 7：切回 ring 场景确认复位")
    back = c.scenario("ring")
    s_ring = back["state"]
    r.check("切回 ring 后 vlans=[1]", s_ring["vlans"] == [1])
    r.check("切换即复位：帧计数归零、MAC 表清空",
            s_ring["stats"]["frames_sent"] == 0 and s_ring["stats"]["mac_entries_total"] == 0)
    r.check("链路全在线、树复原 L12+L13",
            all(l["up"] for l in s_ring["links"]) and set(s_ring["tree_links"]) == {"L12", "L13"})
    r.check("ring 下 H4 MAC 恢复为 …0004", host_map(s_ring)["H4"]["mac"] == "AA:BB:CC:00:00:04")
    rej_ring = c.reassign({"H1": 1})
    r.check("ring 场景拒绝改配（400）", rej_ring.get("_status") == 400, str(rej_ring.get("_status")))

    # 证据落盘 ---------------------------------------------------------------
    total_pass = sum(1 for x in r.checks if x["ok"])
    total_fail = len(r.checks) - total_pass
    result = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "base_url": base,
        "scenario": "dual",
        "summary": {"checks_total": len(r.checks), "passed": total_pass, "failed": total_fail},
        "checks": r.checks,
        "frames": r.frames_log,
        "final_stats": c.state()["stats"],
    }
    (OUT_DIR / "dual_drill_result.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    (OUT_DIR / "dual_drill_transcript.md").write_text(render_markdown(result), encoding="utf-8")
    print(f"\n核对完成：{total_pass} 通过 / {total_fail} 失败")
    print(f"证据已写入: {OUT_DIR / 'dual_drill_result.json'}")
    print(f"           {OUT_DIR / 'dual_drill_transcript.md'}")
    return 1 if total_fail else 0


def render_markdown(result: Dict[str, Any]) -> str:
    lines: List[str] = ["# 双 VLAN 接入口改配 · 端到端核对实测记录\n"]
    lines.append(f"- 生成时间：{result['generated_at']}")
    lines.append(f"- 服务地址：`{result['base_url']}`")
    lines.append(f"- 结果：**{result['summary']['passed']} 通过 / {result['summary']['failed']} 失败**\n")
    cur = ""
    for chk in result["checks"]:
        if chk["phase"] != cur:
            cur = chk["phase"]
            lines.append(f"\n## {cur}\n")
        mark = "✅" if chk["ok"] else "❌"
        lines.append(f"- {mark} {chk['name']}" + (f"（{chk['detail']}）" if (not chk["ok"] and chk["detail"]) else ""))
    lines.append("\n## 帧记录摘要\n")
    lines.append("| # | VLAN | 方向 | 送达 | 收件主机 | 泛洪副本 | 单播副本 |")
    lines.append("|---|---:|---|---|---|---|---|")
    for fr in result["frames"]:
        lines.append(
            f"| {fr['seq']} | {fr['vlan']} | {fr['src']}→{fr['dst_mac']} | "
            f"{'是' if fr['delivered'] else '否'} | {','.join(fr['accepted_by']) or '—'} | "
            f"{json.dumps(fr['flood'], ensure_ascii=False)} | {json.dumps(fr['unicast'], ensure_ascii=False)} |"
        )
    lines.append(f"\n最终概览：`{json.dumps(result['final_stats'], ensure_ascii=False)}`\n")
    return "\n".join(lines)


def main() -> int:
    ap = argparse.ArgumentParser(description="双 VLAN 接入口改配端到端核对")
    ap.add_argument("--base", default=os.environ.get("DRILL_BASE_URL", "http://127.0.0.1:8000"))
    args = ap.parse_args()
    try:
        return run(args.base)
    except RuntimeError as e:
        print(f"\n[ERROR] {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
