# 自测报告（2026-12-06）

## 环境

- 容器/构建沙箱：Linux 7.0（x86_64），Python 3.11.2，SQLite 3.40.1
- 依赖：fastapi 0.165.2、pydantic 2.14.4、uvicorn 0.55.0、pytest 9.2.0、httpx 0.29.0
  （见 `requirements.txt` / `requirements-dev.txt`）
- 沙箱内**无 docker 客户端与 daemon**（`which docker` 为空、无 `/var/run/docker.sock`），
  因此 Docker Compose 未在本机实际构建；改用同版本 Python 直接跑 uvicorn + TestClient 验证。

## 1. 自动化测试：`python3 -m pytest tests/`

结果：**13 passed**（约 4.6s）。

求解器（`tests/test_solver.py`，9 项）：

1. `test_demo_current_layout_fails_right_after_first_stop` — 现位布局第 2 段前轴
   1548kg 低于 1600kg 下限（复现题面故事）；
2. `test_min_moves_only_one_box_and_it_is_b05_to_slot_1` — 最少挪 1 箱且为 B05 7→1；
3. `test_selected_assignment_is_one_box_per_slot` — 分配为双射、8 位全回包、箱号齐全；
4. `test_max_margin_beats_or_equals_min_moves_margin` — 最大余量方案 246.5 ≥ 21.5；
5. `test_enumeration_count_is_permutations` — 枚举数 P(8,6)=20160；
6. `test_infeasible_returns_reason_and_diagnostics` — 无解返回中文原因与越界诊断；
7. `test_reweighed_scenario_still_feasible` — B05=460 复秤后仍有可行方案；
8. `test_all_boxes_unload_same_stop_single_leg` — 同站卸箱只生成 1 段；
9. `test_unknown_objective_raises` — 非法目标报错。

API 全流程（`tests/test_api_flow.py`，4 项，每个用例独立临时 SQLite）：

10. `test_health_docs_and_demo_scenario` — `/api/health`、`/docs`、`/openapi.json`
    含全部关键路径、`/api/demo/scenario` 8 箱位；
11. `test_solve_endpoint_and_validation` — 求解 200/201；箱数>箱位、距离超轴距、
    重复箱号、轴荷 min≥max 均 422；
12. `test_full_dispatch_lifecycle_with_reweigh` — 建表→错报 409 且返回逐箱差异、
    缺箱 409→正确报装开单→重复上报幂等→单号查询准出/404→复秤 420→460 级联失效
    （表+单）→旧单 `departable=false` 且原因含“复秤”→旧表报装 409→同重量复秤不失效→
    新重量建表开新单→列表/称重流水落库；
13. `test_infeasible_plan_cannot_issue_order` — 无解表报装返回 409 且不开单。

## 2. 端到端 HTTP 演示：`python scripts/demo_flow.py http://127.0.0.1:8000`

对常驻 uvicorn（`DB_PATH=./data/stowage.db`）执行，结果：

```
演示完成：44 项断言通过，0 项失败。   （退出码 0）
```

覆盖环节（每步均有断言，完整日志见运行记录）：

- 健康检查、`/docs` Swagger 可访问、根演示页可访问；
- 演示场景拉取；`min_moves`：现位第 2 段前轴 1548<1600 越限；选中方案仅挪 B05
  7→1；三段 F/R 全部合格（最小余量分别 185.75 / 263 / 21.5 kg）；
- `max_margin`：3 挪、最小余量 246.5kg，且不低于少挪方案；
- 无解场景：`feasible=false`，文案含“无解”及越界偏差；
- 建表 `PL20261206-100439-2237`（201），B05 称重记录落库；
- 故意错位报装（B05 报 2 号、B01 报 1 号）→ 409，`mismatches` 精确返回两条差异，
  且未产生出车单；
- 正确报装 → 出车单 `DC20261206-100439-af2a`，`departable=true`；
- 单号查询准出；不存在单号 404；
- 复秤 B05 420→460 → `changed=true`，`invalidated_plan_nos=[旧表]`、
  `invalidated_order_nos=[旧单]`；同重复秤 `changed=false`；
- 旧单查询 `departable=false`，原因“箱 B05 复秤改重（420kg → 460kg）…”；
  旧表 `status=invalid`；旧表报装 409“已失效”；
- 新重量重建表 `PL...-ecd0`（仍 1 挪，最小余量 59.5kg）并开新单 `DC...-e1bb`，
  新单准出且单号不同；
- 列表核对：2 张配载表、2 张出车单、15 条称重流水（含 `source=reweigh`）。

## 3. 数据库直查核对（sqlite3）

```
tables: weighings / stowage_plans / dispatch_orders
plans:
  PL20261206-100439-2237  feasible=1 status=invalid  moved=1 margin=21.5
                         invalid_reason=箱 B05 复秤改重（420kg → 460kg）…
  PL20261206-100439-ecd0  feasible=1 status=valid    moved=1 margin=59.5
orders:
  DC20261206-100439-af2a  plan=...2237 status=invalid
  DC20261206-100439-e1bb  plan=...ecd0 status=issued
B05 称重链: 420(plan_input, 旧表) → 460(reweigh) → 460(plan_input, 新表)
dispatch_orders.plan_no 外键 → stowage_plans.plan_no 存在
```

## 4. 其它核对

- `python3 -m compileall app scripts tests`：全部字节码编译通过；
- 演示页内联脚本抽取后 `node --check`：语法通过（Node v22）；
- `docker-compose.yml` 经 PyYAML 解析：服务、端口 `8000:8000`、
  `DB_PATH=/app/data/stowage.db`、绑定卷 `./data:/app/data`、healthcheck 均正确；
- 一键脚本 `bash scripts/selftest.sh`：退出码 0（pytest 13 passed + 临时库 8011 端口
  端到端 44 断言）。

## 5. 未在本沙箱执行 / 待补

- **未实际 `docker compose up --build`**：环境无 Docker。交付物含 `Dockerfile`
  （python:3.11-slim + 固定依赖 + HEALTHCHECK + 相同 uvicorn 启动命令）与
  `docker-compose.yml`，需在带 Docker 的环境做一次构建冒烟；
- 未做浏览器真机点击演示页（仅做了 JS 语法检查与 HTTP 层断言；页面调用的全部接口
  均已被 demo_flow/pytest 覆盖）；
- `/docs` Swagger UI 静态资源走 CDN，离线浏览器环境可能需要本地化 swagger-ui；
- 无鉴权/多用户、无 CI；这些在 README“已知限制”中列明。
