# 环网断链改道演练 · 核对报告

- 日期：2026-12-05
- 任务：Flask 单 VLAN 演练——三台成环交换机各接两台主机，固定根桥 + 链路成本选转发树；网页拔插互联线、选源目发帧；按入端口学习 MAC，命中单播、未命中沿树泛洪；每帧每主机最多收一次；换树后首帧必须送达（含旧表项端口仍可转发的情形）；支持清空 MAC 表 / 只删失效项；页面展示逐帧路径、收帧结果与各互联线泛洪帧数；Docker Compose 启动。
- 结论：**功能全部做成；四层自动化核对共 364 项断言/检查全部通过**（内核 255 + API 23 + HTTP 端到端 54 + 浏览器 DOM 交互 32），规定的“学习→断线→未变→改道→维护→接回”序列已实测跑通并落盘证据。**唯一未在本沙箱执行的是 `docker compose build/up`**（环境无 Docker 守护进程且无 root），已用同款 gunicorn 命令本地验证入口。

---

## 一、做成的事项（交付内容与需求对照）

| 需求 | 实现 | 位置 |
|---|---|---|
| Flask 单 VLAN 演练台 | Flask 3 应用，JSON API + 单页控制台，原生 JS/SVG/CSS，无外部 CDN/构建依赖 | `server.py`、`templates/index.html`、`static/` |
| 三台成环交换机、每台两台主机 | S1/S2/S3 环；H1–H6 分别双挂 S1/S2/S3；MAC 为内置地址 | `sim/topology.py` |
| 固定根桥 + 链路成本选转发树 | 根固定 SW1；Dijkstra 根路径成本 + 根端口/指定端口选举（平手比 Bridge ID），阻塞端口不入树 | `sim/tree.py` |
| 网页拔插一条互联线 | SVG 点线、链路表按钮、链路卡片按钮三处入口；`POST /api/links/<id>/toggle`，可显式 `{"up": bool}` | `static/app.js`、`server.py` |
| 选源/目的主机发帧 | 下拉框 + 拓扑点选（源/目模式自动切换）；`POST /api/frames` | 同上 |
| 按入端口学习源 MAC | 每台交换机对每个入帧执行学习/刷新（端口覆盖、计数），轨迹逐帧可见 | `sim/engine.py` `learn()` |
| 命中目的单播、未命中只沿树泛洪 | 有效命中→仅出 learned port；未命中/失效→除入端口外所有树转发端口（含主机口）泛洪 | `sim/engine.py` `arrive()` |
| 每帧目标最多收一次 | 树无环 + `(交换机,入端口)` 处理守卫 + 主机收帧集合去重；120 帧随机拔线压测无重复 | `sim/engine.py`、`tests/test_engine.py` |
| 换树后首帧送达，即使旧表项端口仍可转发 | 换树后按新树实时判定表项失效：端口断/阻塞/不在树，**或端口虽在树上但已不是到目的主机所在交换机的首跳**；失效命中按未命中泛洪改道，源 MAC 学习随即重建正确表项。旧表项保留并标 `stale`，不偷删 | `sim/engine.py` `entry_staleness()` |
| 清空 MAC 表 / 只删失效项 | `POST /api/mac/clear`（可按交换机）、`POST /api/mac/prune`（返回删除清单）；页面两个按钮 + MAC 表面板有效/失效徽标与原因 | `server.py`、`static/app.js` |
| 页面显示每帧路径与收帧结果 | 帧卡片：送达徽标、目的收次、路径链（按泛洪/单播着色）、每主机接受/丢弃/重复状态、逐跳事件轨迹（学习/查表/泛洪/出口/收帧） | `templates/index.html`、`static/app.js` |
| 各互联线泛洪帧数 | 每条链路累计 `flood/unicast/total`；SVG 徽章、右侧统计表、链路控制卡三处展示；每帧另给按链路的副本计数 | `sim/engine.py`、页面 |
| Docker Compose 启动 | `Dockerfile`（python:3.12-slim + gunicorn 单 worker/4 线程 + healthcheck）、`docker-compose.yml`（端口 `${DRILL_PORT:-8000}:8000`、健康检查）、`.dockerignore` | 根目录 |
| 核对并写明结果 | `scripts/verify_drill.py` 一键 HTTP 核对；证据 `verification/`；本报告 | `scripts/`、`verification/` |

### 关键设计：为什么“旧表项端口仍可转发”也不会卡住首帧

初始树 `{L12,L13}`、`L23` 在 S3 阻塞。学习阶段 `H3→H5` 的帧绕根走
`S2-L12-S1-L13-S3`，于是 **S3 学到 `H3 → L13`**。拔下 L12 后新树为
`{L13,L23}`：S3 的 L13 仍是根端口、仍可转发，但 S3 到 H3（挂 S2）的新首跳
已是 **L23**。若按朴素“命中即单播”，`H5→H3` 会从 L13 送到 S1，而 S1 的
`H3→L12` 旧项指向已断的 L12，帧在 S1 泛洪无出口而失败——正是题目要求
防住的情形。本内核把这类表项判为 `stale`（页面 MAC 表显示完整原因），
首帧在 S3 即按未命中沿新树泛洪，经 L23 送达 H3；回源帧 `H3→H5` 又把
S3 的 H3 表项刷新为 L23，之后恢复纯单播。这对应真实 STP 拓扑变化触发
MAC 老化/TC 刷新所要达成的收敛效果，而演练选择保留旧项、显式标失效，
让过程可观察、可手动剪枝。

---

## 二、实测了什么（全部为本次实际执行）

### 2.1 环境

- 沙箱：Linux，Python 3.11.2（初始无 Flask/pip，已用 get-pip 引导 pip 并
  `pip install --user flask==3.1.3`；另装 pyyaml、gunicorn 用于核对）；
  Node v22.23.4（`node --check` 与 jsdom 冒烟）。
- **无 `docker`/`podman` 二进制、无 sudo/root**，故容器构建运行无法在本机执行
  （见待补第 1 条）。

### 2.2 四层自动化核对结果

| 层 | 命令 | 结果 |
|---|---|---|
| 内核不变量 | `python3 -I tests/test_engine.py` | **255 通过 / 0 失败**：初始树角色、学习+断 L12 全序列、关键 stale 陷阱、MAC 剪枝/清空、接回恢复、120 帧随机拔线压测（每帧每主机至多一次）、双线上拔分区不误送达 |
| Flask 路由 | `python3 tests/test_api.py` | **23 通过 / 0 失败**：页面/静态/健康、快照结构、发帧、400/404 校验、拔插、MAC 维护、重置 |
|  live HTTP 端到端 | 启动 `python3 server.py`（:8000）后 `python3 -I scripts/verify_drill.py` | **54 通过 / 0 失败，退出码 0**；证据 `verification/drill_result.json`、`verification/drill_transcript.md`、`verification/run_console.log` |
| 真实前端执行 | jsdom 加载 :8001 真实页面并模拟点击（发帧/点主机/点 SVG 线/表格按钮/剪枝/清空/重置） | **32 项检查全部通过，浏览器侧 0 未捕获错误**（脚本在 `/tmp/ui-smoke/smoke.mjs`，不计入交付目录） |
| 容器入口验证 | `python3 -m gunicorn --bind 127.0.0.1:8002 --workers 1 --threads 4 server:app`（与 Dockerfile CMD 同款） | `/healthz` 200、`POST /api/frames` 送达、`GET /` 200；YAML 经 PyYAML 解析通过 |

前端 jsdom 核对实际抓到并修复了 **2 个真实缺陷**：
1. JS 链路状态键 `block` 与 CSS/SVG 类名 `state-blocked` 不一致，导致阻塞线
   不会套用灰色虚线样式、重渲染时旧类名残留——已统一为 `blocked`
   （`static/app.js`、`static/styles.css`）；
2. 修复键名后发现徽章文案三元判断仍写死旧键 `block`，会把阻塞线徽章误显示为
   “已断开”——已一并修正。修复后冒烟全绿。

### 2.3 规定演练序列的实测数据（最近一次 54 项核对，13 帧全部送达）

初始：树 `{L12,L13}`；L23 角色 `SW2:DESIGNATED / SW3:BLOCKING`，
L23 泛洪计数 0。

| 阶段 | 帧/操作 | 实测结果 |
|---|---|---|
| 学地址 | F1 H1→H3 | 首帧空表整树泛洪，L12、L13 各 1 泛洪副本，H3 收 1 次 |
| | F2 H3→H1 | 学到 H3 入口后单播 L12 送达 |
| | F3 H3→H5 | 泛洪经 L12→S1→L13→S3；**S3 学到 `H3→L13`（旧绕根路径）** |
| | F4 H5→H3 | 单播 L13+L12 回程；三台表各 3 条 |
| 断线 | 拔 L12 | 树重算为 `{L13,L23}`；`tree_changed=true`；保留 4 条旧项并标失效；其中 **SW3 `H3→L13` 失效原因含“新首跳已变为 L23”“L13 仍可转发”**，且 L13 角色仍为 SW3 的 ROOT |
| 路径未变 | F5 H1→H5 | **纯单播 `{L13:1}`**，路径 `H1→S1→L13→S3→H5`；L23 泛洪增量 0 |
| | F6 H5→H1 | 反向同样纯单播 L13 |
| 需要改道 | F7 H5→H3（陷阱首帧） | **送达、H3 仅收 1 次**；S3 出现 `stale-hit→泛洪` 事件；路径 `H5→S3→L23→S2→H3`；本帧泛洪副本 `{L13:1, L23:1}`（整树扇出）；**L23 泛洪 +1** |
| | F8 H1→H3 | 送达 1 次；路径 `S1-L13-S3-L23-S2-H3`；泛洪 `{L13:1,L23:1}`；**L23 累计泛洪增量 = 2** |
| | F9 H3→H5 | 重新学习后**纯单播 `{L23:1}`**；S3 的 H3 表项刷新为 L23（有效）、S2 的 H5 为 L23；L23 泛洪计数不增（仍 2） |
| 表项维护 | “只删失效项” | 删除 1 条（SW1 `H3→L12`），剪枝后全局限失效数 0 |
| | “清空 MAC 表” | 删除 8 条，三表全空 |
| | F10 H2→H6 | 空表沿新树泛洪 `{L13:1,L23:1}` 送达，MAC 表重新学到 ≥3 条 |
| 接回 | 恢复 L12 | 树恢复 `{L12,L13}`；SW2 的 `H2→L23` 被标失效（L23 在 SW2 端仍为 DESIGNATED 转发口、S3 端阻塞） |
| | F11 H3→H5 | 接回后首帧沿恢复树泛洪 `{L12:1,L13:1}`（不走 L23），送达 1 次 |
| | F12 H5→H3 | 再学后单播 `{L13:1,L12:1}`，路径恢复绕根 |
| | F13 H1→H3 | 经 L12 直接单播 `{L12:1}` |

**“备用线多转多少泛洪帧”的直接答案**：题目指定的两次改道试发
（F7 `H5→H3`、F8 `H1→H3`）各在备用线 **L23** 上产生 **1 个泛洪帧副本**，
合计 **多转 2 个泛洪帧**；随后 F9 回源已转为 L23 单播，不再增加泛洪计数。
若把阶段 5 清空表后的 F10（此时 L12 仍断）也算上，L23 累计泛洪为 3
（F7/F8/F10）；本次脚本结束时各线累计计数：

| 链路 | 泛洪帧 | 单播帧 | 总帧 | 结束状态 |
|---|---:|---:|---:|---|
| L12 | 3 | 4 | 7 | 在线·树边（S1 指定/S2 根端口） |
| L13 | 6 | 4 | 10 | 在线·树边（S1 指定/S3 根端口） |
| L23 | 3 | 1 | 4 | 在线但阻塞（S2 指定/**S3 阻塞**） |

13 帧全部 `delivered=true, accept_count=1`，无重复收帧。完整逐帧轨迹见
`verification/drill_transcript.md` 与 `drill_result.json`。

### 2.4 复现方式

```bash
# 终端 A：启动服务（本沙箱已用 python3 server.py 在 :8000 运行最终代码）
python3 -m pip install -r requirements.txt
python3 server.py
# 终端 B：
python3 -I tests/test_engine.py
python3 tests/test_api.py
python3 -I scripts/verify_drill.py        # 产出 verification/ 证据
# 容器方式（待有 Docker 的环境）：
docker compose up --build                 # 然后 python3 -I scripts/verify_drill.py --base http://localhost:8000
```

---

## 三、待补 / 局限（如实列出）

1. **Docker Compose 未在本沙箱实际构建运行**：环境没有 `docker` 命令/守护进程，
   也没有 sudo。已完成：compose YAML 解析校验、Dockerfile 逐行核对、
   用 requirements 中同款 gunicorn 命令在本机验证 WSGI 入口与 API 正常。
   待在带 Docker 的环境执行 `docker compose up --build` 并跑核对脚本确认
   镜像内依赖安装与端口/健康检查（这是唯一未闭环的启动方式验证）。
2. **未做真实浏览器人工目视**：前端已用 jsdom 真实加载并驱动 34 项交互检查、
   无 JS 错误，且据此修了 2 个样式/文案缺陷；但 SVG 动画、配色与布局
   建议在 Chrome/Firefox 打开 <http://127.0.0.1:8000> 人工过一眼。
3. **收敛时序被即时化**：树在拔线后立即重算（教学演练聚焦“首帧能否改道、
   备用线泛洪量”），未建模真实 STP 的 BPDU/Forward Delay（约 30–50 s）
   与 MAC 老化计时器；MAC 表也没有自动 aging，靠学习刷新与手动
   剪枝/清空管理（失效状态每次按当前树实时计算）。
4. **拓扑参数为内置常量**：链路成本、根桥、主机位置在 `sim/topology.py`
   固定（题目只要求拔插一条互联线）；页面暂不支持改成本/增删链路。
   `tree.py` 已按成本选举，后续可加成本编辑来演示“成本改变树”。
5. **L13 断链的专项 HTTP 脚本未单独编写**：对称场景由 `test_engine.py`
   的初始角色断言、固定序列与 120 帧随机拔线压测覆盖（随机序列会拔 L13/L23）；
   如需，可把 `verify_drill.py` 参数化链路 id 再补一条 L13 叙事证据。
6. **状态为进程内存单例**：已在 Dockerfile/compose 固定 gunicorn
   `--workers 1 --threads 4` 保证一致；若未来水平扩多实例，需把状态外置。
7. **尚未 git 提交**：按约定未主动 commit；工作区包含全部源码、测试、
   脚本与 `verification/` 证据，`git status` 可见新文件，需要时可再提交。

## 四、当前现场

- 主验证服务在本沙箱以 `python3 server.py` 运行于 `http://127.0.0.1:8000`
  （最终一次 54 项核对后的状态：13 帧历史、最终树 `{L12,L13}`、各线计数
  与本报告 2.3 节一致），可直接打开页面查看；停止可按端口找进程
  （`pgrep -af server.py` 后 `kill <pid>`）。
- 重置页面状态可用页面“重置演练”按钮或 `POST /api/reset`。
- 若在具备 Docker 的机器上复核：`docker compose up --build` 后，
  宿主机执行 `python3 -I scripts/verify_drill.py --base http://localhost:8000`
  应同样得到 54/54。

---

# 双 VLAN 接入口改配场景 · 增量核对报告（2026-12-05）

- 任务：在原演练页新增双 VLAN 接入口改配场景——H1/H3/H5 初始 VLAN 10、
  H2/H4/H6 初始 VLAN 20，H3/H4 MAC 相同，Trunk 承载两组；批量改配按整份
  配置校验同 VLAN MAC 唯一性、冲突整批拒绝；H3↔H4 对调生效；各 VLAN 独立
  学址、按原转发树单播/泛洪，接入口只收所属 VLAN；可选清除/保留受影响 VLAN
  表项，同 VLAN 连通目标下一帧恰好收一次；按 VLAN 查 MAC 表/收帧/链路泛洪数，
  改配不清零计数，场景切换复位；Docker Compose 启动；自测同地址收发、批量
  对调、冲突拒绝。
- 结论：**功能全部做成；六层自动化核对共 665 项断言全部通过**
  （单 VLAN 内核 255 + 双 VLAN 内核 270 + API 23/29 + 两个 HTTP 端到端各 54 +
  浏览器 DOM 35），原单 VLAN 行为零回归。

## 一、做成的事项（需求对照）

| 需求 | 实现 | 位置 |
|---|---|---|
| 双场景共存、页面切换并复位 | 顶部场景切换条；`POST /api/scenario`，切换即 `reset()`，链路/归属/表/帧/计数全复位 | `server.py`、`static/app.js`、`sim/engine.py` |
| H1/H3/H5=VLAN10、H2/H4/H6=VLAN20 初始归属 | 场景静态定义 + 引擎可变 `host_vlan` | `sim/topology.py` `SCENARIOS`、`engine.py` |
| H3/H4 MAC 相同（…0003） | dual 场景 MAC 表覆盖 H4；ring 场景仍为不同 MAC，切换互不污染 | `sim/topology.py` |
| Trunk 互联线承载两组 VLAN | 跨链路帧不过滤 VLAN，快照 `trunk_vlans:[10,20]`；接入口按帧 VLAN 过滤 | `sim/engine.py` `arrive()/deliver_host()` |
| 批量调整主机归属 | 改配面板 6 个主机 VLAN 下拉 + 预置对调；`POST /api/vlan/reassign` | `templates/index.html`、`static/app.js`、`server.py` |
| 整份配置校验同 VLAN MAC 唯一、冲突整批拒绝 | 先组装候选配置再按 `(VLAN,MAC)` 查重；冲突抛 `ReassignConflict`→HTTP 409，归属/表/计数均不变 | `engine.py` `reassign_hosts()` |
| H3↔H4 对调生效 | 对调后同 VLAN 仍唯一，原子生效；实测 H1→…0003 收件人由 H3 变 H4 | 端到端阶段 4 |
| 各 VLAN 独立学址 | MAC 表结构 `mac_tables[sw][vlan][mac]`，同 MAC 在 VLAN10/20 各有独立表项 | `engine.py` |
| 按原转发树单播和泛洪 | 沿用 `tree.py` 同一棵物理树；泛洪出口 = 同 VLAN 主机口 + 树上 Trunk 口（除入端口） | `engine.py` |
| 接入口只收所属 VLAN 的帧 | 泛洪出口跳过异 VLAN 主机口，`deliver_host` 再做一次 VLAN 双保险（轨迹记 `vlan_drop`） | `engine.py` |
| 选源主机和目的 MAC 发帧，收件人按源 VLAN 判定 | dst 支持主机 id 或裸 MAC（正则校验）；实测 H1→…0003 收 H3、H2→…0003 收 H4 | `engine.py` `_resolve_dst()` |
| 清除受影响 VLAN 表项 / 保留有效表项 | `mac_policy=clear/keep`；受影响 VLAN = 变更主机新旧 VLAN 并集；失效项标 stale 不被错误单播 | `engine.py` `reassign_hosts()` |
| 同 VLAN 连通目标下一帧恰好一次 | keep 下 H5→H1 纯单播收 1 次；clear 后首帧泛洪也收 1 次；守卫保证 accept_count≤1 | 内核 D6、端到端阶段 5 |
| 按 VLAN 查 MAC 表/收帧/链路泛洪数 | 三组 VLAN 筛选器；链路统计新增 `flood_v10/flood_v20`、`unicast_v10/v20`，分 VLAN 之和等于总量 | `static/app.js`、`engine.py` |
| 改配不清零计数 | 改配只动归属与（可选）表项，`link_stats/total_sent/vlan_stats` 全部保留，有断言 | 内核 D8、端到端阶段 3/4 |
| Docker Compose 启动 | 代码目录结构未变，原 Dockerfile/compose 直接可用（无新增依赖） | `Dockerfile`、`docker-compose.yml` |

### 关键设计点

1. **同 MAC 为什么不冲突也不会串**：学习与查表都带 VLAN 维度，
   `…0003` 在 SW1 的 VLAN10 表指向 H3 方向、VLAN20 表指向 H4 方向，是两条
   独立 `MacEntry`；帧的 VLAN 在源主机注入时确定，全程只查该 VLAN 的表。
2. **冲突原子性**：`reassign_hosts()` 在写任何状态前先算出整份候选配置并
   完成查重，冲突直接抛异常，调用方（Flask 409 / 页面红框）拿到冲突明细，
   引擎内不产生中间态。
3. **改配后的失效表项**：SW2 上旧的 `VLAN10 …0003→H3 接入口` 在 H3 改到
   VLAN20 后被 `entry_staleness()` 判失效（原因写明主机已改配），首帧不会
   被错误单播到 H3，而是泛洪送达新属主 H4，随后学习刷新——与断链改道同一套
   “保留旧项、显式标失效、首帧泛洪兜底”的教学语义。

## 二、实测结果（全部本次实际执行）

### 2.1 自动化核对汇总

| 层 | 命令 | 结果 |
|---|---|---|
| 单 VLAN 内核回归 | `python3 -I tests/test_engine.py` | **255 通过 / 0 失败**（零回归） |
| 双 VLAN 内核 | `python3 -I tests/test_dual_vlan.py` | **270 通过 / 0 失败**：初始配置、同 MAC 隔离、独立学址、冲突原子拒绝、对调生效、keep/clear 策略、未知 MAC  VLAN 内泛洪、计数保留、场景复位、90 帧随机压测、双 VLAN 拔线改道 |
| Flask 路由 | `test_api.py` / `test_api_dual.py` | **23 / 29 通过，0 失败**（含 409 冲突、400 非法 VLAN、404 非法目的、按 VLAN 清表） |
| HTTP 端到端 | `verify_drill.py` / `verify_dual_vlan.py` 对真实运行服务 | **各 54 通过 / 0 失败**，证据落盘 `verification/` |
| 真实前端 | jsdom 加载 :8000 真实页面模拟点击 | **35 项检查全部通过、0 window error**（脚本在 `/tmp/ui-smoke/smoke_dual.mjs`，不计入交付目录） |

### 2.2 三个必测场景的实测结论

- **同地址收发**：`H1→AA:BB:CC:00:00:03`（VLAN10）仅 H3 接受 1 次，H4 无任何
  收据；`H2→同 MAC`（VLAN20）仅 H4 接受；未知 MAC `…99:99` 在 VLAN10 内泛洪
  到 H3/H5、不送达，VLAN20 主机无副本。
- **批量对调**：预置 H3↔H4 并应用后，快照 H3=VLAN20、H4=VLAN10；再发
  `H1→…0003` 收件人变为 H4 且恰好 1 次；SW2 旧接入口表项带“已从 VLAN 10
  改配”失效原因。
- **冲突拒绝**：把 H3 改到 VLAN20（与 H4 同 MAC 同 VLAN，同时夹带 H1 的
  正常变更）返回 409 与冲突明细；拒绝后主机归属、MAC 表条数、帧计数、链路
  泛洪计数逐项断言均与拒绝前一致。

### 2.3 前端冒烟抓到并修复的真实缺陷

- dual 场景初始源/目的可能同时落到同 VLAN 第一个主机（H1→H1），首帧即报
  “源目相同”：已在 `renderSelects()` 中加入源目相同时自动顺延目的主机的
  逻辑，修复后冒烟全绿。

## 三、待补项

1. **Docker 构建/运行仍未在本沙箱执行**：环境无 docker 二进制（与上轮相同），
   本次未引入新依赖、未改容器入口，已用 `python3 server.py` 与同款 gunicorn
   语义在本地验证；需在带 Docker 的机器跑一次
   `docker compose up --build` + 两个核对脚本闭环。
2. **未做真实浏览器人工目视**：jsdom 覆盖了切换/收发/冲突/对调/筛选/复位的
   DOM 行为且无 JS 错误，但 VLAN 蓝/橙着色、SVG 动画建议 Chrome/Firefox 人工过一眼。
3. **未建模 802.1Q 标签细节与动态 Trunk 允许列表**：本演练 Trunk 固定承载场景
   内全部 VLAN；接入口为单一 untagged VLAN（access 口语义），未模拟 tagged
   access、native VLAN 等高级情形。
4. **主机 MAC 不可在页面修改**：双 VLAN 的同 MAC 前提由场景静态定义给出；
   题目只要求改 VLAN 归属，MAC 编辑未开放。
5. **尚未 git 提交**：按约定未主动 commit，需要时可在审阅后提交。
