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

## 跨校借用预约与校际班车流转

在原有配组签发/领还体系之上，新增一套**整数分钟时钟 + 班车网络 + 整组预约**的跨校周转子系统。所有新表随 `LabService` 初始化自动创建，旧数据库重启后即可使用；全部状态落 SQLite，重启后可接着办。

### 8. 时钟、校区与周转登记

- 时钟从 `0` 开始，只能由库管通过 `POST /api/clock/advance` 向前推进（`{"minutes": 5}` 增量或 `{"to_minute": 120}` 绝对分钟）。所有班车、预约、装车、签收、领还事件都以当前时钟分钟为时间戳。
- `GET/POST /api/campuses` 管理校区（`campus_id`、`name`）。
- `POST /api/circulation/register` 由库管把**没有未结领用**（无 `issue_lines.returned_at IS NULL` 记录）的实体一次性登记到起始校区，使其加入跨校周转：
  - 请求：`{"campus_id": "CA", "asset_ids": ["W-01", "W-02"]}`；也接受单个 `asset_id`。
  - 同一实体重复登记同一校区是幂等的（返回 `already_registered`，不重复占位、不重复写位置流水）；改登其他校区返回 `409 circulation-campus-conflict`；存在未结领用返回 `409 asset-has-open-issue`。
- 参加周转的砝码**不能再走** `POST /api/issues`、`POST /api/returns`：命中即 `409 asset-in-cross-circulation`，必须通过预约的装车交接与整组领还流转。未参加周转的砝码原业务完全不变。

### 9. 班车与容量

`POST /api/shuttles` 登记班车：

```json
{
  "shuttle_id": "BUS-01",
  "origin_campus_id": "CA",
  "destination_campus_id": "CB",
  "depart_minute": 10,
  "arrive_minute": 30,
  "capacity": 2
}
```

约束：起讫校区不同；`depart_minute < arrive_minute`；**出发分钟不得早于班车登记时刻**（登记时的当前时钟）；`capacity >= 1`。所有实体（不分配组）共用每趟车容量。

- `GET /api/shuttles`、`GET /api/shuttles/{id}` 返回每趟车的**现行装载安排** `planned_loads`（规划器当前为各选中预约分配的实体-行程腿）、座位占用/剩余、确认后的 `confirmed_loads` 实装清单与 `receipt` 签收记录，以及状态 `planned / departure-minute / departed-unconfirmed / loading-confirmed / signed`。
- `POST /api/shuttles/{id}/confirm-loading`：库管在出发分钟（时钟到达 `depart_minute` 及以后）从现行安排确认**实际装上的在库实体**。默认取当前 `planned_loads` 中此刻确实位于起讫校区（位置流水最后一条为 `registered/signed/returned` 且校区等于起点）的实体；也可用 `{"asset_ids": [...]}` 指定清单（必须来自现行安排）。每趟车只确认一次，重复确认返回 `409 shuttle-already-confirmed`；确认后清单冻结，该班车不再接收新的规划腿。
- `POST /api/shuttles/{id}/sign`（别名 `/sign-receipt`）：目的校区**整车签收**，必须已有装车确认且当前时钟 `>= arrive_minute`，否则分别 `409 loading-not-confirmed` / `409 arrival-not-reached`；每趟一次（重复 `409 shuttle-already-signed`）。签收后每件实装实体的位置流水追加 `signed`，实物落到目的校区。

出发分钟过后仍未确认装车的班车不再可用于新安排；已确认装车但在计划到达分钟（含）之后仍未签收的在途实体，在实际签收前会被规划器视为**阻断**，不能进入任何新计划。

### 10. 跨校预约与接单保住规则

`POST /api/reservations`：

```json
{
  "reservation_id": "RES-01",
  "combination_id": "SET-A1",
  "campus_id": "CB",
  "start_minute": 40,
  "end_minute": 70
}
```

校验：配组存在且**当前仍具备量程资格**（`combinations.status='issued'` 且最新评估 `ok`；校准停用会自动暂停并触发重排）；配组全部实体均已登记周转；`start_minute >= 当前时钟`；`end_minute > start_minute`。

预约生命周期状态：

| 状态 | 含义 |
|---|---|
| `waiting` | 已登记但本轮未被选中（**待调剂**），`wait_reason` 给出原因；不占用任何座位/时段 |
| `confirmed` | 已按接单顺序被保住，等待开始分钟整组实领 |
| `picked_up` | 已在开始分钟整组到齐并实领，使用时段 `[start, end)` 内留在使用校区 |
| `completed` | 已在结束分钟或之后整组实还，砝码留在使用校区 |
| `cancelled` | 未领预约被 `POST /api/reservations/{id}/cancel` 取消 |
| `expired` | 未领且当前时钟越过 `start_minute`（`start < clock`）自动失效 |

**重保算法**（每次实物/班次/时钟/量程资格变化或未领预约取消后，在一个写事务内重算）：

1. 先把过了领用分钟仍未领的预约置为 `expired`；
2. 按 `seq`（接单先后）遍历仍有效（`waiting/confirmed`）的预约；已 `picked_up` 的预约作为不可改的锁定承诺；
3. 对每个候选单，用确定性的时间展开路由 + 容量 CSP 检查「锁定单 + 已选单 + 候选单」是否能同时兑现：每块实体沿整数分钟班车网络找路径（允许等待、分车、中转，同分钟交接满足 `next.depart >= prev.arrive`），同一实体的多个使用时段不得重叠，每条班车腿计一个共享座位，终点到达不晚于 `start_minute`；
4. 能同时兑现已选单才纳入（置 `confirmed` 并写入 `plan_legs`），否则置 `waiting` 并记录原因（`combination-not-qualified` / `asset-blocked` / `usage-overlap` / `no-route` / `capacity-conflict`）；
5. 接新单永远不会挤掉更早的、仍可恢复的旧单；已发生的装车、签收、实领、实还是冻结事实，规划器只改排尚未发生的行程，已确认班车与已实领时段不可被重排。

关键交接操作：

- `POST /api/reservations/{id}/pickup`：仅 `confirmed`、时钟 `>= start_minute`、配组当前仍有量程资格、且**整组每个实体的最新位置都在预约校区**（整组到齐，实体不可替换）时允许；否则 `409 reservation-not-confirmed / pickup-before-start / combination-not-qualified / group-not-arrived`。
- `POST /api/reservations/{id}/return`：仅 `picked_up` 且时钟 `>= end_minute` 可整组实还；重复归还 `409 reservation-already-returned`。同一分钟内先还后领即可完成背靠背接续（示例 RES-B1→RES-B2）。
- `POST /api/reservations/{id}/cancel`：仅未领（`waiting/confirmed`）可取消；取消后立即触发全量重保。
- `POST /api/circulation/replan`：手动触发一次重算。

校准/测量变化会在原有 `reevaluate_all` 之后自动调用重保：配组失格的预约降为 `waiting(combination-not-qualified)`，但**实物位置与已实领事实不变**；恢复资格后旧单按顺序重新被保住。

### 11. 查询接口

- `GET /api/reservations`（可按 `status / combination_id / campus_id / class_id / selected` 过滤）与 `GET /api/reservations/{id}`：预约状态、资格、`routes`（每块实体的计划/历史班车腿）、`plan_legs`、`pickup/return` 交接事实、每块实体当前位置。
- `GET /api/shuttles`、`GET /api/shuttles/{id}`：逐车计划装载、实装清单、签收与容量占用。
- `GET /api/circulation/assets`、`GET /api/circulation/locations`：周转实体登记信息与当前位置视图。
- `GET /api/assets/{asset_id}/location`：单块砝码的位置（`at_campus` / `in_transit` 班次 / `in_use`）、状态提示与完整位置流水 `timeline`；`GET /api/assets` 列表也附带 `in_circulation` 与 `circulation_location`。
- `GET /api/circulation/overview`：时钟、校区、全部班车、全部预约、位置/状态计数的一屏总览。

### 12. 可复跑示例

```bash
# 一键跑完整 HTTP 示例（进程内启动真实 HTTP 服务，跑完输出全部断言）
./scripts/run_cross_campus_demo.sh
# 或直接
python3 examples/cross_campus_http_demo.py --once

# 保留服务以便手工 curl（默认 127.0.0.1:8011，库 data/cross_campus_demo.db）
python3 examples/cross_campus_http_demo.py
# 也可以对接已启动的后端
python3 examples/cross_campus_http_demo.py --base-url http://127.0.0.1:8000 --once
```

示例固定时间线并带断言，演示两个规定情节：

1. **绕过满载直达车**：`BUS-DIRECT`（甲→乙，10→30，容量 2）被更早接单的 `RES-A1`（W4/W5）占满；3 件配组 `SET-TRIO` 的 `RES-A2`（[40,70)）被规划为 `BUS-VIA-CA`（甲→丙 5→15）+ `BUS-CB`（丙→乙 20→28），并完整执行确认装车、签收、整组领还。
2. **未按时签收影响接续**：`BUS-Y1`（丁→丙 100→108）装 W6/W7 后，时钟到 108 而不签收；`RES-B1`（[125,150)）与同配组背靠背的接续单 `RES-B2`（[150,180)）立即变为 `waiting/asset-blocked`，原接续车 `BUS-Y2` 安排撤除；115 分钟补签收后，规划器改排尚未发车的备用车 `BUS-Y3`（120→124），两张旧单恢复 `confirmed` 并在 125/150/180 分钟完成领取、同分钟交接与归还。

对应单元/HTTP 测试见 `tests/test_circulation.py`（15 个用例，覆盖时钟、登记幂等与旧入口隔离、班车校验、容量绕车、晚签收阻断与恢复、过期/取消重排、同实体时段冲突、校准降格与恢复、重启续办、并发重复确认单赢家）。

### 13. 遗失追索：部分归还接回与多校区线索认领

跨校借出的砝码有时只还回一部分，别的校区又可能拾到编号模糊的砝码。在第 8–12 节的预约/班车体系之上新增一套**遗失登记 → 待辨认报告 → 最大匹配强制认领 → 找回入库**子系统，全部新表随 `LabService` 初始化自动创建，旧库的位置流水表会在启动时幂等迁移（扩展 `lost/recovered` 事件种类），重启后继续办理。

#### 13.1 遗失登记（先接回确实归还的实体）

- 只有 `picked_up` 的跨校预约、且当前整数分钟时钟 `>= reservation.end_minute` 时，才能对该预约办理**一次**遗失登记：`POST /api/loss-cases`。
- 请求给出原预约与两组实体：`returned_asset_ids`（库管确实接回的）和 `lost_asset_ids`（遗失的）。两组互不重叠，**并集必须恰好等于原实领清单** `reservation_pickup_items`，且遗失组非空；否则 `400 loss-partition-mismatch`（响应列出 `pickup_asset_ids / overlap / missing / ...`）或 `400 loss-group-empty`。
- 同一预约重复登记返回 `409 loss-case-exists`；已 `completed/cancelled/expired` 或没有实领记录的预约返回 `409 loss-registration-requires-pickup`；未到结束分钟返回 `409 loss-before-end`。
- 登记在一个 `BEGIN IMMEDIATE` 事务内完成：
  - **已归还组**每件写一条 `returned` 位置流水（校区=预约使用/归还校区，分钟=当前时钟，`detail.loss_case_id` 关联），并写入 `loss_case_returned_items`。这些实体立即成为该校区的在库实体，规划器的初始位置取到 `campus`，可被新预约/装车/实领直接使用——与普通整组归还后的周转状态完全一致。
  - **遗失组**每件写一条 `loss_items`（`status=open`，永久保留 `reservation_id`、`class_id`、原校区与遗失单）和一条 `lost` 位置流水。`_initial_state` 对存在未结 `loss_items` 的实体直接返回 `blocked(lost-unresolved)`，因此它不会进入任何 `plan_legs`，不能被装车确认（默认清单按最新流水判定在库，`lost` 不算在库；显式清单又必须来自现行安排）、不能被新预约兑现（订单重保为 `waiting/asset-blocked`），`pickup` 还有 `409 asset-lost-unresolved` 兜底。
  - 预约仍保持 `picked_up` 且原实领记录不动，但 `return_reservation` 检测到遗失单即 `409 reservation-in-loss-processing`——进入遗失处置的预约不再办理普通整组归还；未办遗失登记的预约仍走原流程（既有测试全部不变）。
  - 事务末尾触发一次全量重保：遗失单关联的旧预约不再作为锁定承诺参与规划，于是已归还子集立刻释放、遗失子集继续阻断。
- 遗失单 `loss_cases.status` 为 `open`；当单内最后一件遗失被认领结清时自动置 `closed` 并记录 `closed_at_minute`——“一单中尚有遗失时保持可查，全部找回后显示办结”。

#### 13.2 拾获报告与非空候选

拾获校区为**每件独立保管的待辨认实物**登记一张报告：`POST /api/found-reports`

```json
{
  "report_id": "RPT-CC-01",
  "campus_id": "CC",
  "note": "编号磨花，可能是 WLA 或 WLB",
  "candidates": [
    {"reservation_id": "RES-LOAN", "asset_id": "WLA"},
    {"reservation_id": "RES-LOAN", "asset_id": "WLB"}
  ]
}
```

- 报告编号可自备（缺省自动生成 `RPT-xxxx`）；`campus_id` 必须是已存在校区；`candidates` 非空，每项用 `loss_item_id` 或 `(reservation_id, asset_id)` 标识一笔**仍未结**的遗失。候选指向已结清/不存在的遗失分别返回 `409 candidate-loss-not-open` / `404 not_found`；同一报告内重复候选返回 `400 duplicate-candidate`。
- 每份报告代表一件实物，因此候选是“这件实物可能是哪笔遗失”的互斥身份；不同报告可以共享同一候选（这正是歧义来源）。
- 报告状态：`active`（待辨认，参与匹配）→ `withdrawn`（库管 `POST /api/found-reports/{id}/withdraw` 撤回，可带 `reason`）或 `claimed`（确认认领成功）。撤回只能对 `active` 报告：重复撤回 `409 report-already-withdrawn`，已认领报告 `409 report-already-claimed`（仍可 `GET` 查询，但其已结候选/整份报告不再参与匹配）。

#### 13.3 最大匹配与“每次都同一笔”的强制认领

`GET /api/loss/matching` 在**同一个读视图**里汇总当前所有 `active` 报告及其候选中仍 `open` 的遗失项（已结候选自动剔除），构造二分图（左=报告，右=遗失项，边=候选），用确定性 Kuhn 增广路求最大匹配基数 `K`，然后对每条边 `(报告 r, 遗失 l)` 做删边检验：

```text
max_matching(G − edge(r,l)) == K − 1
```

当且仅当删掉该边后最大匹配少 1，说明**每一个基数为 K 的最大分配都包含这条边**——即该报告在所有“同时匹配最多报告”的分配中都匹配到同一笔遗失。这样的边构成 `forced_claims`，每份至多一条，报告响应里给出 `confirmable` 与 `forced_loss_item_id`。

题设例题的判定结果：

```text
RPT-CC（甲校报告）候选 {A, B}，RPT-CD（乙校报告）候选 {A}
K = 2，唯一满配：RPT-CC → B，RPT-CD → A
```

只有强制结论允许确认。`POST /api/found-reports/{report_id}/confirm-claim`  body 提交预期遗失项（`{"loss_item_id": 12}` 或 `{"reservation_id":"RES-LOAN","asset_id":"WLA"}`），服务端在**同一个 `BEGIN IMMEDIATE` 写事务内**重建当前匹配并重新判定：

- 提交项必须是该报告的当前候选、仍 `open`，且等于强制项；否则 `409 claim-not-determinable`，响应 `details` 带当前 `max_matching_size`、该报告的候选分析与全部 `forced_claims`。**候选不唯一或线索已变化时不写任何状态、不移动任何实体**（事务回滚）。
- 判定通过才：把 `loss_items` 置 `recovered`（记录报告、拾获/入库校区、当前分钟）；把报告置 `claimed` 并记录 `claimed_loss_item_id`；为该实体追加一条 `recovered` 位置流水，`campus_id = 拾获报告校区`、`minute = 当前时钟`——**按当前分钟把已找回实体放回拾获校区的周转库存**，随后触发全量重保，该实体即可在新校区被规划/装车/领用。
- 若该遗失单全部项已找回，遗失单置 `closed`。响应同时返回 `report`、`claim`、最新 `loss_case`、`matching` 与重保摘要。
- 重复确认同一报告得到 `409 report-already-claimed`；并发的重复确认在写锁上串行，只有一个赢家，`recovered` 流水与入库恰好一次（有部分唯一索引 `ux_loss_items_open_asset` 兜底“同一实体至多一笔 open 遗失”）。
- **同一实体以后在新预约中再次遗失**会产生新的 `loss_items` 行（旧行已是 `recovered`，部分唯一索引允许）；旧报告是 `claimed` 状态、其候选指向旧遗失项，不能用于认领新的一单（返回 `report-already-claimed`），新遗失需要新报告与新一轮匹配。

所有写操作（报告登记/撤回/认领、遗失登记）与既有装车确认、整车签收、预约领还、时钟推进、重保都走同一套 SQLite 写事务与 `busy_timeout`，并发请求的结果等价于某个串行办理顺序；重复请求不会重复归还或重复入库。状态全部落库，进程重启后 `LabService` 重新初始化即可继续（`tests/test_loss.py` 含中途重启与并发用例，示例脚本也在情节中真实重启一次 HTTP 服务）。

#### 13.4 遗失追索查询入口

| 方法与路径 | 说明 |
|---|---|
| `POST /api/loss-cases` | 对已实领且到结束分钟的预约登记一次遗失（归还组+遗失组精确覆盖实领清单） |
| `GET /api/loss-cases` | 遗失单列表，可按 `status=open\|closed`、`reservation_id`、`campus_id`、`class_id` 过滤 |
| `GET /api/loss-cases/{id}` | 遗失单详情：两组实体、每件遗失项状态与找回去向、未结/已找回计数 |
| `GET /api/loss-items` | 遗失项明细；`?status=open\|recovered`、`?open=true`、`?reservation_id=`、`?asset_id=` |
| `GET /api/loss/matching` | 当前全部报告的最大匹配分析与 `forced_claims`（库管可确认的认领） |
| `GET /api/loss/overview` | 时钟、遗失单/遗失项/报告计数 + 匹配分析一屏总览 |
| `POST /api/found-reports` | 拾获校区为一件待辨认实物登记报告与非空候选 |
| `GET /api/found-reports` | 报告列表（`status`、`campus_id` 过滤），候选带 `valid/forced` 与报告 `confirmable` |
| `GET /api/found-reports/{id}` | 报告详情（含认领结果 `claim`） |
| `POST /api/found-reports/{id}/withdraw`（别名 `/cancel`） | 撤回待辨认报告 |
| `POST /api/found-reports/{id}/confirm-claim`（别名 `/claim`、`/confirm`） | 提交预期遗失项，按当时线索重新判定并结清认领、找回入库 |

实体位置查询 `GET /api/assets/{asset_id}/location` 的流水新增 `lost`（视图 `kind=lost`，`status_hint=declared-lost-unresolved`，附 `loss_case_id/loss_item_id`）与 `recovered`（视图仍为 `at_campus`，`status_hint=recovered-to-circulation`，校区即找回入库校区）两种事件。

#### 13.5 可复跑示例

```bash
# 一键跑完整遗失追索 HTTP 示例（进程内真实 HTTP 服务，跑完输出全部断言；默认 8012）
./scripts/run_loss_tracing_demo.sh
# 或直接
python3 examples/loss_tracing_http_demo.py --once

# 保留服务手工 curl（库 data/loss_tracing_demo.db，端口 8012）
python3 examples/loss_tracing_http_demo.py
# 对接已启动的后端
python3 examples/loss_tracing_http_demo.py --base-url http://127.0.0.1:8000 --once
```

示例固定时间线并带断言，完整演示：

1. **同单已归还实体继续周转**：`RES-LOAN`（WLA/WLB/WLC，甲→乙班车送达，[30,60) 实领）在分钟 60 登记遗失，WLC 归入已归还组留在乙校区；它先被 `RES-REUSE-1`（[70,95) 同校区）领用归还，再搭 `BUS-BACK`（乙→甲 105→115）被 `RES-REUSE-2`（甲 [125,145)）领用并在 145 归还，最终回到甲总库库存；同单 WLA/WLB 使含该配组的 `RES-BLOCK` 变为 `waiting/asset-blocked`。
2. **两校区线索共同确定归还地点**：分钟 150 丙校 `RPT-CC-01` 候选 {WLA, WLB}，单独存在时确认 WLA 被拒；分钟 152 丁校 `RPT-CD-01` 仅候选 WLA；匹配给出强制分配（丁→WLA、丙→WLB）；脚本在分钟 152 后**重启服务**验证持久化，随后在 155 分别确认：WLA 入丁校区、WLB 入丙校区，遗失单办结，并校验重复确认只产生一条入库流水。

对应测试见 `tests/test_loss.py`（14 个用例：分组校验与流水、归还实体周转与遗失阻断、背靠背订单降级、A/B 强制匹配引擎、撤回与已认领不可撤、候选必须未结、再次遗失旧报告失效、5 线程并发认领/重复登记单赢家、重启续办、HTTP 全流程与错误形状）。

### 14. 担保账户与跨校预约担保（额度账目、联合重保、逐件锁定与释放）

各校愿意拿出有限额度为外借砝码担保，也需要随时查清哪些额度还被未归还砝码占用。在第 8–13 节的周转/遗失体系之上新增一套**非负整数额度账户 + 逐件担保请求 + 联合额度 CSP + 实领锁定/逐笔释放**子系统，全部新表随 `LabService` 初始化自动创建，旧库重启即可使用。担保是独立于班车时段的** standing credit line**：同一账户的占用跨所有预约时段累加，即使各预约的使用时段互不重叠。

#### 14.1 担保账户与额度调整

库管用 HTTP 开设账户并调整额度（额度为非负整数，`account_id` 可自备，缺省自动生成 `GA-xxxx`）：

```bash
curl -X POST http://127.0.0.1:8000/api/guarantee-accounts \
  -H 'Content-Type: application/json' \
  -d '{"account_id":"GA-SOLO","name":"甲校专属担保线","quota":12}'

curl -X POST http://127.0.0.1:8000/api/guarantee-accounts/GA-SOLO/quota \
  -H 'Content-Type: application/json' -d '{"quota":9}'
```

账户账目（`GET /api/guarantee-accounts` 列表与 `GET /api/guarantee-accounts/{id}` 详情）给出：

- `quota`：总额度；
- `locked_used`：该账户**未释放的实领担保**（分配行 `phase='locked'` 且未转 `released` 的金额合计），即被尚未完成释放的实领逐件占用的数；
- `committed_used`：**仍承诺但未实领**的担保（`phase='planned'` 的金额合计，只属于当前 `confirmed` 的担保预约）；
- `used_total = locked_used + committed_used`，`available_quota = quota - used_total`；
- `locked_details`：未释放实领明细，逐行给出 `reservation_id / asset_id / amount / locked_at_minute / 预约状态与时段 / 砝码标签`；
- `committed_details`：当前承诺（未实领、可重配）的逐件来源明细；
- 详情另含 `released_details`（释放历史：金额、`release_reason`、`released_at_minute`、`release_ref`）与 `allowed_requests`（哪些预约件允许该账户出资）。

额度规则：

- 任何时刻每个账户都满足 `locked_used + committed_used <= quota`，与预约时段是否重叠无关。承诺成立时系统已用联合分配证明足额；后续每次重排在同一写事务内重建未领承诺。
- **调低额度的下限是 `locked_used`（未释放的实领担保）**：`new_quota < locked_used` 返回 `409 guarantee-quota-below-locked`，响应 `details` 带 `requested_quota / locked_used / minimum_quota`，额度不变、不触发重排。遗失中未找回的砝码其担保仍属未释放实领，因此这条底线天然保护“已实领且未释放”的占用。
- 其他额度变更（调高、设为等于底线、任意成功调整）都在**同一个 `BEGIN IMMEDIATE` 事务**内更新账户并立即调用全量重保：若新额度不足以保住当前接单顺序上的全部未领担保，靠后的担保预约按顺序降为 `waiting(guarantee-capacity-conflict)` 并撤除其 `planned` 份额；额度恢复后旧单按序重新被保住。

#### 14.2 担保预约请求与“实物 + 担保”联合接单

`POST /api/reservations` 在原有字段之外可选携带 `guarantees`；**不带该字段（或为 `null`）的预约完全走原流程**，不产生任何担保行，既有测试与示例不变。携带时必须对配组内**每件砝码各提交一条**（不多不少、不重复、必须属于配组），每条给出正整数 `amount`（≥1，拒绝负数/小数/布尔）与非空 `account_ids`（必须全部是已存在账户）：

```json
{
  "reservation_id": "RES-GUAR",
  "combination_id": "SET-G3",
  "campus_id": "CB",
  "start_minute": 40,
  "end_minute": 80,
  "guarantees": [
    {"asset_id": "WG01", "amount": 3, "account_ids": ["GA-SOLO"]},
    {"asset_id": "WG02", "amount": 4, "account_ids": ["GA-SOLO"]},
    {"asset_id": "WG03", "amount": 5, "account_ids": ["GA-SOLO", "GA-SHARED"]}
  ]
}
```

- 同一件砝码的额度**可由多个账户分担**：规划器把每件的需求拆成若干正整数份额，物化成为 `guarantee_allocations` 中不同 `account_id` 的行（零流不建行，每行 `amount > 0`，并有 `UNIQUE(reservation_id, asset_id, account_id)` 兜底）。
- 请求校验失败分别返回 `400 guarantee-request-invalid / guarantee-amount-invalid / guarantee-coverage-mismatch / guarantee-duplicate-item / guarantee-accounts-required / guarantee-asset-not-in-combination`；引用不存在的账户在预约写事务内抛 `404 not_found` 并整体回滚，不会留下半成品预约。

重保算法在第 10 节接单顺序贪心循环中加入担保维度：

1. 先按原规则把越过开始分钟的未领单置 `expired`；
2. 按 `seq` 遍历 `waiting/confirmed` 预约，`picked_up` 单仍是不可改的锁定承诺（其实物任务与 `locked` 担保都冻结）；
3. 对候选单先跑既有时间展开路由 + 班车容量 CSP（锁定单 + 已选单 + 候选单同时可周转）；实物不可行时仍记原原因（`combination-not-qualified / asset-blocked / usage-overlap / no-route / capacity-conflict`）；
4. 实物可行且该单是担保单时，对**所有已选中的担保单 + 候选单**运行确定性整数担保流：网络 `源 → 每件需求节点（容量=所需正整数）→ 允许账户节点（容量=该件需求）→ 账户汇点（容量=quota − 该账户未释放实领）`，用自带 Dinic 最大流判定；最大流等于全部需求才允许承诺，并把净流抽取为确定性的 `planned` 份额；
5. 担保不可行则候选降为 `waiting`，`wait_reason=guarantee-capacity-conflict`，`decision.guarantee` 带 `required_total / max_allocatable / shortfall / account_residual` 诊断；
6. 每轮重排先删除全部 `phase='planned'` 行再按最终联合分配重建——**未实领的担保来源始终允许重配**；没有承诺（waiting/expired/cancelled/失格）的预约不写计划腿、不写计划份额，因此不占班车座位也不占额度。

联合求解是全局的而非逐单贪心：早先灵活单的 `planned` 份额可以在同一次重排中整体挪到其他账户，从而给后来“只能找单个账户出资”的订单腾出唯一账户。可复跑样例正是这一形状（见 14.6）。

#### 14.3 实领锁定、不得换账与逐笔释放

担保分配行生命周期为 `planned → locked → released`，所有状态迁移与实物交接在同一写事务内生效：

- **整组实领 `POST /api/reservations/{id}/pickup`**：在既有全部实物/资格/到齐校验通过后，`lock_reservation_guarantees` 校验该预约每件的 `planned` 份额之和恰好等于请求额度、且转换后各账户 `locked + 新增 ≤ quota`，然后把这些行**原地**置为 `locked` 并写 `locked_at_minute`，逐件锁定实际担保来源与各自占用数；响应新增 `guarantee_lock`（每件 sources 与各账户占用），预约查询的 `guarantee.items[].state` 变为 `locked`。此后任何重排、时钟推进、额度调高都不会改动这些行（没有换账入口，唯一约束与条件更新保证）。实领触发的重排把新锁定额计入固定账本，其他仍承诺预约的担保在同一容量账下继续被保住（它们的份额是同一可行流的子集）。
- **普通整组实还 `POST /api/reservations/{id}/return`**：与归还流水/预约 `completed` 同事务把该预约全部 `locked` 行置 `released`，`release_reason='whole-return'`、`released_at_minute=当前时钟`，整组担保一次性释放；重复归还仍由 `reservation-already-returned` 拦截，条件更新保证不会重复释放。
- **遗失登记 `POST /api/loss-cases`**：沿用第 13 节的分组校验与流水；担保侧只释放**已交回组**每件对应的锁定行，`release_reason='loss-returned'`、`release_ref=loss_case_id`；**遗失组的锁定份额原样保留**，继续占用原账户额度。响应与遗失单详情带 `guarantee_release`。
- **确认找回 `POST /api/found-reports/{id}/confirm-claim`**：只有强制匹配判定通过、遗失项置 `recovered` 并写入 `recovered` 位置流水的同一事务内，才释放该件的锁定行，`release_reason='loss-recovered'`；分配行的 `account_id` 始终是该次实领锁定的**原担保账户**，因此额度精确回到原账户（即使其间额度被调整过——额度下调底线保证它从未低于这笔锁定）。
- **以下事件一律不解除实领占用**：时钟到达/越过计划结束分钟但没有真实交接；校准 `expired/recalled/corrected` 导致配组暂停与重排（未领承诺会因 `combination-not-qualified` 撤销其 `planned` 份额，但 `picked_up` 单的 `locked` 不动）；登记/撤回拾获报告、甚至提交错误的认领（`claim-not-determinable` 事务回滚）。只有上述四种真实交接/结清路径会释放对应锁定。

#### 14.4 并发、重复办理与重启

- 所有担保写操作（开户/调额、担保下单、实领锁定、整组归还释放、遗失部分释放、认领找回释放）与既有交接/重排一样走 `Database.transaction()` 的 `BEGIN IMMEDIATE` + `busy_timeout=30000`；并发请求等价于某个串行顺序。
- 额度下调的底线检查与实领锁定都在写锁内读数并条件更新；`guarantee_allocations` 的唯一约束与 `UPDATE ... WHERE phase='locked'` 保证并发下不会重复占用或释放（`tests/test_guarantee.py` 含 2 线程“实领 vs 调额”竞态与 5 线程重复归还单赢家用例）。
- 全部账目可由分配行重算，服务重启后 `LabService` 重新初始化即继续；新表 `CREATE TABLE IF NOT EXISTS` 使旧库直接升级（已验证删掉新表的旧库重开后自动重建、旧数据保留）。

#### 14.5 担保查询入口

| 方法与路径 | 说明 |
|---|---|
| `POST /api/guarantee-accounts` | 开设担保账户（`account_id` 可缺省、`name`、非负整数 `quota`/`initial_quota`、`note`） |
| `GET /api/guarantee-accounts` | 全部账户账目：总额度、`locked_used/committed_used/used_total/available_quota` 与未释放实领/承诺明细 |
| `GET /api/guarantee-accounts/{id}` | 单账户完整账目，另含 `released_details` 释放历史与 `allowed_requests` |
| `POST /api/guarantee-accounts/{id}/quota`（别名 `/adjust-quota`；POST 账户资源本体也可调额） | 调整非负整数额度；低于未释放实领返回 `409 guarantee-quota-below-locked`；成功后同事务重排，响应带 `previous_quota` 与 `replan` |
| `GET /api/guarantee-allocations`（别名 `/api/guarantee/allocations`） | 全部担保份额流水，可按 `account_id / reservation_id / asset_id / phase=planned\|locked\|released` 过滤 |
| `GET /api/guarantee/overview` | 账户数、总额度/锁定/承诺/可用合计、担保预约与请求件数、各阶段行数与金额 |
| `GET /api/reservations[/{id}]` | 每个担保预约新增 `guarantee`：`commitment_state`（`waiting/committed/locked/released/void`）、`total_required_amount/active_guarantee_amount` 与逐件 `required_amount/allowed_account_ids/state/allocated_amount/released_amount/allocations`（含账户、金额、阶段、锁定/释放分钟与原因） |

错误形状沿用统一 `{"error": {"code", "message", "details"}}`。

#### 14.6 可复跑业务样例：单账户独资产预约获承诺 + 部分交回账目核对

```bash
# 一键跑完整担保 HTTP 示例（进程内真实 HTTP 服务，跑完输出全部断言；默认 8013）
./scripts/run_guarantee_demo.sh
# 或直接
python3 examples/guarantee_http_demo.py --once
# 保留服务手工 curl（库 data/guarantee_demo.db，端口 8013）
python3 examples/guarantee_http_demo.py
# 对接已启动的后端
python3 examples/guarantee_http_demo.py --base-url http://127.0.0.1:8000 --once
```

示例固定时间线并带断言，包含题目要求的两个规定情节及完整生命周期：

1. **只能找单个账户出资的预约也获得承诺**：账户 `GA-SOLO`（额度 12）与 `GA-SHARED`（额度 12）。早先接单的 `RES-FLEX`（配组 `SET-G2`=WG04/WG05，每件需 6，允许两账户）与后接单的 `RES-GUAR`（配组 `SET-G3`=WG01/WG02/WG03，需 3/4/5，每件只允许 `GA-SOLO`）在时钟 0 下单；联合担保流把未实领的 `RES-FLEX` 整体重配到 `GA-SHARED=12`，`RES-GUAR` 由 `GA-SOLO` 精确出资 3+4+5=12，两单同时 `confirmed`；账目显示 `GA-SOLO.committed_used=12` 且明细全部属于 `RES-GUAR`。
2. **部分交回后的账目核对**：班车 `BUS-G`（甲→乙 10→30，容量 5）一次性送齐 5 件；分钟 35/40 两单先后整组实领并逐件锁定（`RES-FLEX→GA-SHARED 12`，`RES-GUAR→GA-SOLO 12`）；分钟 60 `RES-FLEX` 普通整组实还释放 `GA-SHARED`；分钟 80 对 `RES-GUAR` 办遗失登记，WG01 已交回（释放 3，`loss-returned`），WG02/WG03 遗失（继续锁定 4+5）。此时 `GET /api/guarantee-accounts/GA-SOLO` 断言 `quota=12 / locked_used=9 / available_quota=3`，`locked_details` 恰为 WG02=4、WG03=5，`released_details` 含 WG01=3@80。
3. 随后断言：到结束分钟本身不释放（登记前 locked=12）；WG02 校准到期不释放（仍 9）；额度调到 8 被 `guarantee-quota-below-locked` 拒绝、调到底线 9 成功；脚本在分钟 80 后**真实重启一次 HTTP 服务**验证账目与锁定持久；分钟 90 丙校歧义报告 `RPT-G-CC`（候选 WG02/WG03）不能强制确认且不释放，乙校 `RPT-G-CB`（仅 WG02）加入后形成强制分配（`RPT-G-CB→WG02`、`RPT-G-CC→WG03`），分别确认找回后 WG02 的 4、WG03 的 5 以 `loss-recovered` 释放回原账户 `GA-SOLO`，遗失单办结，最终该账户 `locked_used=0、quota=9、available=9`，三笔释放原因/金额/原账户完整可查。

对应测试见 `tests/test_guarantee.py`（19 个用例：账户校验与额度底线、调额即重排的顺序降级/恢复、担保不足零占用、请求覆盖与账户校验、分摊流与全局重配救单、实物不可行优先、实领锁定不可换账、实领保住其他承诺、校准降格释放未领额度、整组归还单次释放、部分交回+线索/校准/结束分钟不释放+强制认领找回回原账、重启续办、实领/调额竞态与 5 线程重复归还单赢家、求解器单元、HTTP 端到端错误形状）。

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
| 实发 | `GET/POST /api/issues`，`GET /api/issues/{id}` | 发放批次（周转实体被拒绝） |
| 归还 | `GET/POST /api/returns`，`GET /api/returns/{id}` | 归还批次（周转实体被拒绝） |
| 审计 | `GET /api/audit-events?limit=100` | 本地操作留痕 |
| 分钟时钟 | `GET /api/clock`，`POST /api/clock/advance`（或 `/api/clock`、`/api/clock/tick`） | 库管向前推进的整数分钟时钟 |
| 校区 | `GET/POST /api/campuses`，`GET /api/campuses/{id}` | 流转校区 |
| 周转登记 | `POST /api/circulation/register`，`GET /api/circulation/assets` | 无未结领用实体一次性登记起始校区 |
| 位置总览 | `GET /api/circulation/locations`，`GET /api/circulation/overview`，`GET /api/assets/{id}/location` | 校区/在途班次/使用中位置与流水 |
| 班车 | `GET/POST /api/shuttles`，`GET /api/shuttles/{id}` | 编号、起讫校区、分钟时刻、容量与逐车安排 |
| 装车确认 | `POST /api/shuttles/{id}/confirm-loading` | 出发分钟确认一次实装在库清单 |
| 整车签收 | `POST /api/shuttles/{id}/sign`（`/sign-receipt`） | 不早于计划到达的目的校区签收 |
| 跨校预约 | `GET/POST /api/reservations`，`GET /api/reservations/{id}` | 已签发配组的校区实验时段与重保状态 |
| 预约交接 | `POST /api/reservations/{id}/cancel\|pickup\|return` | 取消/开始分钟整组实领/结束后整组实还（已办遗失登记的预约禁止整组归还） |
| 手动重排 | `POST /api/circulation/replan` | 按接单顺序重新保住整单 |
| 遗失登记 | `POST /api/loss-cases`，`GET /api/loss-cases[/{id}]` | 已实领预约的归还组+遗失组精确覆盖实领清单，一次登记 |
| 遗失未结项 | `GET /api/loss-items?status=open`（可按预约/实体过滤） | 每件遗失保留原预约与领用班级，结清前阻断周转 |
| 线索匹配 | `GET /api/loss/matching`，`GET /api/loss/overview` | 全部报告的最大匹配与“每次同一笔”的强制认领 |
| 拾获报告 | `GET/POST /api/found-reports`，`GET /api/found-reports/{id}` | 每件待辨认实物一张报告 + 非空候选 |
| 报告撤回/认领 | `POST /api/found-reports/{id}/withdraw`、`/confirm-claim`（别名 `/cancel`、`/claim`） | 撤回线索；按当时匹配重新判定后结清遗失并把实体入拾获校区库存 |
| 担保账户 | `GET/POST /api/guarantee-accounts`，`GET /api/guarantee-accounts/{id}` | 开设非负整数额度账户；账目含总额度、未释放实领明细、承诺未领与可用额度、释放历史 |
| 额度调整 | `POST /api/guarantee-accounts/{id}/quota`（别名 `/adjust-quota`） | 调整非负整数额度；低于未释放实领返回 `409 guarantee-quota-below-locked`；成功即同事务重排 |
| 担保流水/总览 | `GET /api/guarantee-allocations[?account_id=&reservation_id=&asset_id=&phase=]`、`GET /api/guarantee/overview` | 逐笔 `planned/locked/released` 担保份额与账户额度总览 |
| 担保预约 | `POST /api/reservations` 携带 `guarantees`（逐件正整数额度 + 允许账户，可多账户分担）；`GET /api/reservations[/{id}]` 的 `guarantee` 块 | 承诺需实物周转与联合担保同时可行；实领逐件锁定来源，归还/遗失交回/找回按规则逐笔释放 |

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
  errors.py             # ServiceError / NotFoundError / ConflictError
  db.py                 # SQLite schema、连接和事务（含跨校周转、遗失追索、担保账户全部表）
  planner.py            # 时间展开路由枚举 + 共享容量 CSP + 接单顺序贪心判定
  circulation.py        # CirculationMixin：时钟/校区/登记/班车/预约/领还/重保/位置（含担保联合判定钩子）
  guarantee.py          # GuaranteeMixin：担保账户/额度账目、整数最大流分配、实领锁定与逐笔释放
  loss.py               # LossMixin：遗失单/遗失项/拾获报告/最大匹配强制认领/找回入库（含担保释放钩子）
  service.py            # 全部原有业务规则、事务、快照、审计、库存（组合 Guarantee/Loss/Circulation Mixin）
  api.py                # stdlib HTTP 路由和 JSON 错误处理
  cli.py                # 本地命令行入口
  demo.py               # 可重复教学示例和冲突演示
  __main__.py           # python -m weight_lab
examples/seed_demo.py   # 原教学示例播种脚本
examples/cross_campus_http_demo.py  # 跨校班车绕车 + 晚签收接续的可复跑 HTTP 示例
examples/loss_tracing_http_demo.py  # 遗失部分归还继续周转 + 两校线索强制认领的可复跑 HTTP 示例
examples/guarantee_http_demo.py     # 单账户独资产预约获承诺 + 部分交回账目核对 + 找回回账的可复跑 HTTP 示例
scripts/                # 测试与演示启动脚本（含 run_cross_campus_demo.sh、run_loss_tracing_demo.sh、run_guarantee_demo.sh）
tests/                  # solver、service、HTTP API、跨校周转、遗失追索与担保额度测试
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

跨校周转测试（`tests/test_circulation.py`，15 个用例）额外覆盖：

- 时钟单调推进、校区与一次性周转登记的幂等/冲突/未结领用闸门；
- 周转实体被原发放/归还入口拒绝；
- 班车时刻与容量校验、装车确认与整车签收的时刻/一次性闸门；
- 容量 2 直达车被早单占满时，3 件整组经中转绕路的完整装车-签收-领还链；
- 到点未签收使接续预约变为 `待调剂(asset-blocked)`，补签收后改排备用班车并恢复旧单；
- 取消早单释放容量、同实体重叠时段冲突、越过领用分钟自动失效；
- 校准停用降格预约且不改实物位置，恢复资格后旧单重新保住并可实领；
- 重启后续办、5 线程并发重复确认只有一个赢家、新 HTTP 路由端到端流程。

遗失追索测试（`tests/test_loss.py`，14 个用例）额外覆盖：

- 遗失分组校验（空遗失组、缺件、重叠、非实领实体）、一次登记闸门、重复登记 409、普通整组归还被 `reservation-in-loss-processing` 拒绝、原实领记录不变；
- 已归还实体在归还校区立即被新预约领用/归还并可再搭班车回原校区，未结遗失物阻断新预约兑现并使同配组背靠背旧单降级；
- 最大匹配强制判定引擎（A/B 例题、单报告歧义、共享候选竞争）与 HTTP 端到端认领；
- 歧义/错配确认不改归属位置、确认成功才结清并按当前分钟入拾获校区库存、重复确认单赢家与单条 recovered 流水、遗失单全部找回后办结；
- 报告撤回后退出匹配且不可确认、已认领报告不可撤回、候选必须指向未结遗失；
- 同一实体再次遗失生成新遗失项，旧已认领报告不能认领新单；
- 5 线程并发认领/并发遗失登记各只有一个赢家；中途重启后匹配与办理可继续；旧版数据库位置流水表的幂等迁移。

担保额度测试（`tests/test_guarantee.py`，19 个用例）额外覆盖：

- 账户开设/列表/详情与非负整数校验、重复编号 409、未知账户 404；调额下限只认未释放实领（低于即 `guarantee-quota-below-locked` 且额度不变），成功调额同事务重排并按接单顺序降级/恢复；
- 担保请求逐件精确覆盖配组、正整数与允许账户校验、未知账户整单回滚；普通预约无 `guarantee` 块且不产生任何分配行；
- 担保不足时预约 `waiting/guarantee-capacity-conflict`、不占额度也不写计划腿；多账户分摊流的确定性拆分，以及“早先灵活单被全局重配到共享账户、后来单账户独资产预约仍获承诺”的救单形状；实物容量不可行优先于担保判定；
- 实领逐件锁定来源/金额且之后重排、时钟、调额均不能换账；实领锁住早单后仍保住其他承诺单的份额；校准停用把未领担保单降格并回收 `planned` 额度、恢复后重新保住；
- 普通整组归还一次性释放且重复归还不二次释放；遗失登记只释放已交回件、结束分钟/校准/拾获线索/错配认领均不释放；强制认领找回才按原账户逐笔释放；
- 重启后账目与锁定续办；2 线程实领/调额竞态的两种串行结果都满足 `locked+committed<=quota`，5 线程重复归还只有一个赢家且担保只释放一次；求解器单元与 HTTP 端到端（含错误形状与账目核对）。

运行：

```bash
./scripts/test.sh
python3 -m unittest discover -s tests -v
python3 examples/cross_campus_http_demo.py --once   # 跨校周转可复跑示例（带断言）
python3 examples/loss_tracing_http_demo.py --once   # 遗失追索可复跑示例（带断言，含中途重启）
./scripts/run_loss_tracing_demo.sh                  # 同上的脚本入口（默认 8012 / data/loss_tracing_demo.db）
python3 examples/guarantee_http_demo.py --once      # 担保账户/担保预约可复跑示例（带断言，含重启）
./scripts/run_guarantee_demo.sh                      # 同上的脚本入口（默认 8013 / data/guarantee_demo.db）
```
