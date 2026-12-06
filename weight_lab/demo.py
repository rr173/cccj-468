"""Reproducible end-to-end teaching example.

Run with:
    python -m weight_lab.cli demo --db data/weight_lab_demo.db

The scenario intentionally has four phases:

1. Individual bounds alone make SET-A1 range [297, 303] g, while the project
   requires [298, 302] g, so issuance is rejected.
2. Joint sum/difference measurements tighten the same three weights to
   [298, 302] g and SET-A1 is signed.
3. Class A receives four physical weights and rotates them across SET-A1 and
   SET-A2.  Class B is blocked from taking W-04; it reconfigures SET-B2 using
   W-05/W-06 and receives those.
4. W-03 calibration expires.  SET-A1 is suspended and its affected evidence is
   deactivated; SET-A2 and Class B states remain continuable.  A new M-W03
   version after recalibration restores SET-A1; the old version and original
   basis remain queryable.
"""

from __future__ import annotations

import tempfile
from pathlib import Path
from typing import Any

from .service import LabService, ServiceError


def _step(number: int, title: str) -> None:
    print(f"\n{'=' * 78}\n步骤 {number}: {title}\n{'=' * 78}")


def _show(title: str, value: Any) -> None:
    print(f"\n{title}:")
    if isinstance(value, (dict, list)):
        import json

        print(json.dumps(value, ensure_ascii=False, indent=2, default=str))
    else:
        print(value)


def seed_demo(db_path: str = "data/weight_lab_demo.db", *, reset: bool = True) -> LabService:
    path = Path(db_path)
    if reset:
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(path) + suffix).unlink()
            except FileNotFoundError:
                pass
    path.parent.mkdir(parents=True, exist_ok=True)
    service = LabService(str(path))

    _step(1, "建立两个共用砝码的班级和课题")
    service.create_class("CLASS-A", "第一职业学校·电工配重班")
    service.create_class("CLASS-B", "第二职业学校·力学计量班")
    service.create_project(
        "CLASS-A",
        "倾角课题：三只 100g 砝码总重须在 298–302g",
        "298",
        "302",
        project_id="PROJ-A1",
        code="PROJ-A-298-302",
        description="学生需要验证课题量程；边界值 298g/302g 均允许。",
    )
    service.create_project(
        "CLASS-A",
        "轮换课题：两只 100g 加一只 50g 总重须在 248–252g",
        "248",
        "252",
        project_id="PROJ-A2",
        code="PROJ-A-248-252",
        description="与 SET-A2 对应；复用同班已领取的 W-01/W-02 并轮换 W-04。",
    )
    service.create_project(
        "CLASS-B",
        "力学课题：两只 50g 砝码总重须在 99–101g",
        "99",
        "101",
        project_id="PROJ-B1",
        code="PROJ-B-99-101",
        description="多个配重状态可共用同一课题区间。",
    )

    assets = [
        ("W-01", "100g 实体砝码 01", "100", "2027-12-06"),
        ("W-02", "100g 实体砝码 02", "100", "2027-12-06"),
        ("W-03", "100g 实体砝码 03", "100", "2026-12-05"),
        ("W-04", "50g 实体砝码 04", "50", "2027-12-06"),
        ("W-05", "50g 实体砝码 05", "50", "2027-12-06"),
        ("W-06", "50g 实体砝码 06", "50", "2027-12-06"),
    ]
    for asset_id, label, nominal, due in assets:
        service.register_asset(
            asset_id, label=label, nominal_mass_g=nominal, calibration_due_date=due
        )
    print("已登记 6 块实体砝码；W-03 的校准到期日为 2026-12-05。")

    _step(2, "先只登记每块砝码的单重界限")
    for asset_id in ("W-01", "W-02", "W-03"):
        service.register_measurement(
            {
                "measurement_no": f"M-{asset_id}",
                "kind": "individual",
                "asset_id": asset_id,
                "lower_g": "99.0",
                "upper_g": "101.0",
                "observed_at": "2026-11-20T09:00:00Z",
                "note": "实验室单块质量上下界（演示）",
            }
        )
    print("W-01/W-02/W-03 的单重均为 [99.0, 101.0]g。")

    rejected: ServiceError | None = None
    try:
        service.create_combination(
            "CLASS-A", "PROJ-A1", ["W-01", "W-02", "W-03"],
            combination_id="SET-A1-TRY", code="SET-A1-TRY",
        )
    except ServiceError as exc:
        rejected = exc
    assert rejected is not None and rejected.status == 422
    print("尝试签发 SET-A1（仅单重证据）被拒绝：")
    print(f"  code={rejected.code}")
    print(f"  可行总重区间=[{rejected.details['min_total_g']}, {rejected.details['max_total_g']}]g")
    print(f"  课题区间=[298,302]g；原因={rejected.message}")
    assert rejected.details["min_total_g"] == "297"
    assert rejected.details["max_total_g"] == "303"

    _step(3, "补充同组联合测量：合重与差值")
    service.register_measurement(
        {
            "measurement_no": "M-SUM-W01-W02",
            "kind": "sum",
            "asset_a_id": "W-01",
            "asset_b_id": "W-02",
            "lower_g": "199.0",
            "upper_g": "201.0",
            "observed_at": "2026-11-21T10:00:00Z",
            "note": "W-01 与 W-02 的合重可信区间",
        }
    )
    service.register_measurement(
        {
            "measurement_no": "M-DIFF-W02-W03",
            "kind": "difference",
            "asset_a_id": "W-02",
            "asset_b_id": "W-03",
            "lower_g": "-0.5",
            "upper_g": "0.5",
            "observed_at": "2026-11-21T10:30:00Z",
            "note": "W-02 - W-03 的差值可信区间",
        }
    )
    set_a1 = service.create_combination(
        "CLASS-A", "PROJ-A1", ["W-01", "W-02", "W-03"],
        combination_id="SET-A1", code="SET-A1",
        note="联合测量后恰好覆盖课题边界的主状态",
    )
    print("SET-A1 签发成功：")
    print(f"  所有可行质量取值下总重=[{set_a1['latest_evaluation']['min_total_g']}, "
          f"{set_a1['latest_evaluation']['max_total_g']}]g")
    assert set_a1["continuable"]

    # A second Class A state rotates W-01/W-02 with W-04.
    service.register_measurement(
        {
            "measurement_no": "M-W-04",
            "kind": "individual",
            "asset_id": "W-04",
            "lower_g": "49.0",
            "upper_g": "51.0",
            "observed_at": "2026-11-20T09:20:00Z",
        }
    )
    set_a2 = service.create_combination(
        "CLASS-A", "PROJ-A2", ["W-01", "W-02", "W-04"],
        combination_id="SET-A2", code="SET-A2",
        note="同班轮换状态：复用已领 W-01/W-02，换用 W-04",
    )
    print("SET-A2 签发成功：W-01+W-02 合重 [199,201]，W-04 [49,51]，"
          f"总重=[{set_a2['latest_evaluation']['min_total_g']}, "
          f"{set_a2['latest_evaluation']['max_total_g']}]g")

    _step(4, "为 Class B 登记 W-05/W-06 证据并签发两个状态")
    for asset_id in ("W-05", "W-06"):
        service.register_measurement(
            {
                "measurement_no": f"M-{asset_id}",
                "kind": "individual",
                "asset_id": asset_id,
                "lower_g": "49.0",
                "upper_g": "51.0",
                "observed_at": "2026-11-20T09:40:00Z",
            }
        )
    service.register_measurement(
        {
            "measurement_no": "M-SUM-W04-W05",
            "kind": "sum", "asset_a_id": "W-04", "asset_b_id": "W-05",
            "lower_g": "99.0", "upper_g": "101.0",
        }
    )
    service.register_measurement(
        {
            "measurement_no": "M-SUM-W05-W06",
            "kind": "sum", "asset_a_id": "W-05", "asset_b_id": "W-06",
            "lower_g": "99.0", "upper_g": "101.0",
        }
    )
    set_b1 = service.create_combination(
        "CLASS-B", "PROJ-B1", ["W-04", "W-05"],
        combination_id="SET-B1", code="SET-B1",
    )
    print(f"SET-B1（W-04+W-05）签发：总重=[{set_b1['latest_evaluation']['min_total_g']}, "
          f"{set_b1['latest_evaluation']['max_total_g']}]g")

    _step(5, "老师登记 Class A 实际领取：四块实体可在同班状态间轮换")
    issue_a = service.register_issue(
        {
            "issue_id": "ISS-A-ROTATION",
            "class_id": "CLASS-A",
            "asset_ids": ["W-01", "W-02", "W-03", "W-04"],
            "occurred_at": "2026-12-06T09:00:00Z",
            "note": "班级领取；W-01/W-02/W-03 用于 SET-A1，W-01/W-02/W-04 轮换用于 SET-A2",
        }
    )
    print(f"Class A 发放批次 {issue_a['id']}，开放实体："
          f"{[line['asset_id'] for line in issue_a['lines'] if not line['returned_at']]}")

    print("\nClass B 试图同时领取 W-04 和 W-05（W-04 已由 Class A 未归还）：")
    blocked_issue: ServiceError | None = None
    try:
        service.register_issue(
            {
                "issue_id": "ISS-B-BLOCKED",
                "class_id": "CLASS-B",
                "asset_ids": ["W-04", "W-05"],
                "occurred_at": "2026-12-06T09:15:00Z",
            }
        )
    except ServiceError as exc:
        blocked_issue = exc
    assert blocked_issue is not None and blocked_issue.status == 409
    print(f"  已拒绝：{blocked_issue.message}")
    print(f"  冲突实体：{[x['asset_id'] for x in blocked_issue.details['open_issues']]}")
    assert blocked_issue.details["open_issues"][0]["asset_id"] == "W-04"

    print("\nClass B 重新配组 SET-B2，只选择当前可领取的 W-05/W-06：")
    set_b2 = service.create_combination(
        "CLASS-B", "PROJ-B1", ["W-05", "W-06"],
        combination_id="SET-B2", code="SET-B2",
        note="避开被 Class A 持有的 W-04",
    )
    print(f"SET-B2 签发：总重=[{set_b2['latest_evaluation']['min_total_g']}, "
          f"{set_b2['latest_evaluation']['max_total_g']}]g")
    issue_b = service.register_issue(
        {
            "issue_id": "ISS-B-W05-W06",
            "class_id": "CLASS-B",
            "combination_id": "SET-B2",
            "asset_ids": ["W-05", "W-06"],
            "occurred_at": "2026-12-06T09:30:00Z",
        }
    )
    print(f"Class B 实际发放批次 {issue_b['id']}："
          f"{[line['asset_id'] for line in issue_b['lines']]}")

    print("\n尝试让 Class B 再用被 A 持有的 W-04 配组，应被资源池规则拒绝：")
    pool_blocked: ServiceError | None = None
    try:
        service.create_combination(
            "CLASS-B", "PROJ-B1", ["W-04", "W-06"],
            combination_id="SET-B-BAD-POOL", code="SET-B-BAD-POOL",
        )
    except ServiceError as exc:
        pool_blocked = exc
    assert pool_blocked is not None and pool_blocked.status == 409
    print(f"  已拒绝：{pool_blocked.message}")
    assert pool_blocked.details["blocked_assets"][0]["asset_id"] == "W-04"

    _step(6, "W-03 校准到期：局部停用 SET-A1，其他状态继续")
    expiry = service.record_calibration_event(
        {
            "asset_id": "W-03",
            "event_type": "expired",
            "occurred_at": "2026-12-06T10:00:00Z",
            "due_date": "2026-12-05",
            "note": "校准有效期已过；停用受影响证据并重新评估全部状态",
        }
    )
    for item in expiry["reevaluated_states"]:
        print(f"  {item['combination_id']}: status={item['status']} reason={item['reason']}")
    statuses = {item["combination_id"]: item["status"] for item in expiry["reevaluated_states"]}
    assert statuses["SET-A1"] == "suspended"
    assert statuses["SET-A2"] == "issued"
    assert statuses["SET-B1"] == "issued"
    assert statuses["SET-B2"] == "issued"

    current = service.list_current_states(continuable=True)
    print("\n当前证据可继续的状态：")
    for state in current:
        print(
            f"  {state['id']} ({state['class_id']}): "
            f"range={state['last_result']['min_total_g']}~{state['last_result']['max_total_g']}g, "
            f"physically_ready={state['physically_ready']}, can_execute_now={state['can_execute_now']}, "
            f"held_by_other={[x['asset_id'] for x in state['inventory']['held_by_other']]}"
        )
    current_ids = {state["id"] for state in current}
    assert "SET-A1" not in current_ids
    assert {"SET-A2", "SET-B1", "SET-B2"} <= current_ids

    print("\n登记 Class A 归还 W-03（停用状态的实物先回库）：")
    returned = service.register_return(
        {
            "return_id": "RET-A-W03",
            "class_id": "CLASS-A",
            "asset_ids": ["W-03"],
            "occurred_at": "2026-12-06T10:30:00Z",
            "note": "SET-A1 暂停后归还 W-03",
        }
    )
    print(f"归还批次 {returned['id']}，归还实体：{[item['asset_id'] for item in returned['items']]}")

    _step(7, "同编号 M-W-03 新版替代旧版并重新校准，SET-A1 恢复")
    old_a1 = service.get_combination("SET-A1")
    old_basis_measurements = [
        {"id": m["id"], "measurement_no": m["measurement_no"], "version": m["version"],
         "lower_g": m["lower_g"], "upper_g": m["upper_g"]}
        for m in old_a1["basis"]["measurements"]
        if m["measurement_no"] in ("M-W-03", "M-DIFF-W02-W03")
    ]
    print("SET-A1 签发时固化的旧依据（仍可查询）：")
    _show("original_basis_measurements", old_basis_measurements)

    recal = service.record_calibration_event(
        {
            "asset_id": "W-03",
            "event_type": "recalibrated",
            "occurred_at": "2026-12-06T11:00:00Z",
            "due_date": "2027-12-06",
            "note": "重新校准并发布 M-W-03 第 2 版更正界限",
            "measurement": {
                "measurement_no": "M-W-03",
                "kind": "individual",
                "asset_id": "W-03",
                "lower_g": "99.5",
                "upper_g": "100.5",
                "observed_at": "2026-12-06T10:50:00Z",
                "note": "同编号新版替代 v1；旧版仅用于历史依据查询",
            },
        }
    )
    a1_after = next(item for item in recal["reevaluated_states"] if item["combination_id"] == "SET-A1")
    print(f"重新评估 SET-A1: status={a1_after['status']}, "
          f"range=[{a1_after['min_total_g']}, {a1_after['max_total_g']}]g")
    assert a1_after["status"] == "issued"
    assert a1_after["min_total_g"] == "298.5"
    assert a1_after["max_total_g"] == "301.5"

    history = service.measurement_history("M-W-03")
    print("\nM-W-03 版本历史（旧记录保留但不再参与当前求解）：")
    _show("M-W-03_history", [
        {"id": m["id"], "version": m["version"], "lower_g": m["lower_g"],
         "upper_g": m["upper_g"], "is_current": m["is_current"],
         "is_effective": m["is_effective"], "superseded_by_id": m["superseded_by_id"]}
        for m in history
    ])
    assert history[0]["version"] == 2 and history[0]["is_current"] is True
    old_version = next(m for m in history if m["version"] == 1)
    assert old_version["is_current"] is False and old_version["superseded_by_id"] == history[0]["id"]

    service.register_issue(
        {
            "issue_id": "ISS-A-W03-RECAL",
            "class_id": "CLASS-A",
            "asset_ids": ["W-03"],
            "occurred_at": "2026-12-06T11:15:00Z",
            "note": "校准恢复后重新领取 W-03，SET-A1 可继续",
        }
    )
    final_a1 = service.get_combination("SET-A1")
    print(f"\n最终 SET-A1: status={final_a1['status']}, continuable={final_a1['continuable']}, "
          f"can_execute_now={final_a1['can_execute_now']}")
    print(f"原始签发依据仍保存在 combination.basis 中；评估历史共 "
          f"{len(service.list_state_evaluations('SET-A1'))} 条。")

    _step(8, "总体无解冲突的独立演示（临时数据库，不污染示例库）")
    conflict_summary = run_conflict_demo(echo=True)

    print(f"\n示例数据库已就绪: {path.resolve()}")
    print("启动 HTTP 服务: python -m weight_lab.cli serve --db "
          f"{path} --host 127.0.0.1 --port 8000")
    print("查看当前可继续状态: python -m weight_lab.cli states --db "
          f"{path} --class-id CLASS-A")
    return service


def run_conflict_demo(*, echo: bool = True) -> dict[str, Any]:
    temp = Path(tempfile.mkstemp(prefix="weight-lab-conflict-", suffix=".db")[1])
    try:
        service = LabService(str(temp))
        service.create_class("CLASS-X", "冲突演示班")
        service.create_project("CLASS-X", "任意宽区间", "0", "1000",
                               project_id="PROJ-X", code="PROJ-X")
        service.register_asset("W-X", label="冲突砝码")
        service.register_measurement({
            "measurement_no": "M-X-A", "kind": "individual", "asset_id": "W-X",
            "lower_g": "100", "upper_g": "101",
        })
        service.register_measurement({
            "measurement_no": "M-X-B", "kind": "individual", "asset_id": "W-X",
            "lower_g": "102", "upper_g": "103",
        })
        try:
            service.create_combination(
                "CLASS-X", "PROJ-X", ["W-X"],
                combination_id="SET-X", code="SET-X",
            )
            raise AssertionError("矛盾测量应当导致配组签发失败")
        except ServiceError as exc:
            assert exc.status == 422
            assert exc.code == "measurement-conflict"
            ids = exc.details["conflicting_measurement_ids"]
            if echo:
                print("两条同实体单重测量给出互不相交区间：[100,101] 与 [102,103]。")
                print(f"签发被拒绝，冲突测量 ID: {ids}")
                for item in exc.details["conflicting_constraints"]:
                    print(f"  - {item['constraint']}")
            return {"conflicting_measurement_ids": ids, "details": exc.details}
    finally:
        for suffix in ("", "-wal", "-shm"):
            try:
                Path(str(temp) + suffix).unlink()
            except FileNotFoundError:
                pass
