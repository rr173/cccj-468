#!/usr/bin/env python3
"""可复跑的跨校借用预约 HTTP 示例。

它通过真实的 HTTP 接口（与线上后端完全相同的路由和事务逻辑）演示两件事：

1. 如何绕过一趟容量只有 2 件、已被早先订单占满的直达车：
   3 件的配组 SET-TRIO 被规划为 甲校区 -> 丙校区中转 -> 乙校区，
   而更早接单的 2 件 SET-PAIR 走满载直达 BUS-DIRECT。
2. 一趟中转班车 BUS-Y1 在计划到达分钟没有整车签收时，
   依赖它的接续预约 RES-B1/RES-B2 立即变为“待调剂”；
   库管在 115 分钟补签收后，规划器改排尚未发生的 BUS-Y3，
   旧单按接单顺序被重新保住，并完成同分钟交接的接续使用。

用法：
    python3 examples/cross_campus_http_demo.py --once
    python3 examples/cross_campus_http_demo.py            # 播种并启动常驻服务
    python3 examples/cross_campus_http_demo.py --base-url http://127.0.0.1:8000

不带 --base-url 时，脚本会在进程内启动一个真实的 ThreadingHTTPServer
（默认 127.0.0.1:8011，数据库 data/cross_campus_demo.db，每次重跑重置）。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from weight_lab.api import create_server  # noqa: E402
from weight_lab.service import LabService  # noqa: E402


class DemoFailure(RuntimeError):
    pass


class HttpClient:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def call(self, method: str, path: str, body: dict | None = None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
        request = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            payload = json.loads(exc.read().decode("utf-8"))
            raise DemoFailure(
                f"{method} {path} -> HTTP {exc.code}: "
                f"{payload.get('error', {}).get('code')} {payload.get('error', {}).get('message')}"
            ) from exc


def step(title: str) -> None:
    print(f"\n{'=' * 84}\n{title}\n{'=' * 84}")


def _cell(value) -> str:
    if isinstance(value, list):
        if value and all(isinstance(item, dict) and "asset_id" in item for item in value):
            return "[" + ", ".join(str(item["asset_id"]) for item in value) + "]"
        if value and all(isinstance(item, str) for item in value):
            return "[" + ", ".join(value) + "]"
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, dict):
        if "signed_at_minute" in value:
            return f"signed@minute-{value['signed_at_minute']}"
        if "at_minute" in value:
            return f"@{value['at_minute']} {value.get('asset_ids', '')}"
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def table(title: str, rows: list[dict], columns: list[tuple[str, str]]) -> None:
    print(f"\n{title}")
    if not rows:
        print("  （空）")
        return
    header = "  ".join(name for _, name in columns)
    print("  " + header)
    print("  " + "-" * len(header))
    for row in rows:
        cells = [_cell(row.get(key)) for key, _ in columns]
        print("  " + "  ".join(cells))


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise DemoFailure("断言失败: " + message)
    print(f"  ✔ {message}")


def run_scenario(client: HttpClient) -> dict:
    report: dict = {}

    # ------------------------------------------------------------ 基础档案
    step("0. 建档：班级 / 课题 / 7 块带精确证据的砝码 / 3 个已签发配组 / 4 个校区")
    client.call("POST", "/api/classes", {"class_id": "CLASS-CC", "name": "跨校流转示范校"})
    client.call("POST", "/api/projects", {
        "class_id": "CLASS-CC", "project_id": "PROJ-CC", "code": "PROJ-CC",
        "name": "跨校借用演示宽量程课题", "min_mass_g": "0", "max_mass_g": "10000",
    })
    for i in range(1, 8):
        aid = f"W{i}"
        client.call("POST", "/api/assets", {"asset_id": aid, "label": f"100g 砝码 {aid}"})
        client.call("POST", "/api/measurements", {
            "measurement_no": f"M-{aid}", "kind": "individual", "asset_id": aid,
            "lower_g": "100", "upper_g": "100",
        })
    combos = [
        ("SET-PAIR", ["W4", "W5"]),
        ("SET-TRIO", ["W1", "W2", "W3"]),
        ("SET-Y", ["W6", "W7"]),
    ]
    for cid, assets in combos:
        status, combo = client.call("POST", "/api/combinations", {
            "class_id": "CLASS-CC", "project_id": "PROJ-CC",
            "asset_ids": assets, "combination_id": cid, "code": cid,
        })
        expect(status == 201 and combo["continuable"], f"配组 {cid} 已签发且当前具备量程资格")

    for cid, name in [("CA", "甲校区·总库"), ("CB", "乙校区·实验楼"),
                      ("CC", "丙校区·中转站"), ("CD", "丁校区·周转库")]:
        client.call("POST", "/api/campuses", {"campus_id": cid, "name": name})

    # 库管一次性登记起始校区（这些实体都没有未结领用）。
    status, reg_a = client.call("POST", "/api/circulation/register",
                                {"campus_id": "CA", "asset_ids": ["W1", "W2", "W3", "W4", "W5"]})
    expect(reg_a["registered_asset_ids"] == ["W1", "W2", "W3", "W4", "W5"],
           "W1–W5 在时钟 0 分钟登记于甲校区，加入跨校周转")
    status, reg_d = client.call("POST", "/api/circulation/register",
                                {"campus_id": "CD", "asset_ids": ["W6", "W7"]})
    expect(reg_d["registered_asset_ids"] == ["W6", "W7"],
           "W6/W7 在时钟 0 分钟登记于丁校区")

    # ------------------------------------------------------------ 班车网络
    step("1. 登记班车：满载直达线 + 甲-丙-乙中转线 + 丁-丙-乙接续线与备用线")
    shuttles = [
        ("BUS-DIRECT", "CA", "CB", 10, 30, 2, "容量 2 的甲→乙直达车"),
        ("BUS-VIA-CA", "CA", "CC", 5, 15, 4, "甲→丙中转第一段"),
        ("BUS-CB", "CC", "CB", 20, 28, 4, "丙→乙中转第二段"),
        ("BUS-Y1", "CD", "CC", 100, 108, 4, "丁→丙（晚签收事件主角）"),
        ("BUS-Y2", "CC", "CB", 110, 118, 4, "丙→乙计划接续车"),
        ("BUS-Y3", "CC", "CB", 120, 124, 4, "丙→乙备用接续车"),
    ]
    for sid, origin, dest, dep, arr, cap, note in shuttles:
        status, bus = client.call("POST", "/api/shuttles", {
            "shuttle_id": sid, "origin_campus_id": origin, "destination_campus_id": dest,
            "depart_minute": dep, "arrive_minute": arr, "capacity": cap, "note": note,
        })
        expect(status == 201 and bus["id"] == sid, f"班车 {sid} 登记成功（{dep}→{arr}，容量 {cap}）")

    # ------------------------------------------------------------ 预约下单
    step("2. 老师用已签发配组下单（按接单先后编号 RES-A1 / RES-A2 / RES-B1 / RES-B2）")
    bookings = [
        ("RES-A1", "SET-PAIR", "CB", 35, 55),
        ("RES-A2", "SET-TRIO", "CB", 40, 70),
        ("RES-B1", "SET-Y", "CB", 125, 150),
        ("RES-B2", "SET-Y", "CB", 150, 180),
    ]
    reservations = {}
    for rid, combo, camp, start, end in bookings:
        status, res = client.call("POST", "/api/reservations", {
            "reservation_id": rid, "combination_id": combo, "campus_id": camp,
            "start_minute": start, "end_minute": end,
        })
        reservations[rid] = res
        expect(status == 201, f"预约 {rid} 已登记（{combo} @ {camp} [{start},{end})）")

    expect(reservations["RES-A1"]["status"] == "confirmed", "早先订单 RES-A1 被保住（confirmed）")
    expect(reservations["RES-A2"]["status"] == "confirmed",
           "新单 RES-A2 在同时保住 RES-A1 的前提下也被纳入（confirmed）")
    direct = client.call("GET", "/api/shuttles/BUS-DIRECT")[1]
    via_ca = client.call("GET", "/api/shuttles/BUS-VIA-CA")[1]
    cb = client.call("GET", "/api/shuttles/BUS-CB")[1]
    expect({l["asset_id"] for l in direct["planned_loads"]} == {"W4", "W5"},
           "现行安排：BUS-DIRECT 装 RES-A1 的 W4/W5，2 个座位恰好满载")
    expect({l["asset_id"] for l in via_ca["planned_loads"]} == {"W1", "W2", "W3"},
           "现行安排：3 件的 SET-TRIO 改走 BUS-VIA-CA（直达车装不下/已满载）")
    expect({l["asset_id"] for l in cb["planned_loads"]} == {"W1", "W2", "W3"},
           "现行安排：SET-TRIO 在丙校区同分钟接续 BUS-CB")
    route_a2 = reservations["RES-A2"]["routes"]
    expect([l["shuttle_id"] for l in route_a2["W1"]] == ["BUS-VIA-CA", "BUS-CB"],
           "RES-A2 的 W1 路径 = BUS-VIA-CA → BUS-CB（绕过满载直达）")
    route_b1 = reservations["RES-B1"]["routes"]
    expect([l["shuttle_id"] for l in route_b1["W6"]] == ["BUS-Y1", "BUS-Y2"],
           "RES-B1 的 W6 计划路径 = BUS-Y1 → BUS-Y2（108 到丙，110 接续）")
    expect(reservations["RES-B2"]["status"] == "confirmed",
           "同配组的接续预约 RES-B2（[150,180) 同校区背靠背）也被保住")

    table("逐车装载安排（时钟 0，尚未发车）",
          client.call("GET", "/api/shuttles")[1],
          [("id", "班车"), ("state", "状态"), ("planned_seat_count", "计划件数"),
           ("capacity", "容量"), ("remaining_seats", "剩余座位"),
           ("planned_loads", "计划实体")])

    # --------------------------------------------- 节拍一：执行绕车链
    step("3. 节拍一：推进时钟并逐车确认装车 / 签收（绕过满载直达车）")
    client.call("POST", "/api/clock/advance", {"to_minute": 5})
    _, c1 = client.call("POST", "/api/shuttles/BUS-VIA-CA/confirm-loading", {})
    expect(c1["confirmed_asset_ids"] == ["W1", "W2", "W3"],
           "分钟 5：BUS-VIA-CA 从现行安排确认实装 W1/W2/W3（每趟仅一次）")

    client.call("POST", "/api/clock/advance", {"to_minute": 10})
    _, c0 = client.call("POST", "/api/shuttles/BUS-DIRECT/confirm-loading", {})
    expect(c0["confirmed_asset_ids"] == ["W4", "W5"],
           "分钟 10：BUS-DIRECT 确认实装 W4/W5，直达车满载出发")

    client.call("POST", "/api/clock/advance", {"to_minute": 15})
    _, s1 = client.call("POST", "/api/shuttles/BUS-VIA-CA/sign", {})
    expect(s1["receipt"]["signed_at_minute"] == 15, "分钟 15：BUS-VIA-CA 不早于计划到达，丙校区整车签收")

    client.call("POST", "/api/clock/advance", {"to_minute": 20})
    _, c2 = client.call("POST", "/api/shuttles/BUS-CB/confirm-loading", {})
    expect(c2["confirmed_asset_ids"] == ["W1", "W2", "W3"],
           "分钟 20：丙校区交接完成后，BUS-CB 确认装 W1/W2/W3")

    client.call("POST", "/api/clock/advance", {"to_minute": 28})
    client.call("POST", "/api/shuttles/BUS-CB/sign", {})
    client.call("POST", "/api/clock/advance", {"to_minute": 30})
    client.call("POST", "/api/shuttles/BUS-DIRECT/sign", {})
    print("  分钟 28/30：BUS-CB 与 BUS-DIRECT 先后在计划到达分钟整车签收，W1–W5 全部到达乙校区")

    table("逐车装载安排（已确认实装清单与签收）",
          client.call("GET", "/api/shuttles")[1],
          [("id", "班车"), ("state", "状态"), ("confirmed_asset_ids", "实装实体"),
           ("receipt", "签收")])

    client.call("POST", "/api/clock/advance", {"to_minute": 35})
    _, p0 = client.call("POST", "/api/reservations/RES-A1/pickup", {})
    expect(p0["status"] == "picked_up", "分钟 35：RES-A1 在开始分钟整组到齐，实领 W4/W5")

    client.call("POST", "/api/clock/advance", {"to_minute": 40})
    _, p1 = client.call("POST", "/api/reservations/RES-A2/pickup", {})
    expect(p1["status"] == "picked_up", "分钟 40：绕中转而来的 RES-A2 整组实领 W1/W2/W3")

    client.call("POST", "/api/clock/advance", {"to_minute": 55})
    _, ret0 = client.call("POST", "/api/reservations/RES-A1/return", {})
    expect(ret0["status"] == "completed", "分钟 55：RES-A1 到结束分钟整组实还，W4/W5 留在乙校区")
    client.call("POST", "/api/clock/advance", {"to_minute": 70})
    _, ret1 = client.call("POST", "/api/reservations/RES-A2/return", {})
    expect(ret1["status"] == "completed", "分钟 70：RES-A2 整组实还，W1–W3 留在乙校区")

    locs_a = {v["asset_id"]: v["location"] for v in client.call("GET", "/api/circulation/locations")[1]
              if v["asset_id"] in {"W1", "W2", "W3", "W4", "W5"}}
    expect(all(loc["kind"] == "at_campus" and loc["campus_id"] == "CB" for loc in locs_a.values()),
           "查询实物位置：W1–W5 均在乙校区（实还后留在使用校区）")

    # --------------------------------------------- 节拍二：晚签收影响接续
    step("4. 节拍二：BUS-Y1 到点未签收，接续预约立刻失去保证")
    client.call("POST", "/api/clock/advance", {"to_minute": 100})
    _, cy1 = client.call("POST", "/api/shuttles/BUS-Y1/confirm-loading", {})
    expect(cy1["confirmed_asset_ids"] == ["W6", "W7"], "分钟 100：BUS-Y1 确认装 W6/W7（丁→丙，计划 108 到达）")

    client.call("POST", "/api/clock/advance", {"to_minute": 108})
    crisis_b1 = client.call("GET", "/api/reservations/RES-B1")[1]
    crisis_b2 = client.call("GET", "/api/reservations/RES-B2")[1]
    loc_w6 = client.call("GET", "/api/assets/W6/location")[1]
    y2 = client.call("GET", "/api/shuttles/BUS-Y2")[1]
    expect(crisis_b1["status"] == "waiting" and crisis_b1["wait_reason"] == "asset-blocked",
           "分钟 108（计划到达）未签收：RES-B1 被重新评估为“待调剂”(asset-blocked)")
    expect(crisis_b2["status"] == "waiting",
           "共用 W6/W7 的接续预约 RES-B2 同步变为待调剂")
    expect(loc_w6["location"]["kind"] == "in_transit"
           and loc_w6["location"]["status_hint"] == "arrived-awaiting-receipt",
           "W6 仍在途班次 BUS-Y1 上，状态=到点待签收；实收前不能再用于计划")
    expect(y2["planned_loads"] == [], "原计划接续车 BUS-Y2 的装载安排已被撤除（无可用实体）")
    print("\n  预约交接状态（危机时刻）:")
    table("RES-B1 / RES-B2", [crisis_b1, crisis_b2],
          [("id", "预约"), ("status", "状态"), ("wait_reason", "待调剂原因"),
           ("start_minute", "开始"), ("end_minute", "结束"), ("pickup", "实领"), ("return", "实还")])

    step("5. 115 分钟补整车签收：规划器改排未发生行程，旧单恢复")
    client.call("POST", "/api/clock/advance", {"to_minute": 115})
    _, sy1 = client.call("POST", "/api/shuttles/BUS-Y1/sign", {})
    expect(sy1["receipt"]["signed_at_minute"] == 115, "分钟 115：BUS-Y1 补签收，W6/W7 落到丙校区")
    rec_b1 = client.call("GET", "/api/reservations/RES-B1")[1]
    rec_b2 = client.call("GET", "/api/reservations/RES-B2")[1]
    expect(rec_b1["status"] == "confirmed", "RES-B1 恢复为 confirmed（能恢复的旧单没有被挤掉）")
    expect(rec_b2["status"] == "confirmed", "RES-B2 同步恢复 confirmed")
    expect([l["shuttle_id"] for l in rec_b1["routes"]["W6"]] == ["BUS-Y3"],
           "BUS-Y2 出发分钟(110)已过且未装车，改排 BUS-Y3（120→124），125 前可到乙校区")

    client.call("POST", "/api/clock/advance", {"to_minute": 120})
    _, cy3 = client.call("POST", "/api/shuttles/BUS-Y3/confirm-loading", {})
    expect(cy3["confirmed_asset_ids"] == ["W6", "W7"], "分钟 120：BUS-Y3 确认装 W6/W7")
    client.call("POST", "/api/clock/advance", {"to_minute": 124})
    client.call("POST", "/api/shuttles/BUS-Y3/sign", {})

    client.call("POST", "/api/clock/advance", {"to_minute": 125})
    _, pb1 = client.call("POST", "/api/reservations/RES-B1/pickup", {})
    expect(pb1["status"] == "picked_up", "分钟 125：RES-B1 整组到齐并实领")

    client.call("POST", "/api/clock/advance", {"to_minute": 150})
    client.call("POST", "/api/reservations/RES-B1/return", {})
    _, pb2 = client.call("POST", "/api/reservations/RES-B2/pickup", {})
    expect(pb2["status"] == "picked_up",
           "分钟 150：RES-B1 整组实还与 RES-B2 开始实领在同一分钟完成交接（同分钟可接下一程）")
    client.call("POST", "/api/clock/advance", {"to_minute": 180})
    _, rb2 = client.call("POST", "/api/reservations/RES-B2/return", {})
    expect(rb2["status"] == "completed", "分钟 180：RES-B2 整组实还，全部演示结束")

    # ------------------------------------------------------------ 总览
    step("6. 最终查询：预约状态、逐车安排、实物位置与总览")
    overview = client.call("GET", "/api/circulation/overview")[1]
    print("时钟分钟:", overview["clock"]["minute"])
    print("预约状态计数:", json.dumps(overview["reservation_status_counts"], ensure_ascii=False))
    print("实物位置计数:", json.dumps(overview["asset_location_counts"], ensure_ascii=False))
    table("全部预约与交接状态", overview["reservations"],
          [("id", "预约"), ("status", "状态"), ("campus_id", "校区"),
           ("start_minute", "开始"), ("end_minute", "结束"),
           ("wait_reason", "待调剂原因"), ("pickup", "实领"), ("return", "实还")])
    report["overview"] = overview
    report["final_reservations"] = {r["id"]: r["status"] for r in overview["reservations"]}
    expect(report["final_reservations"] == {
        "RES-A1": "completed", "RES-A2": "completed",
        "RES-B1": "completed", "RES-B2": "completed",
    }, "四张预约最终全部 completed")
    print("\n" + "=" * 84)
    print("示例全部断言通过 ✔  复跑：python3 examples/cross_campus_http_demo.py --once")
    print("可继续手工查询：")
    print("  curl -s http://127.0.0.1:8011/api/reservations | python3 -m json.tool")
    print("  curl -s http://127.0.0.1:8011/api/shuttles | python3 -m json.tool")
    print("  curl -s http://127.0.0.1:8011/api/circulation/locations | python3 -m json.tool")
    print("  curl -s http://127.0.0.1:8011/api/circulation/overview | python3 -m json.tool")
    print("=" * 84)
    return report


def start_server(db_path: Path, host: str, port: int):
    for suffix in ("", "-wal", "-shm"):
        try:
            Path(str(db_path) + suffix).unlink()
        except FileNotFoundError:
            pass
    service = LabService(str(db_path))
    server = create_server(service, host, port)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = HttpClient(f"http://{host}:{port}")
    deadline = time.time() + 10
    while time.time() < deadline:
        try:
            status, _ = client.call("GET", "/api/health")
            if status == 200:
                return server, thread, client
        except DemoFailure:
            pass
        time.sleep(0.1)
    raise RuntimeError("HTTP 服务启动超时")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="跨校借用预约可复跑 HTTP 示例")
    parser.add_argument("--base-url", help="连接已运行的服务（如 http://127.0.0.1:8000）；不给定则进程内启动")
    parser.add_argument("--db", default=str(ROOT / "data" / "cross_campus_demo.db"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8011)
    parser.add_argument("--once", action="store_true", help="跑完场景即退出（脚本/CI 用）")
    args = parser.parse_args(argv)

    server = None
    if args.base_url:
        client = HttpClient(args.base_url)
        print(f"连接外部服务 {args.base_url}")
    else:
        server, _, client = start_server(Path(args.db), args.host, args.port)
        print(f"已在进程内启动 Weight Lab HTTP 服务 http://{args.host}:{args.port} (db={args.db})")

    try:
        run_scenario(client)
    except DemoFailure as exc:
        print(f"\n示例失败: {exc}", file=sys.stderr)
        if server is not None:
            server.shutdown()
        return 1

    if server is not None and not args.once:
        print(f"\n服务继续运行于 http://{args.host}:{args.port}；Ctrl+C 停止。")
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass
        finally:
            server.shutdown()
            server.server_close()
    elif server is not None:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
