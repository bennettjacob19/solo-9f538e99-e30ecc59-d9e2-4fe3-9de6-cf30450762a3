"""演练内核：学习型交换机 + 转发树泛洪/单播，支持单/双 VLAN 两个场景。

转发规则（严格按演练约定）：
* 帧从某端口进入交换机 -> 按入端口在【帧所属 VLAN 的 MAC 表】里学习
  “源 MAC -> 端口”（各 VLAN 独立学址，同 MAC 可在不同 VLAN 各有表项）；
* 目的 MAC 在该 VLAN 表中且表项对【当前转发树】仍有效 -> 仅从该端口单播；
* 未命中，或命中但表项已过期（端口断开/被阻塞、不在当前树上、该端口不再
  是当前树通往目的的首跳，或接入口主机已改配到别的 VLAN）-> 沿当前转发树
  泛洪：互联 Trunk 口承载全部 VLAN，接入端口只向【与帧同 VLAN】的主机口
  发副本；
* 转发树无环，且每个主机对同一帧最多收一次（代码另有 receipts 去重守卫）。

双 VLAN 场景（dual）额外约定：
* H1/H3/H5 初始 VLAN 10、H2/H4/H6 初始 VLAN 20，H3 与 H4 MAC 相同
  （分属不同 VLAN，合法）；
* 接入口改配以“整份候选配置”做同 VLAN MAC 唯一性校验，有冲突整批拒绝，
  原归属、MAC 表、计数一律不变；
* 改配成功后可选择清除受影响 VLAN 的全部表项，或保留有效表项（失效表项
  仍按 stale 展示，不会被错误单播）；改配本身不清零任何计数。
"""

from __future__ import annotations

import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Set, Tuple

from . import topology as topo
from .tree import TreePlan, compute_tree, ROLE_BLOCKING

MAC_RE = re.compile(r"^[0-9A-F]{2}(:[0-9A-F]{2}){5}$")


class ReassignConflict(Exception):
    """批量改配未通过同 VLAN MAC 唯一性校验（整批拒绝）。"""

    def __init__(self, conflicts: List[Dict[str, Any]], candidate: Dict[str, int]):
        self.conflicts = conflicts
        self.candidate = candidate
        super().__init__(f"同 VLAN 内 MAC 冲突 {len(conflicts)} 处，整批拒绝")


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class MacEntry:
    mac: str
    vlan: int                # 该表项所属 VLAN（各 VLAN 独立学址）
    port: str                # 交换机内端口 id（主机 id 或链路 id）
    learned_frame: int       # 首次学习时的帧序号
    last_frame: int          # 最近一次刷新的帧序号
    hits: int = 0            # 该表项被用于单播命中的次数
    learn_count: int = 1     # 因该源 MAC 入帧而刷新的次数

    def to_dict(self, sw_id: str, stale: bool, stale_reason: Optional[str]) -> Dict[str, Any]:
        if self.port in topo.HOST_BY_ID:
            kind = "access"
            host = topo.HOST_BY_ID[self.port]
            port_label = f"{host.name} 接入端口（VLAN {self.vlan}）"
            target_switch = host.switch_id
        else:
            link = topo.LINK_BY_ID[self.port]
            kind = "uplink"
            port_label = f"{link.id}（{link.name}，Trunk）"
            target_switch = topo.other_end(link, sw_id)
        return {
            "mac": self.mac,
            "vlan": self.vlan,
            "port": self.port,
            "port_label": port_label,
            "port_kind": kind,
            "target_switch": target_switch,
            "status": "stale" if stale else "fresh",
            "stale_reason": stale_reason,
            "learned_frame": self.learned_frame,
            "last_frame": self.last_frame,
            "hits": self.hits,
            "learn_count": self.learn_count,
        }


@dataclass
class FrameRecord:
    seq: int
    id: str
    src_host: str
    src_mac: str
    dst_mac: str
    vlan: int
    started_at: float
    dst_host: Optional[str] = None     # 目的以主机 id 指定时给出；裸 MAC 发帧为 None
    events: List[Dict[str, Any]] = field(default_factory=list)
    receipts: List[Dict[str, Any]] = field(default_factory=list)
    traversed_links: List[Dict[str, Any]] = field(default_factory=list)
    routes: List[Dict[str, Any]] = field(default_factory=list)
    delivered: bool = False
    accept_count: int = 0
    flood_link_copies: Dict[str, int] = field(default_factory=dict)
    unicast_link_copies: Dict[str, int] = field(default_factory=dict)
    tree_links_at_send: List[str] = field(default_factory=list)
    error: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        dst_host_name: Optional[str]
        if self.dst_host is not None:
            dst_host_name = topo.HOST_BY_ID[self.dst_host].name
        else:
            dst_host_name = f"MAC {self.dst_mac}"
        return {
            "seq": self.seq,
            "id": self.id,
            "src_host": self.src_host,
            "dst_host": self.dst_host,
            "vlan": self.vlan,
            "src_host_name": topo.HOST_BY_ID[self.src_host].name,
            "dst_host_name": dst_host_name,
            "src_mac": self.src_mac,
            "dst_mac": self.dst_mac,
            "started_at": self.started_at,
            "events": self.events,
            "receipts": self.receipts,
            "traversed_links": self.traversed_links,
            "routes": self.routes,
            "delivered": self.delivered,
            "accept_count": self.accept_count,
            "flood_link_copies": self.flood_link_copies,
            "unicast_link_copies": self.unicast_link_copies,
            "tree_links_at_send": self.tree_links_at_send,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# 网络状态
# ---------------------------------------------------------------------------


class Network:
    def __init__(self, scenario_id: str = topo.SCENARIO_RING) -> None:
        self._lock = threading.RLock()
        self.scenario_id = scenario_id
        self.reset()

    # ----- 生命周期 --------------------------------------------------------

    def reset(self) -> None:
        with self._lock:
            spec = topo.SCENARIOS[self.scenario_id]
            self.spec = spec
            self.link_up: Dict[str, bool] = {l.id: True for l in topo.LINKS}
            # mac_tables[switch][vlan][mac_upper] = MacEntry
            self.mac_tables: Dict[str, Dict[int, Dict[str, MacEntry]]] = {
                s.id: {v: {} for v in spec.vlans} for s in topo.SWITCHES
            }
            self.link_stats: Dict[str, Dict[str, int]] = {
                l.id: {"flood": 0, "unicast": 0, "total": 0} for l in topo.LINKS
            }
            self.frames: Deque[FrameRecord] = deque(maxlen=200)
            self.frame_seq = 0
            self.tree: TreePlan = compute_tree(self.link_up)
            self.total_sent = 0
            self.total_delivered = 0
            # 场景可变状态：主机当前 VLAN 归属与 MAC（MAC 在本演练中不可改）
            self.host_vlan: Dict[str, int] = dict(spec.initial_vlans)
            self.host_macs: Dict[str, str] = dict(spec.host_macs)
            # 按 VLAN 的发帧/送达计数
            self.vlan_stats: Dict[int, Dict[str, int]] = {
                v: {"sent": 0, "delivered": 0} for v in spec.vlans
            }
            if self.scenario_id == topo.SCENARIO_DUAL:
                self.last_event = (
                    "双 VLAN 场景已加载：H1/H3/H5 属 VLAN 10，H2/H4/H6 属 VLAN 20；"
                    "H3 与 H4 MAC 相同（AA:BB:CC:00:00:03），互联线为 Trunk"
                )
            else:
                self.last_event = "初始拓扑已加载：三台交换机成环，根桥 SW1"

    def set_scenario(self, scenario_id: str) -> Dict[str, Any]:
        """切换演练场景并复位全部运行时状态（计数/表/帧记录/链路/归属）。"""
        with self._lock:
            if scenario_id not in topo.SCENARIOS:
                raise KeyError(scenario_id)
            self.scenario_id = scenario_id
            self.reset()
            return {
                "scenario": scenario_id,
                "scenario_name": self.spec.name,
                "event": self.last_event,
            }

    # ----- 场景辅助 --------------------------------------------------------

    def _vlan_of(self, host_id: str) -> int:
        return self.host_vlan[host_id]

    def _mac_of(self, host_id: str) -> str:
        return self.host_macs[host_id].upper()

    def _hosts_with_mac_in_vlan(self, mac: str, vlan: int) -> List[str]:
        mac = mac.upper()
        return [
            hid for hid in topo.HOST_BY_ID
            if self.host_vlan[hid] == vlan and self.host_macs[hid].upper() == mac
        ]

    def _table(self, sw_id: str, vlan: int) -> Dict[str, MacEntry]:
        return self.mac_tables[sw_id][vlan]

    # ----- 树 / 表项有效性 -------------------------------------------------

    def recompute_tree(self) -> TreePlan:
        self.tree = compute_tree(self.link_up)
        return self.tree

    def entry_staleness(
        self, sw_id: str, entry: MacEntry
    ) -> Tuple[bool, Optional[str]]:
        """判断某 VLAN 的 MAC 表项在当前转发树/接入口配置下是否仍可单播。

        返回 (is_stale, reason)。判定只依赖当前拓扑/树、VLAN 归属与表项端口，
        目的主机真实挂载位置是内置拓扑的已知事实（模拟内核视角）。
        """
        port = entry.port
        tree = self.tree
        vlan = entry.vlan

        # 主机接入端口表项
        if port in topo.HOST_BY_ID:
            h = topo.HOST_BY_ID[port]
            if h.switch_id != sw_id:
                return True, f"接入端口 {port} 不属于交换机 {sw_id}"
            if self.host_vlan[port] != vlan:
                return (
                    True,
                    f"主机 {port} 已从 VLAN {vlan} 改配到 VLAN {self.host_vlan[port]}，"
                    f"该接入端口不再收 VLAN {vlan} 的帧",
                )
            if self.host_macs[port].upper() != entry.mac.upper():
                return True, f"接入端口 {port} 上当前主机 MAC 与表项 {entry.mac} 不符"
            return False, None

        # 互联端口
        if port not in topo.LINK_BY_ID:
            return True, f"未知端口 {port}"
        link = topo.LINK_BY_ID[port]
        if not self.link_up.get(port, False):
            return True, f"互联线 {port} 已拔线（端口 down）"
        role = tree.role_of(sw_id, port)
        if role == ROLE_BLOCKING:
            return True, f"端口 {port} 在当前树中为阻塞端口（BLOCKING）"
        if port not in tree.tree_links:
            return True, f"端口 {port} 不在当前转发树上"

        # 端口虽在树上，还要看它是否仍是“到目的主机所在交换机”的首跳
        owners = self._hosts_with_mac_in_vlan(entry.mac, vlan)
        if owners:
            dst_host = topo.HOST_BY_ID[owners[0]]
            dst_sw = dst_host.switch_id
            if dst_sw == sw_id:
                # 目的主机其实直连本机，但表项却指向互联口 -> 不一致
                return True, f"{entry.mac} 实际直连本机，表项端口 {port} 无效"
            first = tree.next_hop_link(sw_id, dst_sw)
            if first != port:
                cur_path = self._path_text(sw_id, dst_sw)
                return (
                    True,
                    f"换树后到 {dst_host.name}（{dst_sw}）的首跳已变为 {first}，"
                    f"旧表项仍指向 {port}（该端口当前仍可转发，但方向已过时）；"
                    f"当前树路径：{cur_path}",
                )
        return False, None

    def _path_text(self, src_sw: str, dst_sw: str) -> str:
        """可读的树上路径，如 SW1-L13-SW3-L23-SW2。"""
        if src_sw == dst_sw:
            return src_sw
        tree = self.tree
        prev: Dict[str, Optional[Tuple[str, str]]] = {src_sw: None}
        q = [src_sw]
        while q:
            cur = q.pop(0)
            if cur == dst_sw:
                break
            for l in topo.LINKS_AT_SWITCH[cur]:
                if l.id not in tree.tree_links:
                    continue
                nxt = topo.other_end(l, cur)
                if nxt not in prev:
                    prev[nxt] = (cur, l.id)
                    q.append(nxt)
        if dst_sw not in prev:
            return f"{src_sw} → 不可达 {dst_sw}"
        parts: List[str] = [dst_sw]
        cur = dst_sw
        while prev[cur] is not None:
            parent, lid = prev[cur]  # type: ignore[misc]
            parts.append(lid)
            parts.append(parent)
            cur = parent
        return "-".join(reversed(parts))

    def _all_entries(self) -> List[Tuple[str, MacEntry]]:
        out: List[Tuple[str, MacEntry]] = []
        for sw_id, per_vlan in self.mac_tables.items():
            for table in per_vlan.values():
                for e in table.values():
                    out.append((sw_id, e))
        return out

    def stale_entries(self) -> List[Tuple[str, MacEntry, str]]:
        out: List[Tuple[str, MacEntry, str]] = []
        for sw_id, e in self._all_entries():
            stale, reason = self.entry_staleness(sw_id, e)
            if stale:
                out.append((sw_id, e, reason or "失效"))
        return out

    # ----- 操作 API --------------------------------------------------------

    def toggle_link(self, link_id: str, up: Optional[bool] = None) -> Dict[str, Any]:
        with self._lock:
            if link_id not in topo.LINK_BY_ID:
                raise KeyError(link_id)
            old_tree = set(self.tree.tree_links)
            if up is None:
                self.link_up[link_id] = not self.link_up[link_id]
            else:
                self.link_up[link_id] = bool(up)
            new_tree = self.recompute_tree()
            changed = old_tree != set(new_tree.tree_links)
            stale = self.stale_entries()
            self.last_event = (
                f"互联线 {link_id} 已{'接回' if self.link_up[link_id] else '拔下'}；"
                f"转发树{'发生变化' if changed else '保持不变'}，"
                f"当前失效 MAC 表项 {len(stale)} 条（保留未删）"
            )
            return {
                "link_id": link_id,
                "up": self.link_up[link_id],
                "tree_changed": changed,
                "tree_links": sorted(new_tree.tree_links),
                "stale_count": len(stale),
                "event": self.last_event,
            }

    def reassign_hosts(
        self,
        assignments: Dict[str, int],
        mac_policy: str = "keep",
    ) -> Dict[str, Any]:
        """批量改配主机 VLAN 归属。

        assignments: {host_id: new_vlan}，未出现的主机保持原归属。
        mac_policy: "keep" 保留受影响 VLAN 的表项（失效项标 stale）；
                    "clear" 清除受影响 VLAN 的全部表项。
        冲突时抛 ReassignConflict，调用方整批拒绝、状态不变。
        """
        with self._lock:
            if not self.spec.reassignable:
                raise ValueError("当前场景不允许接入口 VLAN 改配")
            if mac_policy not in ("keep", "clear"):
                raise ValueError("mac_policy 只支持 keep / clear")
            if not isinstance(assignments, dict) or not assignments:
                raise ValueError("assignments 必须是非空的 {主机: VLAN} 映射")

            allowed = set(self.spec.vlans)
            for hid, vlan in assignments.items():
                if hid not in topo.HOST_BY_ID:
                    raise KeyError(hid)
                if not isinstance(vlan, int) or vlan not in allowed:
                    raise ValueError(
                        f"主机 {hid} 的目标 VLAN {vlan} 非法，仅支持 {sorted(allowed)}"
                    )

            # 1) 组装改配后的整份候选配置
            candidate = dict(self.host_vlan)
            candidate.update(assignments)

            # 2) 按改配后的整份配置检查同 VLAN 内 MAC 唯一性
            seen: Dict[Tuple[int, str], str] = {}
            conflicts: List[Dict[str, Any]] = []
            for hid in sorted(candidate):
                vlan = candidate[hid]
                mac = self.host_macs[hid].upper()
                key = (vlan, mac)
                if key in seen:
                    conflicts.append({
                        "vlan": vlan,
                        "mac": mac,
                        "hosts": [seen[key], hid],
                    })
                else:
                    seen[key] = hid
            if conflicts:
                raise ReassignConflict(conflicts, candidate)

            # 3) 计算实际变更与受影响 VLAN（新旧 VLAN 的并集）
            changes: List[Dict[str, Any]] = []
            affected_vlans: Set[int] = set()
            for hid, new_vlan in assignments.items():
                old_vlan = self.host_vlan[hid]
                if old_vlan != new_vlan:
                    changes.append({
                        "host": hid,
                        "host_name": topo.HOST_BY_ID[hid].name,
                        "old_vlan": old_vlan,
                        "new_vlan": new_vlan,
                    })
                    affected_vlans.add(old_vlan)
                    affected_vlans.add(new_vlan)

            removed = 0
            removed_detail: List[Dict[str, Any]] = []
            if changes:
                # 4) 落新归属
                self.host_vlan = candidate
                # 5) 表项策略
                if mac_policy == "clear" and affected_vlans:
                    for sw_id, per_vlan in self.mac_tables.items():
                        for vlan in affected_vlans:
                            table = per_vlan.get(vlan, {})
                            for mac, e in list(table.items()):
                                removed_detail.append({
                                    "switch": sw_id, "vlan": vlan,
                                    "mac": mac, "port": e.port,
                                })
                            removed += len(table)
                            per_vlan[vlan] = {}
            else:
                self.last_event = "批量改配：所有主机归属与现状一致，无变更"
                return {
                    "applied": False,
                    "changes": [],
                    "affected_vlans": [],
                    "mac_policy": mac_policy,
                    "removed_entries": 0,
                    "removed": [],
                    "assignments": dict(self.host_vlan),
                    "event": self.last_event,
                }

            self.last_event = (
                f"批量改配生效：{len(changes)} 台主机变更归属"
                + (f"，已清除受影响 VLAN {sorted(affected_vlans)} 的表项 {removed} 条"
                   if mac_policy == "clear"
                   else f"，保留受影响 VLAN {sorted(affected_vlans)} 的表项（失效项已标记）")
            )
            return {
                "applied": True,
                "changes": changes,
                "affected_vlans": sorted(affected_vlans),
                "mac_policy": mac_policy,
                "removed_entries": removed,
                "removed": removed_detail,
                "assignments": dict(self.host_vlan),
                "event": self.last_event,
            }

    def clear_mac(
        self,
        switch_id: Optional[str] = None,
        vlan: Optional[int] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if switch_id is not None and switch_id not in self.mac_tables:
                raise KeyError(switch_id)
            if vlan is not None and vlan not in self.spec.vlans:
                raise ValueError(f"当前场景不存在 VLAN {vlan}")
            targets = [switch_id] if switch_id else list(self.mac_tables.keys())
            removed = 0
            for sid in targets:
                per_vlan = self.mac_tables[sid]
                vlans = [vlan] if vlan is not None else list(per_vlan.keys())
                for vid in vlans:
                    removed += len(per_vlan[vid])
                    per_vlan[vid] = {}
            if switch_id is None and vlan is None:
                scope = "全部交换机的全部 VLAN"
            elif switch_id is None:
                scope = f"全部交换机的 VLAN {vlan}"
            elif vlan is None:
                scope = switch_id
            else:
                scope = f"{switch_id} 的 VLAN {vlan}"
            self.last_event = f"已清空 {scope} 的 MAC 表（删除 {removed} 条）"
            return {"removed": removed, "scope": scope, "event": self.last_event}

    def prune_stale(self) -> Dict[str, Any]:
        with self._lock:
            removed: List[Dict[str, Any]] = []
            for sw_id, per_vlan in self.mac_tables.items():
                for vlan, table in per_vlan.items():
                    for mac in list(table.keys()):
                        e = table[mac]
                        stale, reason = self.entry_staleness(sw_id, e)
                        if stale:
                            removed.append({
                                "switch": sw_id, "vlan": vlan,
                                "mac": mac, "port": e.port, "reason": reason,
                            })
                            del table[mac]
            self.last_event = f"已只删除失效 MAC 表项 {len(removed)} 条"
            return {"removed_count": len(removed), "removed": removed, "event": self.last_event}

    # ----- 发帧模拟 --------------------------------------------------------

    def _resolve_dst(self, dst: str) -> Tuple[str, Optional[str]]:
        """把目的参数解析成 (dst_mac, dst_host_id)。

        主机 id -> 取该主机当前 MAC；形如 MAC 地址的字符串 -> 裸 MAC（dst_host
        留空，实际收件人按源 VLAN 判定）。
        """
        token = str(dst).strip()
        if token in topo.HOST_BY_ID:
            return self._mac_of(token), token
        upper = token.upper()
        if MAC_RE.match(upper):
            return upper, None
        # 既不是已知主机也不是合法 MAC
        raise KeyError(token)

    def send_frame(self, src_id: str, dst: str) -> FrameRecord:
        with self._lock:
            if src_id not in topo.HOST_BY_ID:
                raise KeyError(src_id)
            dst_mac, dst_id = self._resolve_dst(dst)
            if dst_id is not None and src_id == dst_id:
                raise ValueError("源主机与目的主机不能相同")

            src = topo.HOST_BY_ID[src_id]
            frame_vlan = self._vlan_of(src_id)
            src_mac = self._mac_of(src_id)

            self.frame_seq += 1
            seq = self.frame_seq
            rec = FrameRecord(
                seq=seq,
                id=f"F{seq:04d}-{uuid.uuid4().hex[:6]}",
                src_host=src_id,
                dst_host=dst_id,
                src_mac=src_mac,
                dst_mac=dst_mac,
                vlan=frame_vlan,
                started_at=time.time(),
                tree_links_at_send=sorted(self.tree.tree_links),
            )
            self.total_sent += 1
            self.vlan_stats[frame_vlan]["sent"] += 1

            host_received: Set[str] = set()
            # 防止同一 (交换机, 入端口) 副本被重复处理
            processed: Set[Tuple[str, str]] = set()

            def log(ev: Dict[str, Any]) -> None:
                ev["n"] = len(rec.events) + 1
                ev.setdefault("vlan", frame_vlan)
                rec.events.append(ev)

            def learn(sw_id: str, ingress_port: str) -> MacEntry:
                table = self._table(sw_id, frame_vlan)
                mac = rec.src_mac
                e = table.get(mac)
                if e is None:
                    e = MacEntry(
                        mac=mac, vlan=frame_vlan, port=ingress_port,
                        learned_frame=seq, last_frame=seq,
                    )
                    table[mac] = e
                    log({
                        "type": "learn",
                        "switch": sw_id,
                        "switch_name": topo.SWITCH_BY_ID[sw_id].name,
                        "ingress_port": ingress_port,
                        "ingress_label": topo.port_label(sw_id, ingress_port),
                        "mac": mac,
                        "action": f"VLAN {frame_vlan} 学习源 MAC {mac} → 端口 {ingress_port}",
                    })
                else:
                    changed = e.port != ingress_port
                    e.port = ingress_port
                    e.last_frame = seq
                    e.learn_count += 1
                    log({
                        "type": "learn",
                        "switch": sw_id,
                        "switch_name": topo.SWITCH_BY_ID[sw_id].name,
                        "ingress_port": ingress_port,
                        "ingress_label": topo.port_label(sw_id, ingress_port),
                        "mac": mac,
                        "action": (
                            f"VLAN {frame_vlan} 刷新源 MAC {mac} → 端口 {ingress_port}"
                            + ("（端口已更新，旧表项被覆盖）" if changed else "")
                        ),
                        "port_changed": changed,
                    })
                return e

            def deliver_host(host_id: str, chain: List[str]) -> None:
                h = topo.HOST_BY_ID[host_id]
                # 接入端口只收所属 VLAN 的帧（泛洪出口已按 VLAN 过滤，双保险）
                if self.host_vlan[host_id] != frame_vlan:
                    log({
                        "type": "vlan_drop",
                        "host": host_id,
                        "host_name": h.name,
                        "result": f"{h.name} 接入端口属 VLAN {self.host_vlan[host_id]}，"
                                  f"丢弃 VLAN {frame_vlan} 帧",
                    })
                    return
                dup = host_id in host_received
                host_received.add(host_id)
                accepted = self._mac_of(host_id) == rec.dst_mac
                if accepted:
                    rec.accept_count += 1
                    rec.delivered = True
                    rec.routes.append({
                        "host": host_id,
                        "host_name": h.name,
                        "mac": h.mac,
                        "vlan": frame_vlan,
                        "chain": list(chain),
                        "chain_text": " → ".join(chain),
                    })
                rec.receipts.append({
                    "host_id": host_id,
                    "host_name": h.name,
                    "mac": self._mac_of(host_id),
                    "vlan": self.host_vlan[host_id],
                    "received_copy": True,
                    "accepted": accepted,
                    "duplicate_blocked": dup,
                    "route": list(chain),
                    "route_text": " → ".join(chain),
                })
                log({
                    "type": "host_recv",
                    "host": host_id,
                    "host_name": h.name,
                    "mac": self._mac_of(host_id),
                    "accepted": accepted,
                    "duplicate_blocked": dup,
                    "route_text": " → ".join(chain),
                    "result": ("目的主机收帧" if accepted else "收到副本但目的 MAC 不符，网卡丢弃"),
                })

            def cross_link(lid: str, from_sw: str, kind: str, chain: List[str]) -> None:
                """chain 末尾为当前（发出）交换机的可读名；本函数把链路与
                对端交换机追加进副本路径后继续投递。Trunk 承载全部 VLAN。"""
                link = topo.LINK_BY_ID[lid]
                to_sw = topo.other_end(link, from_sw)
                if not self.link_up.get(lid, False):
                    log({
                        "type": "link_skip", "link": lid, "from": from_sw,
                        "reason": "链路断开，无法发送",
                    })
                    return
                stats = self.link_stats[lid]
                stats[kind] += 1
                stats["total"] += 1
                stats[f"{kind}_v{frame_vlan}"] = stats.get(f"{kind}_v{frame_vlan}", 0) + 1
                if kind == "flood":
                    rec.flood_link_copies[lid] = rec.flood_link_copies.get(lid, 0) + 1
                else:
                    rec.unicast_link_copies[lid] = rec.unicast_link_copies.get(lid, 0) + 1
                rec.traversed_links.append({
                    "link": lid,
                    "link_name": link.name,
                    "from_switch": from_sw,
                    "to_switch": to_sw,
                    "kind": kind,
                    "vlan": frame_vlan,
                    "frame_seq": seq,
                })
                log({
                    "type": "egress_link",
                    "link": lid,
                    "link_name": link.name,
                    "from_switch": from_sw,
                    "to_switch": to_sw,
                    "kind": kind,
                    "detail": (
                        f"VLAN {frame_vlan} {'泛洪' if kind == 'flood' else '单播'}帧从 "
                        f"{topo.SWITCH_BY_ID[from_sw].name} 经 Trunk {lid} 发往 "
                        f"{topo.SWITCH_BY_ID[to_sw].name}"
                    ),
                })
                next_chain = chain + [lid, topo.SWITCH_BY_ID[to_sw].name]
                arrive(to_sw, lid, next_chain, kind)

            def arrive(sw_id: str, ingress_port: str, chain: List[str], _via_kind: str) -> None:
                guard_key = (sw_id, ingress_port)
                if guard_key in processed:
                    # 理论上树泛洪不会触发；触发说明出现环路，直接拦截并记录
                    log({
                        "type": "loop_guard",
                        "switch": sw_id,
                        "ingress_port": ingress_port,
                        "action": "同一 (交换机,入端口) 副本重复到达，环路守卫丢弃",
                    })
                    return
                processed.add(guard_key)

                sw = topo.SWITCH_BY_ID[sw_id]
                log({
                    "type": "switch_ingress",
                    "switch": sw_id,
                    "switch_name": sw.name,
                    "ingress_port": ingress_port,
                    "ingress_label": topo.port_label(sw_id, ingress_port),
                    "chain_text": " → ".join(chain),
                })

                # 1) 按入端口在帧 VLAN 的表里学习源 MAC
                learn(sw_id, ingress_port)

                # 2) 在帧 VLAN 的表里查目的 MAC
                table = self._table(sw_id, frame_vlan)
                entry = table.get(rec.dst_mac)
                if entry is not None:
                    stale, reason = self.entry_staleness(sw_id, entry)
                else:
                    stale, reason = False, None

                if entry is not None and not stale:
                    # 命中且有效 -> 单播
                    entry.hits += 1
                    out_port = entry.port
                    log({
                        "type": "lookup",
                        "switch": sw_id,
                        "switch_name": sw.name,
                        "dst_mac": rec.dst_mac,
                        "hit": True,
                        "stale": False,
                        "egress_port": out_port,
                        "egress_label": topo.port_label(sw_id, out_port),
                        "decision": f"VLAN {frame_vlan} 命中有效表项 → 单播",
                    })
                    if out_port in topo.HOST_BY_ID:
                        h = topo.HOST_BY_ID[out_port]
                        if h.switch_id != sw_id or self.host_vlan[out_port] != frame_vlan:
                            # 不应发生：表项有效性检查已覆盖
                            log({"type": "error", "message": "单播出口主机不属于本机或 VLAN 不符"})
                            return
                        deliver_host(out_port, chain + [h.name])
                    else:
                        cross_link(out_port, sw_id, "unicast", chain)
                    return

                # 未命中，或命中但过期 -> 沿当前树泛洪
                if entry is None:
                    decision = "未命中 → 沿当前转发树泛洪"
                    lookup_status = "miss"
                    detail = f"VLAN {frame_vlan} MAC 表无 {rec.dst_mac} 表项"
                else:
                    decision = "旧表项已失效 → 不按旧端口单播，改沿当前转发树泛洪"
                    lookup_status = "stale-hit"
                    detail = reason or "表项失效"
                log({
                    "type": "lookup",
                    "switch": sw_id,
                    "switch_name": sw.name,
                    "dst_mac": rec.dst_mac,
                    "hit": entry is not None,
                    "stale": entry is not None and stale,
                    "stale_reason": reason,
                    "entry_port": entry.port if entry else None,
                    "entry_port_label": (
                        topo.port_label(sw_id, entry.port) if entry else None
                    ),
                    "lookup_status": lookup_status,
                    "decision": decision,
                    "detail": detail,
                })

                # 泛洪出口：同 VLAN 的主机接入端口 + 树上 Trunk 口，除入端口
                egress_ports: List[Tuple[str, str]] = []  # (port, kind-dest)
                for h in topo.HOSTS_ON_SWITCH[sw_id]:
                    if h.port == ingress_port:
                        continue
                    if self.host_vlan[h.id] != frame_vlan:
                        continue  # 接入端口只收所属 VLAN 的帧
                    egress_ports.append((h.port, "host"))
                for lid in self.tree.tree_ports_of(sw_id):
                    if lid == ingress_port:
                        continue
                    egress_ports.append((lid, "link"))

                log({
                    "type": "flood",
                    "switch": sw_id,
                    "switch_name": sw.name,
                    "egress_ports": [
                        {
                            "port": p,
                            "label": topo.port_label(sw_id, p),
                            "dest_kind": k,
                        }
                        for p, k in egress_ports
                    ],
                    "decision": f"VLAN {frame_vlan} 泛洪副本数 {len(egress_ports)}"
                                f"（已排除入端口 {ingress_port} 与异 VLAN 接入口）",
                })

                for out_port, kind in egress_ports:
                    if kind == "host":
                        deliver_host(out_port, chain + [topo.HOST_BY_ID[out_port].name])
                    else:
                        cross_link(out_port, sw_id, "flood", chain)

            # 源主机把帧注入其接入交换机（入端口 = 源主机端口）
            src_sw = src.switch_id
            arrive(
                src_sw,
                src.port,
                [src.name, topo.SWITCH_BY_ID[src_sw].name],
                "inject",
            )

            # 汇总守卫：同一目的在同 VLAN 内必须恰好收一次
            if rec.accept_count > 1:
                rec.error = f"目的 MAC {dst_mac} 在 VLAN {frame_vlan} 收到 {rec.accept_count} 次，违反每帧最多一次"
                log({"type": "loop_guard", "message": rec.error})
            if rec.delivered:
                self.total_delivered += 1
                self.vlan_stats[frame_vlan]["delivered"] += 1

            self.frames.append(rec)
            self.last_event = (
                f"帧 {rec.id}（VLAN {frame_vlan}）：{src.name} → "
                f"{rec.to_dict()['dst_host_name']}，"
                f"{'已送达（目标收 1 次）' if rec.delivered else '未送达（同 VLAN 内无此 MAC 或不可达）'}；"
                f"互联线泛洪副本 {sum(rec.flood_link_copies.values())} 个"
            )
            return rec

    # ----- 快照 ------------------------------------------------------------

    def snapshot(self, frame_limit: int = 60) -> Dict[str, Any]:
        with self._lock:
            tree = self.tree
            links_out = []
            for l in topo.LINKS:
                roles = {
                    l.a: tree.role_of(l.a, l.id),
                    l.b: tree.role_of(l.b, l.id),
                }
                links_out.append({
                    "id": l.id,
                    "name": l.name,
                    "a": l.a,
                    "b": l.b,
                    "a_name": topo.SWITCH_BY_ID[l.a].name,
                    "b_name": topo.SWITCH_BY_ID[l.b].name,
                    "cost": l.cost,
                    "up": self.link_up[l.id],
                    "in_tree": l.id in tree.tree_links,
                    "roles": roles,
                    "trunk_vlans": list(self.spec.vlans),
                    "stats": dict(self.link_stats[l.id]),
                })

            switches_out = []
            for s in topo.SWITCHES:
                entries = []
                for per_vlan in self.mac_tables[s.id].values():
                    for e in per_vlan.values():
                        stale, reason = self.entry_staleness(s.id, e)
                        entries.append(e.to_dict(s.id, stale, reason))
                entries.sort(key=lambda x: (
                    x["vlan"], x["status"] != "stale", x["mac"],
                ))
                switches_out.append({
                    "id": s.id,
                    "name": s.name,
                    "bridge_id": s.bridge_id,
                    "is_root": s.is_root,
                    "root_path_cost": tree.root_path_cost.get(s.id),
                    "component_root": tree.component_root.get(s.id),
                    "tree_ports": tree.tree_ports_of(s.id),
                    "mac_entries": entries,
                    "mac_count": len(entries),
                    "stale_count": sum(1 for e in entries if e["status"] == "stale"),
                })

            hosts_out = []
            for h in topo.HOSTS:
                cur_vlan = self.host_vlan[h.id]
                hosts_out.append({
                    "id": h.id,
                    "name": h.name,
                    "mac": self._mac_of(h.id),
                    "vlan": cur_vlan,
                    "initial_vlan": self.spec.initial_vlans[h.id],
                    "switch": h.switch_id,
                    "switch_name": topo.SWITCH_BY_ID[h.switch_id].name,
                    "port": h.port,
                })

            frames = [f.to_dict() for f in list(self.frames)[-frame_limit:]]
            frames.reverse()  # 最新在前

            return {
                # 兼容旧前端/旧脚本：ring 场景仍给单 VLAN 号，dual 给 None
                "vlan": topo.VLAN_RING if self.scenario_id == topo.SCENARIO_RING else None,
                "scenario": self.scenario_id,
                "scenario_name": self.spec.name,
                "scenario_description": self.spec.description,
                "vlans": list(self.spec.vlans),
                "reassignable": self.spec.reassignable,
                "root": topo.ROOT_SWITCH_ID,
                "root_name": topo.SWITCH_BY_ID[topo.ROOT_SWITCH_ID].name,
                "tree_links": sorted(tree.tree_links),
                "tree_path_text": self._path_text(topo.ROOT_SWITCH_ID, "SW2")
                + " / " + self._path_text(topo.ROOT_SWITCH_ID, "SW3"),
                "links": links_out,
                "switches": switches_out,
                "hosts": hosts_out,
                "frames": frames,
                "vlan_stats": {str(v): dict(st) for v, st in self.vlan_stats.items()},
                "stats": {
                    "frames_sent": self.total_sent,
                    "frames_delivered": self.total_delivered,
                    "frames_undelivered": self.total_sent - self.total_delivered,
                    "link_flood_total": sum(s["flood"] for s in self.link_stats.values()),
                    "link_unicast_total": sum(s["unicast"] for s in self.link_stats.values()),
                    "stale_entries": len(self.stale_entries()),
                    "mac_entries_total": sum(
                        len(t) for per in self.mac_tables.values() for t in per.values()
                    ),
                },
                "last_event": self.last_event,
                "server_time": time.time(),
            }
