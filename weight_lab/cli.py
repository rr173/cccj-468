"""Command-line local entry point for the weight laboratory backend.

Examples:
    python -m weight_lab.cli init --db lab.db
    python -m weight_lab.cli demo --db data/demo.db
    python -m weight_lab.cli serve --db data/demo.db --port 8000
    python -m weight_lab.cli states --db data/demo.db --class-id CLASS-A
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Sequence

from .api import serve
from .demo import run_conflict_demo, seed_demo
from .service import LabService, ServiceError


def print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2, default=str))


def asset_list(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db",
        default=os.environ.get("WEIGHT_LAB_DB", "weight_lab.db"),
        help="SQLite 数据库路径（默认 $WEIGHT_LAB_DB 或 weight_lab.db）",
    )

    parser = argparse.ArgumentParser(
        prog="weight-lab",
        description="职业学校共用教学砝码配组后端的本地入口",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", parents=[common], help="初始化 SQLite 数据库")

    serve_parser = sub.add_parser("serve", parents=[common], help="启动 HTTP API")
    serve_parser.add_argument("--host", default="127.0.0.1")
    serve_parser.add_argument("--port", type=int, default=8000)

    demo_parser = sub.add_parser("demo", parents=[common], help="写入并运行完整教学示例")
    demo_parser.add_argument("--no-reset", action="store_true", help="保留已有示例库")

    sub.add_parser("conflict-demo", parents=[common], help="运行总体测量冲突的独立示例")

    classes = sub.add_parser("classes", parents=[common], help="班级入口")
    classes.set_defaults(handler=cmd_classes)

    class_create = sub.add_parser("class-create", parents=[common], help="创建班级")
    class_create.add_argument("--id")
    class_create.add_argument("--name", required=True)
    class_create.set_defaults(handler=cmd_class_create)

    projects = sub.add_parser("projects", parents=[common], help="课题列表")
    projects.add_argument("--class-id")
    projects.set_defaults(handler=cmd_projects)

    project_create = sub.add_parser("project-create", parents=[common], help="创建课题")
    project_create.add_argument("--class-id", required=True)
    project_create.add_argument("--name", required=True)
    project_create.add_argument("--min", required=True, dest="min_mass")
    project_create.add_argument("--max", required=True, dest="max_mass")
    project_create.add_argument("--id", dest="project_id")
    project_create.add_argument("--code")
    project_create.add_argument("--description")
    project_create.set_defaults(handler=cmd_project_create)

    assets = sub.add_parser("assets", parents=[common], help="实体砝码列表")
    assets.set_defaults(handler=cmd_assets)

    asset_create = sub.add_parser("asset-register", parents=[common], help="登记实体砝码")
    asset_create.add_argument("--id", required=True)
    asset_create.add_argument("--label")
    asset_create.add_argument("--nominal")
    asset_create.add_argument("--due", dest="calibration_due_date")
    asset_create.set_defaults(handler=cmd_asset_register)

    measurements = sub.add_parser("measurements", parents=[common], help="测量记录列表")
    measurements.add_argument("--measurement-no")
    measurements.add_argument("--current", action="store_true")
    measurements.set_defaults(handler=cmd_measurements)

    measurement_add = sub.add_parser("measurement-add", parents=[common], help="登记/替换测量")
    measurement_add.add_argument("--json", required=True, help="测量 JSON 对象；同 measurement_no 自动新版替代")
    measurement_add.add_argument("--file", help="从 JSON 文件读取（与 --json 二选一）")
    measurement_add.set_defaults(handler=cmd_measurement_add)

    history = sub.add_parser("measurement-history", parents=[common], help="查询同编号测量版本历史")
    history.add_argument("measurement_no")
    history.set_defaults(handler=cmd_measurement_history)

    combinations = sub.add_parser("combinations", parents=[common], help="配组列表")
    combinations.add_argument("--class-id")
    combinations.add_argument("--status", choices=["issued", "suspended", "revoked"])
    combinations.add_argument("--continuable", choices=["true", "false"])
    combinations.set_defaults(handler=cmd_combinations)

    combo_create = sub.add_parser("combo-create", parents=[common], help="签发配组")
    combo_create.add_argument("--class-id", required=True)
    combo_create.add_argument("--project-id", required=True)
    combo_create.add_argument("--assets", required=True, type=asset_list, help="逗号分隔的实体编号")
    combo_create.add_argument("--id", dest="combination_id")
    combo_create.add_argument("--code")
    combo_create.add_argument("--note")
    combo_create.set_defaults(handler=cmd_combo_create)

    combo_show = sub.add_parser("combo-show", parents=[common], help="查看配组、当时依据和评估历史")
    combo_show.add_argument("combination_id")
    combo_show.set_defaults(handler=cmd_combo_show)

    combo_eval = sub.add_parser("combo-reevaluate", parents=[common], help="重新评估一个配组")
    combo_eval.add_argument("combination_id")
    combo_eval.set_defaults(handler=cmd_combo_reevaluate)

    states = sub.add_parser("states", parents=[common], help="当前可继续状态")
    states.add_argument("--class-id")
    states.add_argument("--all", action="store_true", help="包含已暂停状态")
    states.add_argument("--physical", action="store_true", help="还要求无其他班级持有")
    states.set_defaults(handler=cmd_states)

    available = sub.add_parser("available-assets", parents=[common], help="本班重新配组可用实体池")
    available.add_argument("--class-id", required=True)
    available.set_defaults(handler=cmd_available)

    suggest = sub.add_parser("suggest", parents=[common], help="从本班可用池中搜索满足课题保证的组合")
    suggest.add_argument("--class-id", required=True)
    suggest.add_argument("--project-id", required=True)
    suggest.add_argument("--assets", type=asset_list, help="限定候选实体，逗号分隔；默认使用全部可用池")
    suggest.add_argument("--max-assets", type=int, default=4)
    suggest.add_argument("--limit", type=int, default=5)
    suggest.set_defaults(handler=cmd_suggest)

    issues = sub.add_parser("issues", parents=[common], help="实发批次列表")
    issues.add_argument("--class-id")
    issues.add_argument("--active", action="store_true")
    issues.set_defaults(handler=cmd_issues)

    issue_register = sub.add_parser("issue-register", parents=[common], help="登记实际发放")
    issue_register.add_argument("--class-id", required=True)
    issue_register.add_argument("--assets", required=True, type=asset_list)
    issue_register.add_argument("--combo", dest="combination_id")
    issue_register.add_argument("--time", dest="occurred_at")
    issue_register.add_argument("--id", dest="issue_id")
    issue_register.add_argument("--note")
    issue_register.set_defaults(handler=cmd_issue_register)

    returns = sub.add_parser("returns", parents=[common], help="归还批次列表")
    returns.add_argument("--class-id")
    returns.set_defaults(handler=cmd_returns)

    return_register = sub.add_parser("return-register", parents=[common], help="登记归还")
    return_register.add_argument("--class-id", required=True)
    return_register.add_argument("--assets", type=asset_list)
    return_register.add_argument("--line-ids", type=lambda v: [int(x) for x in v.split(",") if x.strip()])
    return_register.add_argument("--batch-id")
    return_register.add_argument("--all-open", action="store_true")
    return_register.add_argument("--time", dest="occurred_at")
    return_register.add_argument("--id", dest="return_id")
    return_register.add_argument("--note")
    return_register.set_defaults(handler=cmd_return_register)

    calibration = sub.add_parser("calibration-event", parents=[common], help="登记校准到期/重校/更正事件")
    calibration.add_argument("--json", required=True)
    calibration.add_argument("--file")
    calibration.set_defaults(handler=cmd_calibration_event)

    audit = sub.add_parser("audit", parents=[common], help="审计事件")
    audit.add_argument("--limit", type=int, default=100)
    audit.set_defaults(handler=cmd_audit)

    return parser


def _service(args: argparse.Namespace) -> LabService:
    return LabService(args.db)


def cmd_init(args: argparse.Namespace) -> int:
    service = _service(args)
    print_json({"initialized": True, "db": service.db.path})
    return 0


def cmd_serve(args: argparse.Namespace) -> int:
    serve(args.db, args.host, args.port)
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    seed_demo(args.db, reset=not args.no_reset)
    return 0


def cmd_conflict_demo(args: argparse.Namespace) -> int:
    print_json(run_conflict_demo(echo=False))
    return 0


def cmd_classes(args: argparse.Namespace) -> int:
    print_json(_service(args).list_classes())
    return 0


def cmd_class_create(args: argparse.Namespace) -> int:
    print_json(_service(args).create_class(args.id, args.name))
    return 0


def cmd_projects(args: argparse.Namespace) -> int:
    print_json(_service(args).list_projects(args.class_id))
    return 0


def cmd_project_create(args: argparse.Namespace) -> int:
    print_json(_service(args).create_project(
        args.class_id, args.name, args.min_mass, args.max_mass,
        project_id=args.project_id, code=args.code, description=args.description,
    ))
    return 0


def cmd_assets(args: argparse.Namespace) -> int:
    print_json(_service(args).list_assets())
    return 0


def cmd_asset_register(args: argparse.Namespace) -> int:
    print_json(_service(args).register_asset(
        args.id, label=args.label, nominal_mass_g=args.nominal,
        calibration_due_date=args.calibration_due_date,
    ))
    return 0


def cmd_measurements(args: argparse.Namespace) -> int:
    print_json(_service(args).list_measurements(args.measurement_no, current_only=args.current))
    return 0


def _load_json_arg(args: argparse.Namespace, attr: str = "json", file_attr: str = "file") -> dict[str, Any]:
    if getattr(args, file_attr, None):
        with open(args.file, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    else:
        data = json.loads(getattr(args, attr))
    if not isinstance(data, dict):
        raise ServiceError("JSON 必须是对象")
    return data


def cmd_measurement_add(args: argparse.Namespace) -> int:
    print_json(_service(args).register_measurement(_load_json_arg(args)))
    return 0


def cmd_measurement_history(args: argparse.Namespace) -> int:
    print_json(_service(args).measurement_history(args.measurement_no))
    return 0


def cmd_combinations(args: argparse.Namespace) -> int:
    continuable = None if args.continuable is None else args.continuable == "true"
    print_json(_service(args).list_combinations(
        args.class_id, status=args.status, continuable=continuable
    ))
    return 0


def cmd_combo_create(args: argparse.Namespace) -> int:
    print_json(_service(args).create_combination(
        args.class_id, args.project_id, args.assets,
        combination_id=args.combination_id, code=args.code, note=args.note,
    ))
    return 0


def cmd_combo_show(args: argparse.Namespace) -> int:
    service = _service(args)
    result = {
        "combination": service.get_combination(args.combination_id),
        "evaluations": service.list_state_evaluations(args.combination_id),
    }
    print_json(result)
    return 0


def cmd_combo_reevaluate(args: argparse.Namespace) -> int:
    print_json(_service(args).reevaluate_combination(args.combination_id))
    return 0


def cmd_states(args: argparse.Namespace) -> int:
    print_json(_service(args).list_current_states(
        args.class_id, continuable=not args.all, require_physical=args.physical
    ))
    return 0


def cmd_available(args: argparse.Namespace) -> int:
    print_json(_service(args).reconfigurable_pool(args.class_id))
    return 0


def cmd_suggest(args: argparse.Namespace) -> int:
    print_json(_service(args).suggest_combinations({
        "class_id": args.class_id,
        "project_id": args.project_id,
        "asset_ids": args.assets,
        "max_assets": args.max_assets,
        "limit": args.limit,
    }))
    return 0


def cmd_issues(args: argparse.Namespace) -> int:
    print_json(_service(args).list_issue_batches(args.class_id, active_only=args.active))
    return 0


def cmd_issue_register(args: argparse.Namespace) -> int:
    print_json(_service(args).register_issue({
        "issue_id": args.issue_id,
        "class_id": args.class_id,
        "asset_ids": args.assets,
        "combination_id": args.combination_id,
        "occurred_at": args.occurred_at,
        "note": args.note,
    }))
    return 0


def cmd_returns(args: argparse.Namespace) -> int:
    print_json(_service(args).list_return_batches(args.class_id))
    return 0


def cmd_return_register(args: argparse.Namespace) -> int:
    print_json(_service(args).register_return({
        "return_id": args.return_id,
        "class_id": args.class_id,
        "asset_ids": args.assets,
        "issue_line_ids": args.line_ids,
        "batch_id": args.batch_id,
        "all_open": args.all_open,
        "occurred_at": args.occurred_at,
        "note": args.note,
    }))
    return 0


def cmd_calibration_event(args: argparse.Namespace) -> int:
    print_json(_service(args).record_calibration_event(_load_json_arg(args)))
    return 0


def cmd_audit(args: argparse.Namespace) -> int:
    print_json(_service(args).list_audit_events(args.limit))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command == "init":
        return cmd_init(args)
    if args.command == "serve":
        return cmd_serve(args)
    if args.command == "demo":
        return cmd_demo(args)
    if args.command == "conflict-demo":
        return cmd_conflict_demo(args)
    handler = getattr(args, "handler", None)
    if handler is None:
        parser.print_help()
        return 1
    try:
        return handler(args)
    except ServiceError as exc:
        print(json.dumps({"error": {"code": exc.code, "message": exc.message,
                                    "details": exc.details}},
                         ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
