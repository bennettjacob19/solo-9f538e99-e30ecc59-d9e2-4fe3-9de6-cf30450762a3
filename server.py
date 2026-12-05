"""Flask 环网演练台：单 VLAN 断链改道 + 双 VLAN 接入口改配两个场景。

启动：
    python3 server.py                # 本地直跑（默认 0.0.0.0:8000）
    docker compose up --build        # 容器方式（见 docker-compose.yml）

API：
    GET  /api/state                 完整快照（场景/拓扑/树/各 VLAN MAC 表/帧/计数）
    POST /api/scenario              切换场景 {"scenario": "ring"|"dual"}，切换即复位
    POST /api/links/<lid>/toggle    拔插互联线，body 可选 {"up": true|false}
    POST /api/frames                发帧 {"src": "H1", "dst": "H3"} 或裸目的 MAC
                                    {"src": "H1", "dst": "AA:BB:CC:00:00:03"}
    POST /api/vlan/reassign         双 VLAN 批量改配
                                    {"assignments": {"H3": 20, "H4": 10},
                                     "mac_policy": "keep"|"clear"}
    POST /api/mac/clear             清空 MAC 表，body 可选 {"switch": "SW1", "vlan": 10}
    POST /api/mac/prune             只删除失效表项
    POST /api/reset                 复位当前场景
    GET  /healthz                   健康检查
"""

from __future__ import annotations

import os
from typing import Any, Dict

from flask import Flask, jsonify, render_template, request

from sim.engine import Network, ReassignConflict

# 单进程单例：gunicorn 以 1 worker + 多线程运行，保证演练状态一致。
network = Network()


def create_app() -> Flask:
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    # Flask 3：JSON 直接输出中文（不转 \uXXXX）
    app.json.ensure_ascii = False

    @app.get("/")
    def index() -> str:
        return render_template("index.html")

    @app.get("/healthz")
    def healthz():
        return jsonify({"ok": True, "service": "vlan-ring-drill", "status": "running"})

    @app.get("/api/state")
    def api_state():
        return jsonify(network.snapshot())

    @app.post("/api/scenario")
    def api_scenario():
        body = request.get_json(silent=True) or {}
        scenario = body.get("scenario")
        try:
            result = network.set_scenario(str(scenario))
        except KeyError:
            return jsonify({"error": f"未知场景 {scenario}，可选 ring / dual"}), 404
        return jsonify({"ok": True, "action": result, "state": network.snapshot()})

    @app.post("/api/links/<link_id>/toggle")
    def api_toggle_link(link_id: str):
        body: Dict[str, Any] = request.get_json(silent=True) or {}
        up = body.get("up")
        try:
            result = network.toggle_link(link_id, up)
        except KeyError:
            return jsonify({"error": f"未知互联线 {link_id}"}), 404
        return jsonify({"ok": True, "action": result, "state": network.snapshot()})

    @app.post("/api/frames")
    def api_send_frame():
        body = request.get_json(silent=True) or {}
        src = body.get("src")
        dst = body.get("dst")
        if not src or not dst:
            return jsonify({"error": "需要提供 src 与 dst（主机 id 或目的 MAC）"}), 400
        try:
            rec = network.send_frame(str(src), str(dst))
        except KeyError as e:
            return jsonify({"error": f"未知主机或非法目的 {e.args[0]}"}), 404
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, "frame": rec.to_dict(), "state": network.snapshot()})

    @app.post("/api/vlan/reassign")
    def api_reassign():
        body = request.get_json(silent=True) or {}
        assignments = body.get("assignments")
        mac_policy = body.get("mac_policy", "keep")
        if not isinstance(assignments, dict) or not assignments:
            return jsonify({"error": "assignments 必须是非空的 {主机 id: VLAN} 映射"}), 400
        try:
            result = network.reassign_hosts(assignments, mac_policy)
        except ReassignConflict as e:
            return jsonify({
                "error": str(e),
                "conflicts": e.conflicts,
                "candidate": e.candidate,
            }), 409
        except KeyError as e:
            return jsonify({"error": f"未知主机 {e.args[0]}"}), 404
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, "action": result, "state": network.snapshot()})

    @app.post("/api/mac/clear")
    def api_mac_clear():
        body = request.get_json(silent=True) or {}
        switch = body.get("switch")
        vlan = body.get("vlan")
        try:
            result = network.clear_mac(
                str(switch) if switch else None,
                int(vlan) if vlan is not None else None,
            )
        except KeyError:
            return jsonify({"error": f"未知交换机 {switch}"}), 404
        except ValueError as e:
            return jsonify({"error": str(e)}), 400
        return jsonify({"ok": True, "action": result, "state": network.snapshot()})

    @app.post("/api/mac/prune")
    def api_mac_prune():
        result = network.prune_stale()
        return jsonify({"ok": True, "action": result, "state": network.snapshot()})

    @app.post("/api/reset")
    def api_reset():
        network.reset()
        return jsonify({"ok": True, "state": network.snapshot()})

    return app


app = create_app()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8000"))
    app.run(host="0.0.0.0", port=port, threaded=True, debug=False)
