"""环网演练：内置物理拓扑与场景定义。

物理拓扑固定：三台交换机成环（SW1-SW2-SW3），每台接两台主机，共 6 台
主机；根桥固定 SW1，互联链路带成本，转发树由 STP 式选举算出。

在同一物理拓扑上提供两个演练场景：
* ring（单 VLAN 环网断链改道，原场景）：全部主机属 VLAN 1，6 个主机
  6 个不同 MAC；
* dual（双 VLAN 接入口改配）：H1/H3/H5 初始属 VLAN 10、H2/H4/H6 属
  VLAN 20，且 H3 与 H4 的 MAC 相同（分属不同 VLAN 时合法）；互联线为
  Trunk，同时承载两个 VLAN；接入口只收所属 VLAN 的帧。

页面上不可改物理拓扑，只可拔插互联线（两场景均可）与在 dual 场景下
批量改配主机 VLAN 归属。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Tuple

# 场景 id
SCENARIO_RING = "ring"
SCENARIO_DUAL = "dual"

# VLAN 常量
VLAN_RING = 1
DUAL_VLANS: Tuple[int, int] = (10, 20)
DUAL_VLAN_A = 10
DUAL_VLAN_B = 20

ROOT_SWITCH_ID = "SW1"

# 端口命名约定：
#   主机接入端口 id == 主机 id（如 "H1"），在所属交换机的端口表里即 "H1"
#   互联端口 id == 互联链路 id（如 "L12"），链路两端交换机各自用同一个链路 id
# 这样 MAC 表项里的 port 在“本机交换机”上下文内唯一。


@dataclass(frozen=True)
class SwitchSpec:
    id: str
    name: str
    bridge_id: str
    is_root: bool = False


@dataclass(frozen=True)
class HostSpec:
    id: str
    name: str
    mac: str          # ring 场景（默认）MAC；dual 场景 MAC 由场景表覆盖
    switch_id: str
    port: str  # 接入端口 id（等于主机 id）


@dataclass(frozen=True)
class LinkSpec:
    id: str
    name: str
    a: str  # 一端交换机 id
    b: str  # 另一端交换机 id
    cost: int = 1


@dataclass(frozen=True)
class ScenarioSpec:
    """一个演练场景的静态定义（VLAN 归属的运行时改动由 engine 持有）。"""
    id: str
    name: str
    vlans: Tuple[int, ...]
    host_macs: Dict[str, str]          # host id -> MAC（大写）
    initial_vlans: Dict[str, int]      # host id -> 初始 VLAN
    reassignable: bool                 # 是否允许接入口改配
    description: str


SWITCHES: List[SwitchSpec] = [
    SwitchSpec("SW1", "S1 根桥", "00:11:22:33:44:01", is_root=True),
    SwitchSpec("SW2", "S2", "00:11:22:33:44:02"),
    SwitchSpec("SW3", "S3", "00:11:22:33:44:03"),
]

HOSTS: List[HostSpec] = [
    HostSpec("H1", "主机 H1", "AA:BB:CC:00:00:01", "SW1", "H1"),
    HostSpec("H2", "主机 H2", "AA:BB:CC:00:00:02", "SW1", "H2"),
    HostSpec("H3", "主机 H3", "AA:BB:CC:00:00:03", "SW2", "H3"),
    HostSpec("H4", "主机 H4", "AA:BB:CC:00:00:04", "SW2", "H4"),
    HostSpec("H5", "主机 H5", "AA:BB:CC:00:00:05", "SW3", "H5"),
    HostSpec("H6", "主机 H6", "AA:BB:CC:00:00:06", "SW3", "H6"),
]

LINKS: List[LinkSpec] = [
    LinkSpec("L12", "S1↔S2 互联线", "SW1", "SW2", cost=1),
    LinkSpec("L13", "S1↔S3 互联线", "SW1", "SW3", cost=1),
    LinkSpec("L23", "S2↔S3 环回备用线", "SW2", "SW3", cost=1),
]

SWITCH_BY_ID: Dict[str, SwitchSpec] = {s.id: s for s in SWITCHES}
HOST_BY_ID: Dict[str, HostSpec] = {h.id: h for h in HOSTS}
LINK_BY_ID: Dict[str, LinkSpec] = {l.id: l for l in LINKS}

# ---------------------------------------------------------------------------
# 场景定义
# ---------------------------------------------------------------------------

_RING_MACS: Dict[str, str] = {h.id: h.mac.upper() for h in HOSTS}
_RING_VLANS: Dict[str, int] = {h.id: VLAN_RING for h in HOSTS}

# dual 场景：H3/H4 MAC 相同（AA:BB:CC:00:00:03），分别落在 VLAN 10/20
_DUAL_MACS: Dict[str, str] = dict(_RING_MACS)
_DUAL_MACS["H4"] = "AA:BB:CC:00:00:03"
_DUAL_VLANS: Dict[str, int] = {
    "H1": DUAL_VLAN_A, "H3": DUAL_VLAN_A, "H5": DUAL_VLAN_A,
    "H2": DUAL_VLAN_B, "H4": DUAL_VLAN_B, "H6": DUAL_VLAN_B,
}

SCENARIOS: Dict[str, ScenarioSpec] = {
    SCENARIO_RING: ScenarioSpec(
        id=SCENARIO_RING,
        name="单 VLAN 环网断链改道",
        vlans=(VLAN_RING,),
        host_macs=_RING_MACS,
        initial_vlans=_RING_VLANS,
        reassignable=False,
        description="全部主机属 VLAN 1；拔插互联线观察转发树重算与首帧改道。",
    ),
    SCENARIO_DUAL: ScenarioSpec(
        id=SCENARIO_DUAL,
        name="双 VLAN 接入口改配",
        vlans=DUAL_VLANS,
        host_macs=_DUAL_MACS,
        initial_vlans=_DUAL_VLANS,
        reassignable=True,
        description=(
            "H1/H3/H5 属 VLAN 10、H2/H4/H6 属 VLAN 20；H3 与 H4 MAC 相同；"
            "互联线为 Trunk 同时承载两组 VLAN，可批量改配接入口归属。"
        ),
    ),
}

# 兼容旧引用（仅 ring 语义；新代码请通过 engine 的场景状态解析 MAC 属主）
HOST_BY_MAC: Dict[str, HostSpec] = {h.mac.upper(): h for h in HOSTS}
VLAN_ID = VLAN_RING

# 每台交换机上的接入主机
HOSTS_ON_SWITCH: Dict[str, List[HostSpec]] = {}
for _h in HOSTS:
    HOSTS_ON_SWITCH.setdefault(_h.switch_id, []).append(_h)

# 每台交换机 incident 的互联链路
LINKS_AT_SWITCH: Dict[str, List[LinkSpec]] = {s.id: [] for s in SWITCHES}
for _l in LINKS:
    LINKS_AT_SWITCH[_l.a].append(_l)
    LINKS_AT_SWITCH[_l.b].append(_l)


def other_end(link: LinkSpec, switch_id: str) -> str:
    """返回链路 link 上相对于 switch_id 的对端交换机 id。"""
    if link.a == switch_id:
        return link.b
    if link.b == switch_id:
        return link.a
    raise ValueError(f"交换机 {switch_id} 不在链路 {link.id} 上")


def port_label(switch_id: str, port_id: str) -> str:
    """把交换机内端口 id 渲染成可读标签。"""
    if port_id in HOST_BY_ID:
        h = HOST_BY_ID[port_id]
        return f"{SWITCH_BY_ID[switch_id].name}·{h.name}端口"
    if port_id in LINK_BY_ID:
        return f"{SWITCH_BY_ID[switch_id].name}·{LINK_BY_ID[port_id].id} 口"
    return f"{SWITCH_BY_ID[switch_id].name}·{port_id}"
