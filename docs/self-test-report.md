# 自测报告（2026-12-06，限载道路送货功能收尾）

## 环境

- 容器/构建沙箱：Linux 7.0（x86_64），Python 3.11.2，SQLite 3.40.1，Node v22（仅用于既有演示页 JS 检查）
- 依赖（与 `requirements.txt` / `requirements-dev.txt` 锁定版本一致）：
  fastapi 0.165.2、pydantic 2.14.4、uvicorn 0.55.0、pytest 9.2.0、httpx 0.29.0
  （沙箱初始无 pip，已用 get-pip 引导并以 `--user` 安装；应用代码**未新增任何第三方依赖**）
- 沙箱内**无 docker 客户端与守护进程**（`which docker/podman/docker-compose` 为空、
  无 `/var/run/docker.sock`），因此 Docker Compose 未在本机实际构建；
  改用与 Dockerfile 完全相同的启动命令
  `python3 -m uvicorn app.main:app --host 0.0.0.0 --port <port>`
  + 同版本依赖实测，并对 `docker-compose.yml` 做 YAML/字段核对。

---

## 一、本次新增功能：限载道路送货 API

### 实现内容（改动文件）

| 文件 | 说明 |
|---|---|
| `app/road_routing.py`（新增） | 纯计算求解器：`CargoModel`（沿用配载力矩模型，按出车单实装箱位+配载箱重算前后轴荷）、有向路网、随在车状态变化的道路上限核对、载重相关全源 Dijkstra、Held-Karp 站序 DP、K! 站序候选枚举、无解中文诊断与路径回溯 |
| `app/delivery_schemas.py`（新增） | `RoadIn / StationIn / DeliveryNetworkIn / DeliveryTripCreate / StopReportIn`，含 422 校验（道路非自环、站次/road_id 唯一、数值范围等） |
| `app/delivery_store.py`（新增） | 行程/回报仓储与状态机：建行程（校验出车单 issued+表 valid、站次映射全覆盖）、来源快照、回报事务、`(trip_no,stop_no)` 幂等、按实际位置+在车箱重算余程、列表/详情 |
| `app/delivery_routes.py`（新增） | 路由：`POST/GET /api/delivery-trips`、`GET /api/delivery-trips/{trip_no}`、`POST /api/delivery-trips/{trip_no}/stop-reports`、`GET /api/demo/delivery-scenario`、`GET /delivery` 演示页 |
| `app/delivery_demo.py`（新增） | 内置演示包：与题面同构的 6 箱 3 站数据、两套路网（`reroute` 含绕行 / `blocked` 无绕行）、正确报装位、预期数值与 8 步 /docs 操作清单 |
| `app/static/delivery.html`（新增） | 零依赖送货引导页 `/delivery`：一键备单、三个按钮分别跑收货主线/拒收改线/拒收停走、线路与逐路轴荷渲染、按行程号查询续办、接口日志 |
| `app/static/index.html`（修改） | 头部增加 `/delivery` 入口链接（其余逻辑未动） |
| `app/db.py`（修改） | `SCHEMA_SQL` 幂等新增 `delivery_trips`、`delivery_stop_reports` 两表及索引（同一 SQLite 库/卷，旧卷可平滑迁移） |
| `app/main.py`（修改） | 注册送货路由与 `/delivery` 页面、OpenAPI 新增“限载送货行程”标签、DESCRIPTION 增补第 7~9 条、版本 1.0.0 → 1.1.0 |
| `tests/test_road_routing.py`（新增，8 项） | 求解器单测：轴荷手算值、最优环线、路径回溯、卸货后限载路放行、重载堵点偏差、拒收停走诊断、K=0 回程、断连 |
| `tests/test_delivery_trips.py`（新增，10 项） | API 全流程：/docs+OpenAPI+演示包、建行程“先卸货过限载桥”、404、映射不一致 400、422、失效单 409、收货三连+幂等、拒收改线+拒收箱回仓、拒收停走+落库+幂等、**同库新建 TestClient 模拟重启续办** |
| `scripts/delivery_demo.py`（新增） | 对运行服务的端到端演示，**62 项断言**，覆盖任务要求的全部故事分支 |
| `scripts/selftest.sh`（修改） | 由 2 步扩为 3 步：pytest → 配载 e2e（demo_flow 44 断言）→ 送货 e2e（delivery_demo 62 断言） |
| `README.md`（修改） | 新增 3.6 完整 curl 流程与数值表、4.1 路由模型、第 5 节两表、目录结构、验证与限制更新 |
| `docs/self-test-report.md`（本文件，重写） | 本轮实测结果 |

既有 `app/solver.py / storage.py / schemas.py / demo_scenario.py / static/index.html`
与原 13 项测试**未改动行为**；原 `scripts/demo_flow.py` 保持可用。

### 关键设计与需求对照

1. **凭已开出的出车单**：建行程必须传 `DC-…`；服务端联查 `dispatch_orders`
   与 `stowage_plans`，要求单 `issued` 且表 `valid`，否则 409（复秤级联失效后的旧单
   不能建新行程，有测试 `test_trip_from_invalidated_order_rejected`）。
2. **沿用实装箱位与箱重**：轴荷模型的箱位距离取自配载表 `slots`，每箱实际槽位取
   出车单 `actual_loading_json`（报装时已与求解分配逐箱核对），箱重取配载表请求；
   并把这些快照存入 `delivery_trips.source_snapshot_json`，行程自包含、重启可续。
3. **填路口/站映射/有向道路**：`network.origin_node`、`stations[].stop_no→node_id`、
   `roads[]`（`from_node/to_node/minutes/front_axle_limit_kg/rear_axle_limit_kg`，
   支持可选 `road_id/name` 与平行边）；站次集合必须与出车单箱货的 `unload_stop`
   完全一致，否则 400 并返回 missing/extra。
4. **可调站序、路过不卸、逐段按在车箱核对**：Held-Karp + 每载重状态 Dijkstra；
   最短路可经过任意站点路口而不产生卸货事件；每条边在每个行车段用当时 aboard 集合
   核算 F/R 对道路**上限**的余量与违规。
5. **最短用时环线 + 道路 + 卸货次序**：回包 `total_minutes / unload_order /
   stop_visits / legs[].roads[] / road_sequence / order_candidates`；演示场景精确
   复现题面故事（见下）。
6. **司机回报语义**：`received` 才移除该站箱；`rejected` 把该站箱置入 `fixed_aboard`
   （始终随车，最后随返回段回仓）；回报后以**回报站路口**为 `current_node` 实时
   重算余程，响应给 `suggested_next_stop_no`。
7. **无路可走仍记录 + 提示无法续送**：回报事务先算余程再落库；不可行时 HTTP 200、
   `status=blocked`、`can_continue=false`、`message` 含“无法续送”，诊断含不可达路口
   与堵点道路/轴/偏差；回报与快照已持久化。
8. **同一停靠重发取原结果**：`UNIQUE(trip_no,stop_no)` + 前置查询，重复回报返回
   首次的 `route_snapshot_json` 与 `idempotent=true`（含 blocked 快照）；并发竞态
   还有 IntegrityError 兜底。
9. **原 SQLite 卷 + 重启续办**：新表建在 `DB_PATH`（默认 `./data/stowage.db`，
   Compose 为 `/app/data/stowage.db` 绑定挂载 `./data`）；`GET /api/delivery-trips/{no}`
   随时重建当前状态与余程。已做真实杀进程重启验证与旧 schema 迁移验证（见下）。
10. **Docker Compose 启动**：无需改 compose/Dockerfile/依赖（新代码全在 `app/` 内、
    仅用标准库与已有依赖）；配置通过 YAML 校验，启动命令与 Dockerfile CMD 一致。

### 演示场景的实测数值（求解器与 HTTP 回包一致）

配载沿用内置 min_moves 方案实装位：B01→2 号(0.7m)、B02→3 号(1.2m)、
B03→5 号(2.2m)、B04→6 号(2.7m)、**B05→1 号(0.2m，由 7 号挪来)**、B06→8 号(3.7m)；
空车 F=1200/R=1800，轴距 4.0m。

| 状态 | 在车箱 | 前轴 kg | 后轴 kg | 关键路 `LR-BRIDGE` 限值 F≤2000/R≤2600 |
|---|---|---:|---:|---|
| 全车始发 | B01–B06 | 2514.25 | 2675.75 | 超限（F 超 514.25、R 超 75.75），不可过 |
| 第 1 站卸 B01/B02 后 | B03,B04,B05,B06 | 1863.00 | 2477.00 | 合格（余量 137 / 123） |
| 第 2 站卸 B03/B04 后 | B05,B06 | 1621.50 | 2098.50 | 合格 |
| 第 3 站卸完回程 | 空车 | 1200.00 | 1800.00 | 合格 |
| 第 1 站拒收（B01/B02 随车）且 2、3 站已收，末程 | B01,B02 | 1851.25 | 1998.75 | 合格（普通无限载返回路） |

- **reroute 路网初始最优**：次序 `[1,2,3]`，36 分钟，道路序列
  `RD-01(O→J1,8) → LR-BRIDGE(J1→G,6) → G-J2(G→J2,4) → J2-J3(J2→J3,6) →
  J3-O(J3→O,12)`；限载桥所在段 aboard=`[B03,B04,B05,B06]`、F=1863/R=2477。
  6 个站序全部可行计数中最优 36，次优 `[1,3,2]=67`。
- **行程 A 收货主线**：报第 1 站 received → 余程 `[2,3]` 28 分钟仍走限载桥；
  报第 2 站 → `[3]` 18 分钟；报第 3 站 → completed，返回段 J3→O 空车 12 分钟；
  每站重发均幂等。
- **行程 C 拒收改线**：第 1 站 rejected → 全车重量压在 J1，限载桥不可用，
  余程改走 `BYPASS-W(J1→H,10)+BYPASS-E(H→G,10)`，次序 `[2,3]`、**42 分钟**；
  2、3 站收货后 completed，末段返回 aboard=`[B01,B02]`（拒收箱随车回仓，F=1851.25）。
- **行程 B 拒收停走（blocked 路网，J1 仅有限载桥出段）**：第 1 站 rejected →
  `can_continue=false`、`status=blocked`、文案含“无法续送”；诊断
  `unreachable_target_nodes=["J2","J3","O"]`，首堵点 LR-BRIDGE
  F=2514.25>2000（偏差 514.25）；回报与备注落库，重发返回同一 blocked 快照。

---

## 二、自动化测试：`python3 -m pytest tests/`

结果：**31 passed**（约 12s；每个 API 用例独立临时 SQLite，经 `DB_PATH` 环境变量隔离）。

- 原有 13 项全部通过（配载求解 9 + 配载 API 全流程 4），无回归；
- 新增 `tests/test_road_routing.py` 8 项：
  1. `test_axle_loads_match_hand_calculation` — 全车 2514.25/2675.75、卸 1 站后 1863/2477；
  2. `test_optimal_tour_unloads_first_before_limited_road` — 36 分钟 `[1,2,3]` 闭合环线、逐路合格；
  3. `test_shortest_path_chain_reconstructs_all_intermediate_nodes` — Dijkstra 父链含全部途经节点/边；
  4. `test_unload_at_station_makes_limited_return_road_pass` — 限载返回路载货不可过、卸后空车可过；
  5. `test_limited_arrival_road_blocks_when_loaded` — 驶入限载路重载超限→无解+偏差 151.25 诊断；
  6. `test_blocked_network_reject_diagnostics` — 拒收停走诊断与 514.25 偏差；
  7. `test_k0_returns_fixed_aboard_load` — 无待送站时仅载拒收箱返回；
  8. `test_no_route_when_station_disconnected` — 站点断连列入 unreachable。
- 新增 `tests/test_delivery_trips.py` 10 项（详见文件 docstring/断言），含
  演示包与 OpenAPI 路径、建行程故事数值、404/400/422/409 错误码、
  收货三连与幂等、拒收改线与回仓轴荷、拒收停走落库与幂等、
  以及**在同一临时库上新建第二个 `TestClient(app)`（重新触发 lifespan/init_db）
  模拟进程重启后 GET 续办并继续回报**。

## 三、一键自检：`bash scripts/selftest.sh`

退出码 **0**（完整日志 `/tmp/selftest-full.log`）：

```
== [1/3] pytest ==
31 passed, 1 warning in 11.94s
== [2/3] 启动临时服务并运行配载端到端演示 ==
演示完成：44 项断言通过，0 项失败。        （scripts/demo_flow.py，端口 8011，临时 DB）
== [3/3] 限载道路送货端到端演示 ==
送货演示完成：62 项断言通过，0 项失败。    （scripts/delivery_demo.py，同一临时服务）
全部自检通过。
```

`scripts/delivery_demo.py` 对独立临时库 + 8013 端口常驻 uvicorn 单跑亦为
**62 项断言通过 / 0 失败**（日志 `/tmp/delivery-e2e.740ywa/delivery_demo.log`）。
断言覆盖：健康检查、`/docs`、OpenAPI 4 个新路径、演示包；建表→报装→DC 单；
建 TR 行程的全部故事数值；三次收货回报与两次幂等重发；拒收改线/停走两分支；
行程列表计数；404/400/422 异常路径。

## 四、重启续办与旧卷迁移（专项实测）

1. **真实杀进程重启**（库路径 `/workspace/data/stowage.db`，即 Compose
   绑定挂载 `./data` 的宿主机对应文件）：
   - 服务 A（端口 8014，`DB_PATH=/workspace/data/stowage.db`）：建配载表
     `PL20261206-184246-7d…`、出车单 `DC20261206-184246-2c59`、行程
     `TR20261206-184246-bc29`，报第 1 站 received（返回 next=2）；
   - `kill` 服务 A → 同库启动服务 B → `GET /api/delivery-trips/TR…bc29`
     读到 1 条 received 回报、`current_node=J1`、`next_stop_no=2`、余程 `[2,3]`；
   - 经重启后的服务依次报第 2、3 站 → `status=completed`；重发第 1 站幂等；
   - sqlite 直查：6 张表齐全；`delivery_trips` 1 行 status=completed/current_node=J3；
     `delivery_stop_reports` 3 行（stop 1/2/3，节点 J1/J2/J3，result 全 received）。
2. **旧 SQLite 卷迁移**：用 `git show HEAD:app/db.py` 的原始三表 `SCHEMA_SQL`
   在 `/tmp/migtest/old_volume.db` 建旧库并插入旧 `PL-OLD-1/DC-OLD-1`；
   用新代码 `init_db()` 后表列表变为
   `delivery_stop_reports, delivery_trips, dispatch_orders, sqlite_sequence,
   stowage_plans, weighings`，旧两行数据完好；再次 `init_db()` 幂等无报错。

## 五、其它核对

- `python3 -m compileall app scripts tests`：全部编译通过；
- `docker-compose.yml` 经 PyYAML 解析：服务 `stowage-api`、镜像
  `tour-stowage-api:1.0.0`、端口 `8000:8000`、`DB_PATH=/app/data/stowage.db`、
  绑定卷 `./data:/app/data`、healthcheck、`restart: unless-stopped` 均正确；
  `Dockerfile` 仅 `COPY requirements.txt` 与 `COPY app ./app`，新模块随包进入镜像，
  CMD 为实测所用 uvicorn 命令；`.dockerignore` 未排除 `app/` 或 `requirements.txt`；
- OpenAPI 经 TestClient 生成无错误：共 14 个路径，新标签“限载送货行程”存在，
  `DeliveryTripCreate` 等 schema 正常注册；`/docs` 与 `/openapi.json` 在测试中 200；
- 两个零依赖页面的内联脚本抽取后均通过 `node --check`（Node v22）：
  `app/static/delivery.html`（新增 `/delivery`，GET 200 且含标题）与
  `app/static/index.html`（仅加 `/delivery` 链接，GET `/` 200）；
- 工作区改动清单：新增 `app/road_routing.py`、`app/delivery_schemas.py`、
  `app/delivery_store.py`、`app/delivery_routes.py`、`app/delivery_demo.py`、
  `app/static/delivery.html`、`tests/test_road_routing.py`、
  `tests/test_delivery_trips.py`、`scripts/delivery_demo.py`；
  修改 `app/db.py`、`app/main.py`（含 `/delivery` 页面路由）、
  `app/static/index.html`（入口链接）、`scripts/selftest.sh`、
  `README.md`、`docs/self-test-report.md`。未执行 git commit（按要求仅交付改动）。
- 本机手工运行在 `data/stowage.db` 留下 1 张完成态演示行程（该文件被
  `.gitignore` 的 `data/*.db*` 忽略）；删除 `data/*.db*` 即可恢复全新卷。

## 六、未在本沙箱执行 / 待补

- **未实际 `docker compose up --build`**：环境无 Docker 二进制/守护进程；
  已用同版本 Python 依赖与相同启动命令完成等价实测（含 `./data` 卷重启续办），
  在有 Docker 的机器执行 `docker compose up --build` 后可直接运行
  `python scripts/delivery_demo.py http://127.0.0.1:8000` 复验；
- `/docs` Swagger UI 静态资源走 CDN，离线浏览器需本地化 swagger-ui
  （配载流程有零依赖 `/` 页面，送货流程有零依赖 `/delivery` 页面，均无外部依赖）；
- 路由模型为确定性最短时间：未含装卸耗时、拥堵/时间窗、司机工时、多车调度；
  规模上限站 ≤8、道路 ≤300（与箱位 ≤8 的业务约束一致），更大网络需 A*/启发式；
- 暂无鉴权/多用户，`reporter/dispatcher` 仅记录；未加 CI；
- 未做浏览器真机点击（送货页内联 JS 已过 `node --check` 且路由 200，
  其调用的全部接口分支由 62 项 e2e 断言与 10 项 API 测试覆盖）。
