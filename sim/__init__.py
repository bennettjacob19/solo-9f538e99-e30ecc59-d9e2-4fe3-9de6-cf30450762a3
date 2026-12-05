"""环网断链改道 / 双 VLAN 接入口改配演练模拟包。"""

from .engine import Network, ReassignConflict

__all__ = ["Network", "ReassignConflict"]
