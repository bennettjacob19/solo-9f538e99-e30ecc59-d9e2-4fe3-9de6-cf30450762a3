# 环网演练台（Flask）：单 VLAN 断链改道 + 双 VLAN 接入口改配

机房试断一条上联，观察首帧能否改道、备用线会多转多少泛洪帧；再把两台
同 MAC 主机分置两个 VLAN，练习接入口批量改配与同 VLAN 冲突拒绝。
本项目用 Flask 做了一个可交互的双场景演练：

## 两个演练场景（页面顶部一键切换，切换即复位）

### 场景一：单 VLAN 环网断链改道（ring）

- 内置 **3 台交换机成环**（S1–S2–S3），每台接 **2 台主机**（共 6 台），全部属 VLAN 1；
- **固定根桥 S1**，按链路成本（均为 1）做 STP 式选举得到转发树：
  初始树 `{L12, L13}`，`L23` 在 S3 端阻塞（备用线，不转数据）；
- 网页可**拔插任意一条互联线**、选择源/目的主机发帧；
- 交换机**按入端口学习源 MAC**；目的命中**有效**表项则**单播**，
  未命中或表项随换树而过期则**只沿当前转发树泛洪**；
- 换树后发往仍连通主机的**首帧一定送达**——旧表项所指端口即使仍是转发
  端口，内核也会判失效并按未命中泛洪改道，随后由源 MAC 学习重建。

### 场景二：双 VLAN 接入口改配（dual）

- **H1/H3/H5 初始属 VLAN 10、H2/H4/H6 属 VLAN 20**；
- **H3 与 H4 的 MAC 相同**（`AA:BB:CC:00:00:03`，分属不同 VLAN 时合法）；
- 互联线为 **Trunk，同时承载 VLAN 10/20 两组流量**；接入端口只收所属 VLAN 的帧；
- **各 VLAN 独立学址**：每台交换机为每个 VLAN 维护独立 MAC 表，同 MAC 可在
  两个 VLAN 各有表项、互不覆盖；
- 页面上可**成批调整主机 VLAN 归属**：后端按改配后的**整份配置**检查同 VLAN
  内 MAC 是否唯一，**有冲突就整批拒绝**（HTTP 409），原归属、MAC 表和计数
  一律不变；无冲突才原子生效；
- 改配时可选 **保留有效表项**（失效表项标 `stale`，不会被错误单播）或
  **清除受影响 VLAN 的全部表项**；**改配本身不清零任何计数**；
- 发帧时选择**源主机和目的 MAC**（可填同 VLAN 内主机或裸 MAC），
  **实际收件主机按源 VLAN 判定**：H1→…0003 只送达 VLAN10 的 H3，
  H3↔H4 对调后同一帧改送达 H4，且目标每帧**恰好收一次**；
- MAC 表、帧记录、链路泛洪数均可**按 VLAN 筛选查看**。

> 核对记录与实测数据见 [`REPORT.md`](./REPORT.md)；自动化核对脚本见
> [`scripts/verify_drill.py`](./scripts/verify_drill.py)（单 VLAN）与
> [`scripts/verify_dual_vlan.py`](./scripts/verify_dual_vlan.py)（双 VLAN），
> 最近一次实测证据在 [`verification/`](./verification/)。

## 拓扑（两场景物理拓扑相同）

```
                 H1 (…0001)        H2 (…0002)
                    \               /
                     \             /
                      +---- S1 ----+      固定根桥 (Bridge ID …04:01)
                     /      |      \
                  L12/       |       \L13
                   /         |         \
          H3 -- S2 ---------+--------- S3 -- H5
          H4      \   L23(环回备用)   /      H6
                   \_________________/
```

dual 场景下 H3/H4 的 MAC 均为 `AA:BB:CC:00:00:03`，但 H3 在 VLAN 10、
H4 在 VLAN 20；接入线在页面按 VLAN 蓝/橙着色。

| 链路 | 端点 | 成本 | 初始角色 | 初始是否在转发树 |
|---|---|---:|---|---|
| L12 | S1↔S2 | 1 | S1 指定 / S2 根端口 | 是 |
| L13 | S1↔S3 | 1 | S1 指定 / S3 根端口 | 是 |
| L23 | S2↔S3 | 1 | S2 指定 / **S3 阻塞** | 否（备用） |

## 快速启动（Docker Compose）

```bash
docker compose up --build
# 打开 http://localhost:8000 （端口可用 DRILL_PORT=8080 docker compose up 覆盖）
```

容器内用 gunicorn 单 worker + 4 线程运行（演练状态在进程内存单例中），
带 `/healthz` 健康检查。停止：`docker compose down`。

## 本地直接运行（无 Docker 时）

```bash
python3 -m pip install -r requirements.txt
python3 server.py            # 监听 0.0.0.0:8000
# 或：python3 -m gunicorn --bind 0.0.0.0:8000 --workers 1 --threads 4 server:app
```

打开 <http://127.0.0.1:8000>。

## 双 VLAN 推荐核对顺序（页面“引导”区同样列出）

1. **同地址收发**：发 H1→目的 MAC `…00:03` —— 帧属 VLAN 10，只送达 H3；
   再发 H2→`…00:03`（VLAN 20）只送达 H4；观察两台远端交换机 VLAN10/20
   两张 MAC 表里同 MAC 表项独立共存。
2. **冲突拒绝**：改配面板把 H3 也改成 VLAN 20（与 H4 同 MAC 同 VLAN），
   应用返回冲突提示并整批拒绝，归属、MAC 表、计数均不变。
3. **批量对调**：点“预置：H3↔H4 对调”后应用，H3→VLAN 20、H4→VLAN 10 生效。
4. **改配后连通**：再发 H1→`…00:03`，收件人变为 H4（VLAN 10 新属主），
   目标恰好收一次；分别试“保留表项”与“清除受影响 VLAN 表项”两种策略。
5. **按 VLAN 核对**：用右侧 VLAN 筛选查看 MAC 表、实际收帧与各链路泛洪数；
   改配前后对比计数，确认改配不清零。
6. **场景复位**：切回单 VLAN 场景，链路、归属、表、帧记录、计数全部复位。

单 VLAN 场景的推荐核对顺序见页面引导，或 `scripts/verify_drill.py` 头部注释。

也可以一条命令自动完成核对（需要先启动服务）：

```bash
python3 -I scripts/verify_drill.py        # 单 VLAN：54 项断言
python3 -I scripts/verify_dual_vlan.py    # 双 VLAN：54 项断言
# DRILL_BASE_URL=http://127.0.0.1:8000 python3 -I scripts/verify_dual_vlan.py
```

证据写到 `verification/drill_*` 与 `verification/dual_drill_*`（JSON + Markdown）。

## HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 演练台页面 |
| GET | `/healthz` | 健康检查 |
| GET | `/api/state` | 完整快照：场景/VLAN/链路角色与计数/各 VLAN MAC 表/最近帧/概览 |
| POST | `/api/scenario` | 切换场景 `{"scenario":"ring"|"dual"}`，切换即复位 |
| POST | `/api/links/<lid>/toggle` | 拔插链路；body 可选 `{"up": false}` |
| POST | `/api/frames` | 发帧 `{"src":"H1","dst":"H3"}` 或裸目的 MAC `{"src":"H1","dst":"AA:..."}` |
| POST | `/api/vlan/reassign` | 双 VLAN 批量改配 `{"assignments":{"H3":20,"H4":10},"mac_policy":"keep"|"clear"}`；冲突返回 409 |
| POST | `/api/mac/clear` | 清空 MAC 表；body 可选 `{"switch":"SW1"}`、`{"vlan":10}` |
| POST | `/api/mac/prune` | 只删除当前失效表项，返回被删清单 |
| POST | `/api/reset` | 复位当前场景：链路/归属/表/计数/历史清空 |

帧记录关键字段：`vlan`、`events`（逐跳事件，含 VLAN 拒收 `vlan_drop`）、
`receipts`（每个同 VLAN 主机的副本/接受结果）、`routes`（被目的接受的路径链）、
`traversed_links`（经过的链路与 flood/unicast 类型及 VLAN）、
`flood_link_copies` / `unicast_link_copies`、`delivered` / `accept_count`。
链路计数另含 `flood_v10` / `flood_v20` 等按 VLAN 键。

## 内核语义说明（与真实网络的对应）

- 树计算是 STP 的教学化实现：固定根 + Dijkstra 根路径成本 + 根端口/指定端口
  选举（成本平手比 Bridge ID），阻塞端口不收转数据帧，泛洪只走树边。
- **VLAN 隔离**：帧在源主机接入交换机被打上源 VLAN 标记；Trunk 互联口承载
  全部 VLAN 不过滤，接入端口只向同 VLAN 主机发副本；学习与查表都在
  “交换机 + VLAN”维度独立进行，因此同 MAC 跨 VLAN 合法、同 VLAN 重复才是冲突。
- **整批改配**：先组装改配后的整份候选配置，按 `(VLAN, MAC)` 做唯一性校验，
  任一冲突即抛错且不落任何变更；通过后原子更新归属，再按策略保留或清除
  受影响 VLAN（新旧 VLAN 并集）的表项。
- **失效判定**：表项端口断开/被阻塞/不在当前树上、端口不再是到目的的首跳，
  或接入口主机已改配到别的 VLAN，即标记 `stale`；失效命中按未命中泛洪，
  不会错误单播。
- 泛洪出口 = 同 VLAN 主机接入口 + 本机树上 Trunk 口（除入端口）；树无环，
  内核另设 `(交换机,入端口)` 去重与主机收帧集合守卫，保证每帧每主机至多一次。

## 测试

```bash
python3 -I tests/test_engine.py       # 单 VLAN 内核不变量（255 项）
python3 -I tests/test_dual_vlan.py    # 双 VLAN 内核不变量（270 项，含随机压测）
python3 tests/test_api.py             # 单 VLAN Flask 路由（23 项，需安装 Flask）
python3 tests/test_api_dual.py        # 双 VLAN Flask 路由（29 项）
```

## 目录结构

```
server.py                    # Flask 应用与 JSON API（gunicorn 入口 server:app）
sim/
  topology.py                # 物理拓扑 + ring/dual 两个场景定义
  tree.py                    # 固定根 + 成本的转发树（STP 式选举）
  engine.py                  # 场景状态、按 VLAN 学址/转发、批量改配、帧记录、计数
templates/index.html         # 单页演练台结构（含 SVG 拓扑与改配面板）
static/styles.css            # 样式（含 VLAN 蓝/橙配色）
static/app.js                # 前端渲染与交互（原生 JS，无构建/无 CDN 依赖）
scripts/verify_drill.py      # 单 VLAN HTTP 端到端核对
scripts/verify_dual_vlan.py  # 双 VLAN HTTP 端到端核对
tests/                       # 两套内核测试 + 两套 API 测试
Dockerfile / docker-compose.yml / requirements.txt
REPORT.md                    # 做成 / 实测 / 待补 核对报告
verification/                # 最近一次自动核对的 JSON + Markdown 证据
```
