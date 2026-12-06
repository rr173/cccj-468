# Weight Lab — 共用教学砝码配组后端

用 Python 3.11 标准库 + SQLite 实现的本地 HTTP 后端，面向多所职业学校共用一套实体砝码的场景。它把实验室给出的单重上下界、差值/合重上下界转换成精确线性约束，只有当**所有当前有效测量都允许的质量取值**使所选砝码总重落在课题区间内时，才签发配重状态。

没有第三方依赖；HTTP 层使用 `http.server`，精确计算使用 `fractions.Fraction` 与自带两阶段单纯形，持久化使用 SQLite。

## 快速开始

```bash
# 1. 写入并运行完整教学示例（会生成 data/weight_lab_demo.db）
python3 -m weight_lab.cli demo --db data/weight_lab_demo.db

# 2. 启动 HTTP API
python3 -m weight_lab.cli serve --db data/weight_lab_demo.db --host 127.0.0.1 --port 8000

# 也可以一条命令完成播种并启动：
./scripts/run_demo.sh
```

打开另一个终端：

```bash
curl -s http://127.0.0.1:8000/api/health
curl -s 'http://127.0.0.1:8000/api/states?continuable=true'
curl -s http://127.0.0.1:8000/api/combinations/SET-A1
curl -s http://127.0.0.1:8000/api/measurements?measurement_no=M-W-03
```

运行测试与编译检查：

```bash
./scripts/test.sh
# 或
python3 -m unittest discover -s tests -v
```

也可以直接启动根目录入口：

```bash
WEIGHT_LAB_DB=data/weight_lab_demo.db WEIGHT_LAB_PORT=8000 python3 app.py
```

## 核心业务规则

### 1. 测量证据

每块实体砝码有稳定编号，例如 `W-01`。测量有同编号 `measurement_no` 和递增 `version`：

- `individual`：`L <= x_asset <= U`
- `difference`：`L <= x_A - x_B <= U`，方向由 `asset_a_id - asset_b_id` 决定
- `sum`：`L <= x_A + x_B <= U`

数值按十进制字符串提交，内部转换为 `Fraction` 精确计算。每个区间被拆成两条线性不等式：

```text
expression <= U
-expression <= -L
```

### 2. 配组签发的可验证条件

一个状态包含若干不同实体；同一状态内重复选择同一 `asset_id` 会被拒绝。

对状态选择集合 `S` 和课题区间 `[Pmin, Pmax]`，求解：

```text
min  Σ x_i
max  Σ x_i      i ∈ S
```

设精确结果为 `[Tmin, Tmax]`。只有：

```text
Tmin >= Pmin 且 Tmax <= Pmax
```

才创建 `combinations` 记录并把状态置为 `issued`。否则不创建配组，HTTP 返回 `422` 和具体原因：

- `total-below-project-minimum`
- `total-above-project-maximum`
- `measurement-conflict`
- `missing-bounds`
- `calibration-not-valid`

如果当前有效测量的可行域总体为空，系统用删除过滤找出不可约冲突不等式，并返回涉及的测量编号、版本和约束文本。

### 3. 多个状态与同班轮换

同一班级、同一课题可以签发多个不同状态；系统不要求状态之间互斥，也不限制不同状态包含重叠砝码。

实际发放按“班级持有实体”登记，而不是把一块砝码永久绑定到某个状态。例如 Class A 一次领取 `W-01/W-02/W-03/W-04` 后：

- `SET-A1` 使用 `W-01/W-02/W-03`
- `SET-A2` 使用 `W-01/W-02/W-04`

这些已在本班手中的实体可以在多个状态间轮换。

### 4. 跨班实体排他

`issue_lines` 中每个实体最多有一条 `returned_at IS NULL` 的开放记录，并有部分唯一索引：

```sql
CREATE UNIQUE INDEX ux_issue_lines_open_asset
ON issue_lines(asset_id) WHERE returned_at IS NULL;
```

登记发放时还会在 `BEGIN IMMEDIATE` 事务中检查当前持有人。若 `W-04` 正由 Class A 未归还，Class B 的发放或重新配组都会得到 `409`，响应列出冲突实体和持有班级。

重新配组的候选池明确为：

- 当前由本班持有且未归还的实体；
- 当前没有任何班级持有的可领取实体。

其他班级持有的实体不会被当作公共可用。

### 5. 发放、归还与审计

- `POST /api/issues`：登记实发批次和实体行。
- `POST /api/returns`：可按批次、发放行 ID、实体编号或 `all_open=true` 归还。
- 发放行保留 `issued_at`、`returned_at` 和归还项关联；归还不删除领用历史。
- `audit_events` 记录班级、课题、资产、测量、签发、评估、发放、归还和校准事件。

### 6. 校准到期、更正与局部停用

校准事件支持：

- `expired`：资产置为 `expired`，并把引用该资产的当前测量标记为 `is_effective=0`；
- `recalled`：同理停用；
- `recalibrated`：资产恢复 `valid`，可附带新测量；
- `corrected`：可附带更正测量；无测量时资产进入 `corrected`，评估闸门会暂停使用该实体的状态。

任何测量注册或校准事件提交后，服务自动重新评估所有未撤销状态：

- 仍满足当前证据、课题区间和校准要求：`status=issued`，可继续；
- 不再保证：`status=suspended`，并写入 `suspension_reason` 和新的 `state_evaluations`；
- 未受影响的状态保持 `issued`。

状态响应同时给出两层可用性：

```json
{
  "continuable": true,
  "physically_ready": true,
  "can_execute_now": true,
  "inventory": {
    "held_by_class": [...],
    "available": [...],
    "held_by_other": [...]
  }
}
```

- `continuable`：当前测量和校准证据能否保证课题量程；
- `physically_ready`：所选实体是否没有被其他班级持有；
- `can_execute_now`：两者同时成立。

### 7. 测量补充与同编号新版替代

- 新证据使用新的 `measurement_no` 注册，即为补充测量。
- 对已存在的 `measurement_no` 再注册时，自动创建下一 `version`，并把此前的当前版本置为 `is_current=0, is_effective=0`，链接 `superseded_by_id`。
- 旧测量行永不删除，可通过版本历史查询。
- 配组签发时的 `basis_snapshot` 固化当时课题区间、所选实体、全部有效测量行和求解结果；后续版本替代或校准变化不会改写该快照。
- `state_evaluations` 追加保存每次重新评估的区间、原因和冲突详情。

## HTTP API

所有请求/响应均为 JSON。错误形状统一为：

```json
{
  "error": {
    "code": "asset-already-issued",
    "message": "砝码存在未归还的实发记录……",
    "details": {}
  }
}
```

### 本地入口一览

| 领域 | 方法与路径 | 说明 |
|---|---|---|
| 健康检查 | `GET /api/health` | 服务与数据库路径 |
| 班级 | `GET/POST /api/classes` | 列出/创建班级 |
| 班级资源 | `GET /api/classes/{id}/available-assets` | 本班重新配组可用池 |
| 班级状态 | `GET /api/classes/{id}/states` | 该班当前状态 |
| 课题 | `GET/POST /api/projects`，`GET /api/projects/{id}` | 课题允许区间 |
| 实体砝码 | `GET/POST /api/assets`，`GET /api/assets/{id}` | 实体编号、校准状态 |
| 测量 | `GET/POST /api/measurements`，`GET /api/measurements/{id}` | 单重/差值/合重 |
| 版本历史 | `GET /api/measurement-nos/{measurement_no}/history` | 同编号全部版本 |
| 校准 | `GET/POST /api/calibration-events` | 到期、重校、更正、召回 |
| 配组 | `GET/POST /api/combinations`，`GET /api/combinations/{id}` | 签发与详情 |
| 评估历史 | `GET /api/combinations/{id}/evaluations` | 每次再评估 |
| 手动重评 | `POST /api/combinations/{id}/reevaluate` | 重算一个状态 |
| 当前状态 | `GET /api/states` | `continuable`、`physical` 查询参数 |
| 试算 | `POST /api/evaluate` | 不签发的量程检查 |
| 推荐组合 | `POST /api/suggestions` | 只在本班持有/可领取池中枚举通过保证的子集 |
| 实发 | `GET/POST /api/issues`，`GET /api/issues/{id}` | 发放批次 |
| 归还 | `GET/POST /api/returns`，`GET /api/returns/{id}` | 归还批次 |
| 审计 | `GET /api/audit-events?limit=100` | 本地操作留痕 |

常用查询参数：

```text
GET /api/states?continuable=true              # 只返回证据可继续状态
GET /api/states?continuable=true&physical=true # 还要求没有外班持有
GET /api/combinations?class_id=CLASS-A&status=suspended
GET /api/measurements?measurement_no=M-W-03
GET /api/measurements?current=true
GET /api/issues?class_id=CLASS-A&active=true
```

### 请求示例

创建课题：

```bash
curl -X POST http://127.0.0.1:8000/api/projects \
  -H 'Content-Type: application/json' \
  -d '{
    "class_id": "CLASS-A",
    "project_id": "PROJ-A1",
    "code": "PROJ-A-298-302",
    "name": "三只 100g 砝码课题",
    "min_mass_g": "298",
    "max_mass_g": "302"
  }'
```

登记单重和联合测量：

```bash
curl -X POST http://127.0.0.1:8000/api/measurements \
  -H 'Content-Type: application/json' \
  -d '{
    "measurement_no": "M-W-01",
    "kind": "individual",
    "asset_id": "W-01",
    "lower_g": "99.0",
    "upper_g": "101.0"
  }'

curl -X POST http://127.0.0.1:8000/api/measurements \
  -H 'Content-Type: application/json' \
  -d '{
    "measurement_no": "M-SUM-W01-W02",
    "kind": "sum",
    "asset_a_id": "W-01",
    "asset_b_id": "W-02",
    "lower_g": "199.0",
    "upper_g": "201.0"
  }'
```

签发配组：

```bash
curl -X POST http://127.0.0.1:8000/api/combinations \
  -H 'Content-Type: application/json' \
  -d '{
    "class_id": "CLASS-A",
    "project_id": "PROJ-A1",
    "asset_ids": ["W-01", "W-02", "W-03"],
    "combination_id": "SET-A1",
    "code": "SET-A1"
  }'
```

登记实发与归还：

```bash
curl -X POST http://127.0.0.1:8000/api/issues \
  -H 'Content-Type: application/json' \
  -d '{
    "class_id": "CLASS-A",
    "asset_ids": ["W-01", "W-02", "W-03", "W-04"],
    "occurred_at": "2026-12-06T09:00:00Z",
    "note": "同班多状态轮换"
  }'

curl -X POST http://127.0.0.1:8000/api/returns \
  -H 'Content-Type: application/json' \
  -d '{
    "class_id": "CLASS-A",
    "asset_ids": ["W-03"],
    "occurred_at": "2026-12-06T10:30:00Z"
  }'
```

校准到期并触发局部停用：

```bash
curl -X POST http://127.0.0.1:8000/api/calibration-events \
  -H 'Content-Type: application/json' \
  -d '{
    "asset_id": "W-03",
    "event_type": "expired",
    "occurred_at": "2026-12-06T10:00:00Z",
    "due_date": "2026-12-05",
    "note": "校准到期"
  }'
```

## 命令行本地入口

```bash
python3 -m weight_lab.cli init --db lab.db
python3 -m weight_lab.cli demo --db data/demo.db
python3 -m weight_lab.cli classes --db data/demo.db
python3 -m weight_lab.cli projects --db data/demo.db --class-id CLASS-A
python3 -m weight_lab.cli assets --db data/demo.db
python3 -m weight_lab.cli measurements --db data/demo.db --measurement-no M-W-03
python3 -m weight_lab.cli measurement-history M-W-03 --db data/demo.db
python3 -m weight_lab.cli combinations --db data/demo.db --class-id CLASS-A
python3 -m weight_lab.cli combo-show SET-A1 --db data/demo.db
python3 -m weight_lab.cli states --db data/demo.db --class-id CLASS-A
python3 -m weight_lab.cli available-assets --db data/demo.db --class-id CLASS-B
python3 -m weight_lab.cli suggest --db data/demo.db --class-id CLASS-A \
  --project-id PROJ-A2 --max-assets 3 --limit 5
python3 -m weight_lab.cli issues --db data/demo.db --active
python3 -m weight_lab.cli returns --db data/demo.db
python3 -m weight_lab.cli audit --db data/demo.db --limit 50
```

写操作也可通过 CLI，例如：

```bash
python3 -m weight_lab.cli combo-create \
  --db lab.db --class-id CLASS-A --project-id PROJ-A1 \
  --assets W-01,W-02,W-03 --id SET-NEW

python3 -m weight_lab.cli issue-register \
  --db lab.db --class-id CLASS-A --assets W-01,W-02

python3 -m weight_lab.cli return-register \
  --db lab.db --class-id CLASS-A --assets W-01
```

## 内置教学例子

`python3 -m weight_lab.cli demo` 会创建两个班级、三个课题、六块砝码和完整证据链，并执行断言。关键数值如下：

1. `W-01/W-02/W-03` 单重均为 `[99,101]g`。仅用单重界限时，三只总重可行范围是 `[297,303]g`，不满足课题 `[298,302]g`，`SET-A1-TRY` 被拒绝。
2. 补充：
   - `M-SUM-W01-W02`：`W-01 + W-02 ∈ [199,201]g`
   - `M-DIFF-W02-W03`：`W-02 - W-03 ∈ [-0.5,0.5]g`

   精确求解后 `W-01+W-02+W-03` 的范围恰好为 `[298,302]g`，`SET-A1` 放行。
3. `SET-A2` 使用 `W-01/W-02/W-04`，其中 `W-04 ∈ [49,51]g`，配合合重测量得到 `[248,252]g`，对应第二个 Class A 课题。
4. Class A 领取 `W-01/W-02/W-03/W-04`，在 `SET-A1` 与 `SET-A2` 间轮换。Class B 领取 `W-05/W-06`；它尝试领取被 A 持有的 `W-04` 时被 `409` 拒绝，随后用 `W-05/W-06` 重新配置并签发 `SET-B2`。
5. `W-03` 校准于 `2026-12-05` 到期；老师登记到期事件后：
   - `SET-A1` 暂停，原因为当前证据不足/校准不可用；
   - `SET-A2`、`SET-B1`、`SET-B2` 不受影响；
   - `SET-B1` 的证据仍成立，但因 `W-04` 被 Class A 持有，`can_execute_now=false`。
6. Class A 归还 `W-03` 后，老师登记同编号 `M-W-03` 第 2 版 `[99.5,100.5]g` 和重校事件。`SET-A1` 恢复，新总重范围为 `[298.5,301.5]g`。
7. `M-W-03` v1 保留为 `is_current=false`，并由 v2 的 `superseded_by_id` 链接；`SET-A1.basis` 仍保存签发时的 v1 和旧差值测量，可通过 `combo-show` 或 `/api/combinations/SET-A1` 查询过去依据。
8. 独立冲突演示使用同一实体的 `[100,101]` 与 `[102,103]` 两条测量，证明总体无解时返回相互冲突的测量且不创建配组。

示例脚本入口：

```bash
python3 examples/seed_demo.py data/weight_lab_demo.db
```

## 代码结构

```text
app.py                  # 根 HTTP 启动入口
weight_lab/
  solver.py             # Fraction 两阶段单纯形、LP 结果与十进制格式化
  evaluation.py         # 测量约束、鲁棒区间、冲突删除过滤
  db.py                 # SQLite schema、连接和事务
  service.py            # 全部业务规则、事务、快照、审计、库存
  api.py                # stdlib HTTP 路由和 JSON 错误处理
  cli.py                # 本地命令行入口
  demo.py               # 可重复教学示例和冲突演示
  __main__.py           # python -m weight_lab
examples/seed_demo.py   # 示例播种脚本
scripts/                # 测试与演示启动脚本
tests/                  # solver、service、HTTP API 测试
```

## 验证

当前测试覆盖：

- 基础上下界、差值、合重和负 RHS 两阶段单纯形；
- 120 组随机二维 LP 与多边形顶点枚举结果一致；
- 单重不足→联合测量放行；
- 同状态重复砝码拒绝；
- 总体测量冲突的来源定位和“不发配组”；
- 跨班发放排他、归还后可用、重新配组资源池；
- 同班多状态轮换；
- 同编号版本链、旧依据快照、校准到期停用与新版恢复；
- HTTP 健康检查、完整 CRUD、发放/归还和 `422/404` 错误形状。

运行：

```bash
python3 -m unittest discover -s tests -v
```
