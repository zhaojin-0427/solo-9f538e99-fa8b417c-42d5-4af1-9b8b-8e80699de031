# 巡展车单车多站配载 + 限载道路送货（FastAPI + SQLite + Docker Compose）

巡展车在各站卸箱后，后续行车段的前/后轴荷可能跌出允许范围。本服务录入
**空车前后轴荷、轴距、轴荷允许范围、至多 8 个箱位距前轴的距离**，以及每箱的
**实称重量、现位、卸货站次**，枚举全部“箱→箱位”分配，按站次逐段核算轴荷，
给出可执行的配载箱位、需要挪动的箱和各段轴荷；并把**称重记录、配载表、出车单**
存入 SQLite，支撑“凭表号报实装 → 一致才开单 → 复秤改重级联失效 → 凭单号查准出”
的完整闭环。

在此基础上新增**限载道路送货行程**：调度员凭已开出的出车单填报**始发路口、
卸货站对应的路口与有向道路**（每段标行驶分钟及前/后轴荷上限），系统沿用出车单的
**实装箱位**与配载表的**箱重**，按每段当时在车箱逐路核对限值，枚举可调送站顺序
（路过站点可不卸），给出**送完并返回始发路口的最短用时线路**（经过道路 + 卸货次序）；
司机凭行程号在建议下一站报**整站收货/拒收**——收货才卸箱，拒收不补送、该站箱随车
回仓，报完按实际位置与在车箱重算余程（可改线）；无路可走也照记现场结果并提示
“无法续送”；同一停靠重发幂等取原结果。行程与回报写入**同一个 SQLite 卷**，
重启后可续办。

- 交互文档：启动后打开 <http://127.0.0.1:8000/docs>（Swagger UI，可直接在页面上调试；
  新接口在“限载送货行程”标签，演示包在“演示”标签的 `GET /api/demo/delivery-scenario`）
- 引导演示页：<http://127.0.0.1:8000/>（零依赖单页，一键跑完配载业务流）
- 限载送货演示页：<http://127.0.0.1:8000/delivery>（零依赖单页，按钮级跑通
  “先卸货过限载桥 / 拒收改线 / 拒收停走”并可按行程号查询续办）
- 配载端到端演示：`python scripts/demo_flow.py`（44 项断言）
- 限载送货端到端演示：`python scripts/delivery_demo.py`（62 项断言，含先卸货过限载桥、
  拒收改线与拒收停走、幂等、异常路径）
- 自动化测试：`pytest`（**31 项**：配载求解 9 + 配载 API 流程 4 + 道路求解 8 +
  送货 API 全流程 10）
- 一键自检：`bash scripts/selftest.sh`（pytest + 临时库服务跑两套端到端脚本）

---

## 1. 快速启动

### 方式 A：Docker Compose（题目要求）

```bash
docker compose up --build
# 后台运行：docker compose up -d --build
```

- API：<http://127.0.0.1:8000>
- `/docs`：<http://127.0.0.1:8000/docs>
- SQLite 数据库持久化在宿主机 `./data/stowage.db`（挂载到容器 `/app/data`）
- 健康检查：`curl http://127.0.0.1:8000/api/health`

停止：`docker compose down`（数据保留在 `./data`；加 `-v` 会删除匿名卷，本项目用的是绑定挂载，需手动删 `./data/*.db`）。

### 方式 B：本机 Python 运行

```bash
python3 -m pip install -r requirements.txt
python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
```

> 开发/自测还需 `pip install -r requirements-dev.txt`（pytest、httpx）。

### 一键自检（pytest + 临时库起服务跑端到端）

```bash
bash scripts/selftest.sh
```

---

## 2. 演示场景与预期结果

`GET /api/demo/scenario` 返回内置场景（也可在 `/` 页面一键执行）：

- 空车：前轴 `1200 kg`、后轴 `1800 kg`，轴距 `4.0 m`；
- 允许范围：前轴 `1600~2700 kg`，后轴 `1300~3300 kg`；
- 8 个箱位距前轴 `0.2 / 0.7 / 1.2 / 1.7 / 2.2 / 2.7 / 3.2 / 3.7 m`（1、4 号空）；
- 6 个箱：

| 箱号 | 实重 kg | 现位 | 卸货站 |
|---|---:|---:|---:|
| B01 | 450 | 2 号 | 第 1 站 |
| B02 | 400 | 3 号 | 第 1 站 |
| B03 | 320 | 5 号 | 第 2 站 |
| B04 | 300 | 6 号 | 第 2 站 |
| B05 | 420 | 7 号 | 第 3 站 |
| B06 | 300 | 8 号 | 第 3 站 |

**题面故事的复现**：现位布局在第 1 站卸下 B01/B02 后，第 2 段
（第 1 站→第 2 站）前轴荷只有 **1548 kg < 1600 kg**，欠载 52 kg；
第 2 站再卸 B03/B04 后第 3 段前轴仅 1306.5 kg。

两种目标的求解结果（服务实测）：

| 目标 | 挪动箱数 | 方案 | 全程最小轴荷余量 |
|---|---:|---|---:|
| `min_moves`（优先少挪箱） | **1** | B05：7 号 → 1 号（最前空位） | 21.5 kg（第 3 段前轴 1621.5 kg） |
| `max_margin`（最大化最小余量） | 3 | B01 2→8、B05 7→1、B06 8→2 | **246.5 kg** |

复秤演示：`B05 420 → 460 kg` 后，旧表 `PL-...` 与旧单 `DC-...` 立即
`invalid`；按新重量重建表后，少挪箱方案仍为 1 箱（B05 7→1），最小余量升至
59.5 kg，并开出新出车单。

---

## 3. 在 /docs 走完整套流程（curl 等价命令）

> 也可以直接在 <http://127.0.0.1:8000/docs> 展开接口点 **Try it out**。
> 下面用 `$BASE` 表示服务地址，例如 `http://127.0.0.1:8000`。

### 3.1 试算（不落库）

```bash
curl -s $BASE/api/demo/scenario | python3 -m json.tool   # 取场景
curl -s -X POST $BASE/api/solve \
  -H 'Content-Type: application/json' \
  -d @scripts/demo_payload.min_moves.json | python3 -m json.tool
```

（`scripts/demo_flow.py` 内嵌同一载荷；`/api/demo/scenario` 可直接取到完整请求体。）

回包关键字段：

- `feasible` / `message`：是否有解与中文结论（无解时 `reason` + `diagnostics.violations` 给出每处越界）；
- `current_layout.legs`：**现位布局**自身在各段的轴荷与越界（讲清“第一站卸箱后前轴不够”）；
- `assignments[]`：每箱最终分配箱位、是否挪动；
- `slot_layout[]`：每个箱位放的箱号（一位一箱）；
- `moved_boxes[]`：要挪的箱（`from_slot_no → to_slot_no`）；
- `legs[]`：各行车段 `front_axle_kg / rear_axle_kg / 各向余量 / leg_min_margin_kg / within_limits`；
- `summary`：枚举分配数（8 位 6 箱为 P(8,6)=20160）与可行分配数。

### 3.2 求解并保存配载表（同时把录入重量写入称重表）

```bash
curl -s -X POST $BASE/api/stowage-plans -H 'Content-Type: application/json' \
  -d @- <<'JSON' | tee /tmp/plan.json
{ "objective": "min_moves",
  "vehicle": {"empty_front_axle_kg":1200,"empty_rear_axle_kg":1800,"wheelbase_m":4.0,
              "front_axle_min_kg":1600,"front_axle_max_kg":2700,
              "rear_axle_min_kg":1300,"rear_axle_max_kg":3300},
  "slots": [{"slot_no":1,"distance_from_front_m":0.2},{"slot_no":2,"distance_from_front_m":0.7},
            {"slot_no":3,"distance_from_front_m":1.2},{"slot_no":4,"distance_from_front_m":1.7},
            {"slot_no":5,"distance_from_front_m":2.2},{"slot_no":6,"distance_from_front_m":2.7},
            {"slot_no":7,"distance_from_front_m":3.2},{"slot_no":8,"distance_from_front_m":3.7}],
  "boxes": [
    {"box_code":"B01","weight_kg":450,"current_slot_no":2,"unload_stop":1},
    {"box_code":"B02","weight_kg":400,"current_slot_no":3,"unload_stop":1},
    {"box_code":"B03","weight_kg":320,"current_slot_no":5,"unload_stop":2},
    {"box_code":"B04","weight_kg":300,"current_slot_no":6,"unload_stop":2},
    {"box_code":"B05","weight_kg":420,"current_slot_no":7,"unload_stop":3},
    {"box_code":"B06","weight_kg":300,"current_slot_no":8,"unload_stop":3} ] }
JSON
PLAN_NO=$(python3 -c "import json;print(json.load(open('/tmp/plan.json'))['plan_no'])")
```

### 3.3 凭表号报实装箱位（不一致会退回）

```bash
# 正确报装：positions 必须与回包 assignments 的 assigned_slot_no 逐箱一致
curl -s -X POST $BASE/api/stowage-plans/$PLAN_NO/loading-report \
  -H 'Content-Type: application/json' \
  -d '{"reporter":"装车员","positions":[
    {"box_code":"B01","slot_no":2},{"box_code":"B02","slot_no":3},
    {"box_code":"B03","slot_no":5},{"box_code":"B04","slot_no":6},
    {"box_code":"B05","slot_no":1},{"box_code":"B06","slot_no":8}]}'
```

- 一致且表有效 → `200`，返回 `order.order_no`（`DC-...`）与 `departable:true`；
- 错位/缺箱/多箱/非法箱位 → `409`，`detail.message` 说明原因，`detail.mismatches`
  给出 `{box_code, expected_slot_no, actual_slot_no}`，**不开单**；
- 表已失效或原求解无解 → `409` 并说明；
- 同一表重复正确上报 → 幂等返回原单（`already_issued:true`）。

### 3.4 凭出车单号查是否仍准出车

```bash
ORDER_NO=...   # 上一步返回的 DC 单号
curl -s $BASE/api/dispatch-orders/$ORDER_NO
# "departable": true 表示单与表都有效；false 时 invalid_reason_detail 说明原因
```

### 3.5 复秤改重 → 旧表、旧单失效

```bash
curl -s -X POST $BASE/api/weighings \
  -H 'Content-Type: application/json' \
  -d '{"box_code":"B05","weight_kg":460,"note":"复秤：B05 实重 460kg"}'
# 返回 changed:true 与 invalidated_plan_nos / invalidated_order_nos
curl -s $BASE/api/dispatch-orders/$ORDER_NO   # departable 变为 false
curl -s -X POST $BASE/api/stowage-plans/$PLAN_NO/loading-report -H 'Content-Type: application/json' -d '{...}'
# 409：配载表已失效，不能开单
```

之后用新重量重新 `POST /api/stowage-plans` 建表、报装，即得到新的出车单。

其它查询：`GET /api/stowage-plans`、`GET /api/stowage-plans/{plan_no}`、
`GET /api/dispatch-orders`、`GET /api/weighings?box_code=B05`。

### 3.6 限载道路送货：建行程、求最短线路、司机回报与余程重算

先按 3.2~3.3 用内置 6 箱场景建表并正确报装，拿到 `DC-…` 出车单
（演示包 `GET /api/demo/delivery-scenario` 已直接给出 `stowage_request` 与
逐箱 `loading_positions`，可省去手算报装位）。

**(1) 取演示路网与步骤**

```bash
curl -s $BASE/api/demo/delivery-scenario | python3 -m json.tool
```

回包 `networks.reroute.network`（含绕行便道）与 `networks.blocked.network`
（无绕行）即可直接作为建行程的 `network`；`walkthrough` 是在 /docs 里逐步
Try-it-out 的操作清单。

**(2) 凭出车单创建行程**

```bash
curl -s -X POST $BASE/api/delivery-trips \
  -H 'Content-Type: application/json' \
  -d @- <<'JSON' | tee /tmp/trip.json
{ "order_no": "DC-xxxx",
  "dispatcher": "调度员-小王",
  "network": {
    "origin_node": "O",
    "stations": [
      {"stop_no": 1, "node_id": "J1", "name": "一号站路口（限载桥桥头）"},
      {"stop_no": 2, "node_id": "J2"},
      {"stop_no": 3, "node_id": "J3"} ],
    "roads": [
      {"road_id":"RD-01", "from_node":"O","to_node":"J1","minutes":8,
       "front_axle_limit_kg":6000,"rear_axle_limit_kg":6000},
      {"road_id":"LR-BRIDGE", "from_node":"J1","to_node":"G","minutes":6,
       "front_axle_limit_kg":2000,"rear_axle_limit_kg":2600,"name":"限载桥"},
      {"road_id":"BYPASS-W", "from_node":"J1","to_node":"H","minutes":10,
       "front_axle_limit_kg":6000,"rear_axle_limit_kg":6000},
      {"road_id":"BYPASS-E", "from_node":"H","to_node":"G","minutes":10,
       "front_axle_limit_kg":6000,"rear_axle_limit_kg":6000},
      {"road_id":"G-J2", "from_node":"G","to_node":"J2","minutes":4,
       "front_axle_limit_kg":6000,"rear_axle_limit_kg":6000},
      {"road_id":"G-J3", "from_node":"G","to_node":"J3","minutes":8,
       "front_axle_limit_kg":6000,"rear_axle_limit_kg":6000},
      {"road_id":"J2-J3", "from_node":"J2","to_node":"J3","minutes":6,
       "front_axle_limit_kg":6000,"rear_axle_limit_kg":6000},
      {"road_id":"J3-O", "from_node":"J3","to_node":"O","minutes":12,
       "front_axle_limit_kg":6000,"rear_axle_limit_kg":6000},
      {"road_id":"J2-O", "from_node":"J2","to_node":"O","minutes":15,
       "front_axle_limit_kg":6000,"rear_axle_limit_kg":6000} ] } }
JSON
TRIP_NO=$(python3 -c "import json;print(json.load(open('/tmp/trip.json'))['trip_no'])")
```

回包（`201`）关键字段：

- `trip_no`：行程号 `TR-…`，司机凭此回报；`status=planned`；
- `continuation`（与 `initial_route` 相同）/ `initial_route`：
  - `feasible`、`total_minutes`：最短环线用时（演示路网实测 **36 分钟**）；
  - `unload_order`：卸货次序，演示最优为 **`[1,2,3]`**；
  - `stop_visits[]`：每站的路口、卸货箱号、到达段号；
  - `legs[]`：按卸货事件划分的行车段，含 `path_nodes`、`aboard_box_codes`、
    当时前/后轴荷，以及 `roads[]` 中每条有向道路的分钟、限值、轴荷余量与
    `within_limits/violations`；
  - `road_sequence[]`：扁平化的“经过道路”序列；
  - `order_candidates[]` / `summary`：全部 `K!` 站序中前 5 个可行候选与
    可行站序数（演示 6 个站序中最优 `[1,2,3]=36`，次优 `[1,3,2]=67`）；
  - 无解时 `feasible=false`、中文 `reason` 与 `diagnostics.blocked_roads`
    （哪条路、哪种在车状态、哪个轴超上限多少）、`unreachable_target_nodes`。

**题面故事的量化复现**（实装箱位 = min_moves 方案，B05 在 1 号位）：

| 行车时点 | 在车箱 | 前轴 kg | 后轴 kg | LR-BRIDGE 限值 F≤2000 / R≤2600 |
|---|---|---:|---:|---|
| 始发后（全车） | B01~B06 | 2514.25 | 2675.75 | **前后均超限，不可过**（F 偏差 514.25） |
| 第 1 站卸 B01/B02 后 | B03~B06 | 1863.00 | 2477.00 | 合格（余量 137 / 123 kg） |
| 第 2 站卸 B03/B04 后 | B05/B06 | 1621.50 | 2098.50 | 合格 |
| 第 3 站卸完（回程） | 空车 | 1200.00 | 1800.00 | 合格 |

所以最短环线必然“**先到 J1 卸第 1 站，再走 LR-BRIDGE**”：
`O →(8) J1 →[卸1]→ LR-BRIDGE(6) → G →(4) J2 →[卸2]→(6) J3 →[卸3]→(12) O`，
合计 `8+6+4+6+12=36` 分钟。

**(3) 司机在建议下一站报整站收货**

```bash
curl -s -X POST $BASE/api/delivery-trips/$TRIP_NO/stop-reports \
  -H 'Content-Type: application/json' \
  -d '{"stop_no":1,"result":"received","reporter":"司机-老李","note":"完好"}'
```

- `result=received` 才把该站箱卸车；回包 `suggested_next_stop_no=2`，
  `continuation` 是按**实际位置 J1** 与**剩余在车箱 B03~B06** 重算的余程
  （仍走限载桥，28 分钟，桥段前轴 1863kg）；
- 依次对 `stop_no=2、3` 上报；第 3 站收货后 `trip_status=completed`，
  `continuation` 只剩 `J3→O` 的空车返回段（12 分钟）；
- 同一 `(trip_no, stop_no)` 重复上报：返回 `idempotent=true` 与**首次当时的
  余程快照**，不重复卸箱/改算（脚本与测试均覆盖）。

**(4) 拒收后改线（reroute 路网）**

用 `networks.reroute.network` 另建一张行程，对第 1 站报
`{"stop_no":1,"result":"rejected","note":"整站破损"}`：

- 第 1 站箱 B01/B02 **不补送、随车回仓**，当前在车仍是全部 6 箱
  （F=2514.25/R=2675.75），LR-BRIDGE 依旧不可用；
- 服务端重算得到新最优余程：`J1 → BYPASS-W(10) → H → BYPASS-E(10) → G →
  G-J2(4) → J2 → J2-J3(6) → J3 → J3-O(12) → O`，卸货次序改为
  **`[2,3]`、42 分钟**，道路序列不含 LR-BRIDGE；
- 再报第 2、3 站收货后行程 `completed`，最后返回段的在车箱恰为拒收的
  `B01、B02`（F=1851.25/R=1998.75），即“拒收站的箱随车回仓”。

**(5) 拒收后停走（blocked 路网）**

用 `networks.blocked.network`（J1 只有 LR-BRIDGE 一条出段、无绕行）建行程，
第 1 站拒收后：

- HTTP 仍为 `200`，现场回报与重算快照照常落库（`delivery_stop_reports`）；
- 回包 `can_continue=false`、`trip_status=blocked`，`message` 明确含
  **“无法续送”**，`continuation.feasible=false` 并给出诊断：
  `unreachable_target_nodes=["J2","J3","O"]`、堵点 LR-BRIDGE 前轴
  2514.25kg > 上限 2000kg（偏差 514.25kg）；
- 对同一停靠重发拒收：`idempotent=true`，返回首次的 blocked 快照。

**(6) 重启后续办**

行程/回报在同一 SQLite 库的新表中（Compose 绑定挂载 `./data`）。重启服务后：

```bash
curl -s $BASE/api/delivery-trips/$TRIP_NO | python3 -m json.tool
```

`GET /api/delivery-trips/{trip_no}` 返回当前 `status`、`stop_states`、
`reports`、`current_load` 与按现状实时重算的 `continuation` / `next_stop_no`，
司机可凭行程号继续回报。列表：`GET /api/delivery-trips`。

**校验与错误码**：出车单不存在 → 404；出车单/配载表已失效（如复秤级联）→ 409；
路网站点映射未覆盖出车单全部卸货站次（或缺/多站）→ 400 并给
`missing_stop_nos/extra_stop_nos`；道路自环、重复站次/road_id、非法
`result`、越界数值 → 422；向不存在行程/未登记站次回报 → 404/400。

一键跑完整送货故事（62 项断言，含上述全部分支与幂等/异常）：

```bash
python scripts/delivery_demo.py http://127.0.0.1:8000
```

---

## 4. 算法与物理模型

- 轴距 `L`，箱位 `j` 距前轴 `d_j ∈ [0,L]`，箱重 `w`。力矩平衡得附加轴荷：
  前轴 `w·(L-d_j)/L`，后轴 `w·d_j/L`。
- **行车段**由卸货站次自动生成：不同站次排序 `s₁<…<s_K`，第 k 段为“驶往第 s_k 站”
  的路段，段内仍载 `unload_stop ≥ s_k` 的箱（在该站卸下的箱到达前仍占轴荷）。
- **枚举**：m 个箱分配到 n 个不同箱位的全部排列 `P(n,m) ≤ 8! = 40320`
  （演示场景 P(8,6)=20160），纯 Python 秒级完成。
- 每段核算 `F、R` 及对上下限的双向余量；`min_margin = min(各段、两轴到限值的最小距离)`，
  为负即越界（带 1e-6 kg 容差）。
- 选优：
  - `min_moves`：排序键 `(挪箱数, -全程最小余量)`——先最少挪箱，同数取余量最大；
  - `max_margin`：排序键 `(-全程最小余量, 挪箱数)`——先最大余量，同值取少挪。
- 挪箱判定：分配箱位 ≠ 录入 `current_slot_no`（`null` 现位按挪箱计）；
  满位时一次交换对应 2 个挪箱。
- 无解时在全部枚举中取“最接近可行”（最小余量最大）的分配，输出每处越界的
  段号/轴/方向/偏差，以及中文处置建议。
- 输入校验（Pydantic 422）：箱位号 1~8 且唯一、距离不超轴距、箱号唯一、
  箱数 ≤ 箱位数、现位必须存在且不重复占用、轴荷 min<max、重量为正。

### 4.1 限载道路路由模型（`app/road_routing.py`）

- 路网为**有向图**：节点=路口（任意字符串编号），边=有向道路，边权=行驶分钟，
  边约束=前/后轴荷**上限**（`front_axle_limit_kg / rear_axle_limit_kg`）。
- 某条边在某载重状态下可行，当且仅当当时在车箱按实装箱位算出的
  `F ≤ 前轴上限` 且 `R ≤ 后轴上限`（1e-6 kg 容差）；空车基线轴荷仍参与核对
  （因此限值低于空车轴荷的路永远不可用）。
- 两次卸货事件之间在车箱集合不变：对每个“已卸站集合 mask”（`2^K`，
  `K=卸货站数 ≤ 箱数 ≤ 8`），在仅保留该状态可行边的子图上做全源 Dijkstra
  （键 `(分钟, 跳数)`，等距按道路号，结果确定），并回溯节点/道路链。
- 顶层用 **Held-Karp 子集 DP** 求 `当前路口 → 遍历全部待送站（次序可调）→
  返回始发路口` 的最小分钟环线；拒收站的箱作为 `fixed_aboard` 始终计入、
  不占待送站；收货站的箱在该站事件后从载重状态移除。
- 两点间最短路允许途经其它卸货站路口而不产生卸货事件（“路过可以不卸”）；
  另枚举全部 `K!` 站序（≤40320）给出候选耗时与可行站序数。
- 无解时输出当前载重下的不可达目标路口与逐路越界诊断（道路、轴、载荷、限值、偏差），
  供 API 中文回包与司机现场提示使用。求解为纯 Python 标准库实现，
  规模上限（站 ≤8、道路 ≤300、节点随道路）下毫秒~秒级。

## 5. 数据库与状态机（SQLite）

```
weighings        称重流水：box_code, weight_kg, source(plan_input/reweigh/manual), plan_no, note, created_at
stowage_plans    配载表：plan_no(P L...), objective, feasible, status(valid/invalid),
                 invalid_reason, request_json, result_json, box_codes_json, weights_json,
                 moved_count, worst_margin_kg, message
dispatch_orders  出车单：order_no(DC...), plan_no(FK, UNIQUE), status(issued/invalid),
                 invalid_reason, actual_loading_json, reporter, snapshot_json
delivery_trips   送货行程：trip_no(TR...), order_no(FK), status(planned/in_progress/
                 completed/blocked), dispatcher, note, origin_node, current_node,
                 network_json(调度员填报的规范化路网), source_snapshot_json
                 (车辆/箱位几何/箱重/实装箱位快照), initial_route_json,
                 current_route_json(最近重算余程), message, created_at
delivery_stop_reports  停靠回报：id, trip_no(FK), stop_no, station_node,
                 result(received/rejected), reporter, note, created_at,
                 route_snapshot_json(报完重算的余程快照), UNIQUE(trip_no, stop_no)
```

- 建配载表时，每个箱的录入重量同时写一条 `weighings(source=plan_input)`；
- `POST /api/weighings` 对同箱最近一次称重比较：**重量变化**才把所有含该箱的
  `valid` 配载表置 `invalid`，并把其 `issued` 出车单级联置 `invalid`（同一事务）；
  重量不变只追加流水、不失效；
- 出车单查询实时联表判断 `departable = 单状态 issued 且表状态 valid`；
- 建送货行程要求出车单仍 `issued` 且配载表 `valid`；行程把来源数据**快照**进
  `source_snapshot_json`，之后即使旧表被复秤失效，已建行程仍按建单时沿用的
  实装箱位/箱重推进；
- 司机回报在一个写事务内插入 `delivery_stop_reports`（`UNIQUE(trip_no,stop_no)`
  兜底幂等）并更新 `delivery_trips.status/current_node/current_route_json`；
  重复回报直接返回该行保存的 `route_snapshot_json`（首次原结果）；
- 新表由 `init_db()` 的 `CREATE TABLE IF NOT EXISTS` 幂等创建，**旧 SQLite 卷
  升级不丢数据**（已用 HEAD 旧 schema 建库验证迁移）；
- 数据库路径由 `DB_PATH` 环境变量控制；默认 `./data/stowage.db`，
  容器内为 `/app/data/stowage.db`（Compose 绑定挂载 `./data`，即“原 SQLite 卷”）。

## 6. 目录结构

```
/workspace
├── app/
│   ├── main.py              # FastAPI 路由、异常处理、生命周期、根演示页、路由注册
│   ├── schemas.py           # 配载请求 Pydantic 模型与跨字段校验
│   ├── solver.py            # 轴荷物理模型 + 全枚举 + 双目标选优 + 无解诊断
│   ├── road_routing.py      # 限载路网：在车轴荷核对 + 载重相关 Dijkstra + Held-Karp 站序 DP
│   ├── delivery_schemas.py  # 行程创建 / 司机回报 Pydantic 模型
│   ├── delivery_store.py    # 行程/回报仓储、状态机、幂等、余程重算编排
│   ├── delivery_routes.py   # /api/delivery-trips* 与 /api/demo/delivery-scenario 路由
│   ├── delivery_demo.py     # 限载送货内置演示场景（两套路网与预期数值）
│   ├── db.py                # SQLite 连接与建表（含 delivery_trips / stop_reports）
│   ├── storage.py           # 仓储/业务编排：落库、复秤级联、报装校验开单
│   ├── demo_scenario.py    # 内置配载演示场景（与题面故事一致）
│   └── static/index.html   # 零依赖引导演示页（/）
├── tests/                   # pytest：求解器 9 + 配载 API 4 + 道路求解 8 + 送货 API 10
├── scripts/
│   ├── demo_flow.py         # 配载端到端演示（44 断言）
│   ├── delivery_demo.py     # 限载送货端到端演示（62 断言）
│   ├── demo_payload.*.json  # 配载试算载荷
│   └── selftest.sh         # pytest + 临时库起服务跑两套 e2e 的一键自检
├── docs/self-test-report.md
├── Dockerfile
├── docker-compose.yml
├── requirements.txt / requirements-dev.txt
├── pytest.ini
└── README.md
```

## 7. 验证情况

详见 [`docs/self-test-report.md`](docs/self-test-report.md)。摘要：

- `python3 -m pytest tests/`：**31 passed**（原 13 项无回归 + 新增 18 项）；
- `bash scripts/selftest.sh`：退出码 0——pytest 31 passed + 临时库 8011 端口
  配载端到端 **44 项断言** + 限载送货端到端 **62 项断言**全部通过；
- `python scripts/delivery_demo.py` 对常驻 uvicorn 实测覆盖：OpenAPI/docs 新路径、
  演示包、建表开单、建行程最优环线（1→2→3/36 分钟、限载桥 F=1863 合格且
  所在段已卸 B01/B02）、逐站收货重算（28→18→返回）、重复回报幂等、
  拒收改线（绕行 2→3/42 分钟、拒收箱 B01/B02 随车回仓 F=1851.25）、
  拒收停走（`can_continue=false` + “无法续送” + 诊断 + 落库 + 幂等）、
  映射/自环/非法结果/404/400/422 异常路径、行程列表计数；
- **重启续办实测**：用 Compose 同款库路径 `./data/stowage.db` 起服务 A，
  建 `TR-…` 并报第 1 站收货后杀进程；同库重启服务 B，`GET` 行程读到原回报、
  `next_stop_no=2`，继续报 2/3 站至 `completed`；sqlite 直查两表 3 条回报齐全；
- **旧卷迁移实测**：用 git HEAD 版 `db.py` 的旧三表 schema 建库并写入旧单，
  新代码 `init_db()` 幂等新增两张行程表，旧表数据完整；
- `python3 -m compileall app scripts tests` 编译通过；
  `docker-compose.yml` 通过 PyYAML 解析与字段核对；
  演示页内联 JS 经 `node --check` 语法通过（本次未改动该页）。

## 8. 已知限制 / 待补

- 本构建沙箱**没有 docker 二进制与守护进程**（`which docker` 为空、无
  `/var/run/docker.sock`），因此未实际执行 `docker compose build/up`；
  Dockerfile 与 Compose 已按标准编写并通过 YAML/字段核对，应用已用与镜像
  固定依赖同版本的 Python 3.11 + fastapi 0.165.2 + uvicorn 0.55.0 以
  Dockerfile 中相同启动命令实测（含绑定挂载路径 `./data` 的重启续办）。
  在有 Docker 的机器上执行 `docker compose up --build` 即可复验。
- `/docs` 的 Swagger UI 默认从 CDN 加载静态资源；离线环境下可改用根路径的
  自包含演示页 `/`（配载流程），或后续把 swagger-ui 资源本地化。
- 道路路由假设：道路时间为给定分钟常数、无装卸耗时/拥堵/时间窗；模型为
  确定性最短时间，未建模司机工时、车辆容量（箱位/重量已由配载环节约束）与
  多车/多行程并发调度；同一出车单可建多张行程（演示需要），行程之间不互斥。
- 路网规模设了输入上限（站 ≤8、道路 ≤300、节点随道路），Held-Karp 复杂度
  `O(2^K K^2)` 加每载重状态全源 Dijkstra，满足当前 ≤8 卸货站；更大网络需换
  列生成/启发式或 A*。
- 暂未提供鉴权/多用户与调度员/司机权限；回报人仅作记录字段。
- 未做前端构建工程（配载页 `/` 与送货页 `/delivery` 均为原生 HTML/JS 零依赖页面），
  也未加 CI 配置；送货页的内联 JS 已通过 `node --check` 与 TestClient 200 核对，
  但未做浏览器真机点击（其调用的全部接口均由 62 项 e2e 断言与 10 项 API 测试覆盖）。
