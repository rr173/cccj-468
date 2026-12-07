#!/usr/bin/env python3
"""可复跑的跨校遗失追索 HTTP 示例。

在既有跨校预约 / 班车 / 领还体系上演示新增的遗失追索流程，包含题目要求的
两个规定情节：

1. **同一预约中已归还的实体继续周转**：预约 RES-LOAN 的 3 件砝码在结束分钟
   办理遗失登记，库管接回 WLC（留在使用校区 CB），它随即被新预约 RES-REUSE-1
   同校区领用归还，并再经 BUS-BACK 回到甲校区总库 CA，完成两次新周转。
   同单遗失的 WLA/WLB 在结清前无法进入任何预约兑现（RES-BLOCK 被规划器阻断）。

2. **两个校区的线索共同确定一件遗失物的归还地点**：
   - 丙校区 CC 拾获报告 RPT-CC-01 的模糊候选是 WLA 或 WLB；
   - 丁校区 CD 拾获报告 RPT-CD-01 的候选只可能是 WLA；
   - 同时考虑两份报告的最大匹配只有一种满配分配：RPT-CC-01→WLB（回 CC）、
     RPT-CD-01→WLA（回 CD）。库管先尝试把 RPT-CC-01 认成 WLA 会被拒绝
     （候选不唯一），按强制结论分别确认后，WLA 按当前分钟入丁校区库存、
     WLB 入丙校区库存，遗失单办结。

脚本全程只通过真实 HTTP 接口操作；进程内模式会在情节中途重启一次服务
（同一 SQLite 库、同一端口），证明重启后线索与办理进度可继续。

用法：
    python3 examples/loss_tracing_http_demo.py --once
    ./scripts/run_loss_tracing_demo.sh
    python3 examples/loss_tracing_http_demo.py            # 播种并常驻服务
    python3 examples/loss_tracing_http_demo.py --base-url http://127.0.0.1:8000 --once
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

    def request(self, method: str, path: str, body: dict | None = None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers = {"Content-Type": "application/json; charset=utf-8"} if body is not None else {}
        request = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            try:
                payload = json.loads(exc.read().decode("utf-8"))
            except Exception:
                payload = {"error": {"code": "http-error", "message": str(exc)}}
            return exc.code, payload


def step(title: str) -> None:
    print(f"\n{'=' * 88}\n{title}\n{'=' * 88}")


def expect(condition: bool, message: str) -> None:
    if not condition:
        raise DemoFailure("断言失败: " + message)
    print(f"  ✔ {message}")


def expect_code(client: HttpClient, method: str, path: str, body: dict | None,
                expected_code: str, expected_status: int = 409):
    status, payload = client.request(method, path, body)
    code = (payload.get("error") or {}).get("code")
    if status != expected_status or code != expected_code:
        raise DemoFailure(
            f"{method} {path} 期望 HTTP {expected_status}/{expected_code}，"
            f"实际 HTTP {status}/{code}: {json.dumps(payload, ensure_ascii=False)[:400]}"
        )
    print(f"  ✔ {method} {path} → HTTP {status} {code}（符合预期拒绝）")
    return payload


def _cell(value) -> str:
    if isinstance(value, list):
        if value and all(isinstance(item, dict) and "asset_id" in item for item in value):
            return "[" + ", ".join(str(item["asset_id"]) for item in value) + "]"
        if value and all(isinstance(item, str) for item in value):
            return "[" + ", ".join(value) + "]"
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, dict):
        if "recovery" in value and value["recovery"]:
            r = value["recovery"]
            return f"→{r['campus_id']}@{r['at_minute']}({r['report_id']})"
        if "at_minute" in value and "asset_ids" in value:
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
        print("  " + "  ".join(_cell(row.get(key)) for key, _ in columns))


class ServerHarness:
    def __init__(self, db_path: Path, host: str, port: int, *, reset: bool = True):
        self.db_path = db_path
        self.host = host
        self.port = port
        self.server = None
        self.thread = None
        self.service = None
        if reset:
            for suffix in ("", "-wal", "-shm"):
                try:
                    Path(str(db_path) + suffix).unlink()
                except FileNotFoundError:
                    pass
        self.start()

    def start(self) -> None:
        self.service = LabService(str(self.db_path))
        self.server = create_server(self.service, self.host, self.port)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        client = HttpClient(f"http://{self.host}:{self.port}")
        deadline = time.time() + 10
        while time.time() < deadline:
            try:
                status, _ = client.request("GET", "/api/health")
                if status == 200:
                    return
            except Exception:
                pass
            time.sleep(0.1)
        raise RuntimeError("HTTP 服务启动超时")

    def restart(self) -> None:
        print("  ↻ 重启进程内 HTTP 服务（关闭监听，用同一 SQLite 库重新打开）…")
        old_server, old_thread = self.server, self.thread
        old_server.shutdown()
        old_server.server_close()
        if old_thread is not None:
            old_thread.join(timeout=5)
        self.server = None
        self.thread = None
        self.service = None
        self.start()
        print("  ↻ 服务已恢复，时钟与全部遗失/报告数据仍在")

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)


def run_scenario(client: HttpClient, restart=None) -> dict:
    report: dict = {}

    # ------------------------------------------------------------ 0. 建档
    step("0. 建档：班级 / 宽量程课题 / 3+1 块精确证据砝码 / 配组 / 4 个校区")
    status, _ = client.request("POST", "/api/classes",
                               {"class_id": "CLASS-LOSS", "name": "跨校遗失追索示范班"})
    expect(status == 201, "班级 CLASS-LOSS 已创建")
    status, _ = client.request("POST", "/api/projects", {
        "class_id": "CLASS-LOSS", "project_id": "PROJ-LOSS", "code": "PROJ-LOSS",
        "name": "跨校遗失追索宽量程课题", "min_mass_g": "0", "max_mass_g": "10000",
    })
    expect(status == 201, "课题 PROJ-LOSS 已创建（宽量程，单重精确证据即可放行）")
    for aid in ("WLA", "WLB", "WLC"):
        status, _ = client.request("POST", "/api/assets",
                                   {"asset_id": aid, "label": f"100g 教学砝码 {aid}"})
        expect(status == 201, f"砝码 {aid} 已建档")
        status, _ = client.request("POST", "/api/measurements", {
            "measurement_no": f"M-{aid}", "kind": "individual", "asset_id": aid,
            "lower_g": "100", "upper_g": "100",
        })
        expect(status == 201, f"{aid} 的单重精确测量 [100,100] 已注册")
    for cid, name in [("CA", "甲校区·总库"), ("CB", "乙校区·实验楼"),
                      ("CC", "丙校区·拾获站"), ("CD", "丁校区·拾获站")]:
        status, _ = client.request("POST", "/api/campuses", {"campus_id": cid, "name": name})
        expect(status == 201, f"校区 {cid}（{name}）已创建")
    for cid, assets in [("SET-LOAN", ["WLA", "WLB", "WLC"]), ("SET-WLC", ["WLC"])]:
        status, combo = client.request("POST", "/api/combinations", {
            "class_id": "CLASS-LOSS", "project_id": "PROJ-LOSS",
            "asset_ids": assets, "combination_id": cid, "code": cid,
        })
        expect(status == 201 and combo.get("continuable"),
               f"配组 {cid}（{ '/'.join(assets) }）已签发且具备量程资格")

    status, reg = client.request("POST", "/api/circulation/register",
                                 {"campus_id": "CA", "asset_ids": ["WLA", "WLB", "WLC"]})
    expect(status == 201 and reg["registered_asset_ids"] == ["WLA", "WLB", "WLC"],
           "WLA/WLB/WLC 在时钟 0 登记于甲校区总库，加入跨校周转")

    # ------------------------------------------------------------ 1. 借出
    step("1. 跨校预约 RES-LOAN：BUS-LOAN 甲→乙，分钟 30 整组实领")
    status, bus = client.request("POST", "/api/shuttles", {
        "shuttle_id": "BUS-LOAN", "origin_campus_id": "CA",
        "destination_campus_id": "CB", "depart_minute": 10, "arrive_minute": 20,
        "capacity": 4, "note": "甲总库→乙实验楼 借出专车",
    })
    expect(status == 201 and bus["id"] == "BUS-LOAN", "班车 BUS-LOAN（10→20，容量 4）已登记")

    status, res = client.request("POST", "/api/reservations", {
        "reservation_id": "RES-LOAN", "combination_id": "SET-LOAN",
        "campus_id": "CB", "start_minute": 30, "end_minute": 60,
    })
    expect(status == 201 and res["status"] == "confirmed",
           "预约 RES-LOAN（SET-LOAN @乙校区 [30,60)）被保住并规划 BUS-LOAN")
    route = res["routes"].get("WLA", [])
    expect([leg["shuttle_id"] for leg in route] == ["BUS-LOAN"],
           "WLA 的计划路径为 BUS-LOAN 直达乙校区")

    client.request("POST", "/api/clock/advance", {"to_minute": 10})
    status, loaded = client.request("POST", "/api/shuttles/BUS-LOAN/confirm-loading", {})
    expect(status == 200 and loaded["confirmed_asset_ids"] == ["WLA", "WLB", "WLC"],
           "分钟 10：BUS-LOAN 确认实装 WLA/WLB/WLC")
    client.request("POST", "/api/clock/advance", {"to_minute": 20})
    status, signed = client.request("POST", "/api/shuttles/BUS-LOAN/sign", {})
    expect(status == 200 and signed["receipt"]["signed_at_minute"] == 20,
           "分钟 20：乙校区整车签收，三件砝码落到 CB")
    client.request("POST", "/api/clock/advance", {"to_minute": 30})
    status, picked = client.request("POST", "/api/reservations/RES-LOAN/pickup", {})
    expect(status == 200 and picked["status"] == "picked_up",
           "分钟 30：RES-LOAN 整组到齐并实领 WLA/WLB/WLC（原实领清单）")

    # ------------------------------------------------------------ 2. 遗失登记
    step("2. 分钟 60（结束分钟）办理一次遗失登记：先校验分组，再接回 WLC、遗失 WLA/WLB")
    client.request("POST", "/api/clock/advance", {"to_minute": 60})
    # 分组不完整（漏掉 WLB）必须被拒绝，且不产生遗失单。
    expect_code(client, "POST", "/api/loss-cases", {
        "reservation_id": "RES-LOAN",
        "returned_asset_ids": ["WLC"], "lost_asset_ids": ["WLA"],
    }, "loss-partition-mismatch", 400)
    expect_code(client, "POST", "/api/loss-cases", {
        "reservation_id": "RES-LOAN",
        "returned_asset_ids": ["WLA", "WLB", "WLC"], "lost_asset_ids": [],
    }, "loss-group-empty", 400)
    status, case = client.request("POST", "/api/loss-cases", {
        "loss_case_id": "LOSS-DEMO-01", "reservation_id": "RES-LOAN",
        "returned_asset_ids": ["WLC"], "lost_asset_ids": ["WLA", "WLB"],
        "note": "归还时只点回 WLC；WLA/WLB 编号磨损，疑似遗失",
    })
    expect(status == 201, f"遗失单 {case.get('id')} 已登记（HTTP 201）")
    expect(case["status"] == "open", "遗失单状态 open（尚有遗失）")
    expect(case["returned_asset_ids"] == ["WLC"], "实际归还组 = [WLC]")
    expect(case["lost_asset_ids"] == ["WLA", "WLB"], "遗失组 = [WLA, WLB]，两组恰好覆盖原实领清单")
    expect(case["class_id"] == "CLASS-LOSS", "每件遗失物保留原领用班级 CLASS-LOSS 记录")

    status, res_loan = client.request("GET", "/api/reservations/RES-LOAN")
    expect(res_loan["pickup"]["asset_ids"] == ["WLA", "WLB", "WLC"],
           "原实领记录完整可查（未被遗失登记改写）")
    expect(res_loan["loss_case"]["id"] == "LOSS-DEMO-01"
           and res_loan["loss_case"]["open_item_count"] == 2,
           "预约详情挂上遗失处置摘要（2 件未结）")

    for aid, kind, campus in [("WLC", "at_campus", "CB"),
                              ("WLA", "lost", "CB"), ("WLB", "lost", "CB")]:
        status, loc = client.request("GET", f"/api/assets/{aid}/location")
        got = loc["location"]
        expect(got["kind"] == kind and got.get("campus_id") == campus,
               f"{aid} 当前位置视图 = {kind}@{campus}（实际 {got['kind']}@{got.get('campus_id')}）")

    expect_code(client, "POST", "/api/reservations/RES-LOAN/return", {},
                "reservation-in-loss-processing", 409)
    expect_code(client, "POST", "/api/loss-cases", {
        "reservation_id": "RES-LOAN",
        "returned_asset_ids": ["WLC"], "lost_asset_ids": ["WLA", "WLB"],
    }, "loss-case-exists", 409)
    # 校验失败的请求没有留下任何遗失单：列表中仍只有 LOSS-DEMO-01。
    status, cases_now = client.request("GET", "/api/loss-cases")
    expect([c["id"] for c in cases_now] == ["LOSS-DEMO-01"],
           "此前分组校验失败的请求未创建遗失单")

    table("遗失单 LOSS-DEMO-01（登记后）",
          [client.request("GET", "/api/loss-cases/LOSS-DEMO-01")[1]],
          [("id", "遗失单"), ("status", "状态"), ("reservation_id", "原预约"),
           ("class_name", "领用班级"), ("campus_id", "归还校区"),
           ("returned_asset_ids", "已接回"), ("lost_asset_ids", "遗失组"),
           ("open_item_count", "未结件数")])

    # --------------------------------------------- 情节一：WLC 继续正常周转
    step("3. 情节一：已归还的 WLC 留在乙校区，立即被新预约领用并再周转回甲总库")
    status, reuse1 = client.request("POST", "/api/reservations", {
        "reservation_id": "RES-REUSE-1", "combination_id": "SET-WLC",
        "campus_id": "CB", "start_minute": 70, "end_minute": 95,
    })
    expect(status == 201 and reuse1["status"] == "confirmed",
           "RES-REUSE-1（仅用 WLC @乙 [70,95)）确认：WLC 的 returned 流水使其在 CB 立即可用")
    expect(reuse1["routes"] == {}, "WLC 本就在预约校区，无需班车腿（空路径）")

    status, blocked = client.request("POST", "/api/reservations", {
        "reservation_id": "RES-BLOCK", "combination_id": "SET-LOAN",
        "campus_id": "CB", "start_minute": 100, "end_minute": 120,
    })
    expect(status == 201 and blocked["status"] == "waiting"
           and blocked["wait_reason"] == "asset-blocked",
           "含未结遗失 WLA/WLB 的 RES-BLOCK 被规划器阻断为 waiting(asset-blocked)")
    expect(set(blocked["decision"].get("blocked_assets", [])) == {"WLA", "WLB"},
           "阻断资产正是两件未结遗失物（查清前不能供预约兑现）")

    client.request("POST", "/api/clock/advance", {"to_minute": 70})
    status, p1 = client.request("POST", "/api/reservations/RES-REUSE-1/pickup", {})
    expect(status == 200 and p1["status"] == "picked_up", "分钟 70：RES-REUSE-1 实领 WLC")
    client.request("POST", "/api/clock/advance", {"to_minute": 95})
    status, r1 = client.request("POST", "/api/reservations/RES-REUSE-1/return", {})
    expect(status == 200 and r1["status"] == "completed", "分钟 95：RES-REUSE-1 整组归还，WLC 再次留在 CB")

    status, back_bus = client.request("POST", "/api/shuttles", {
        "shuttle_id": "BUS-BACK", "origin_campus_id": "CB",
        "destination_campus_id": "CA", "depart_minute": 105, "arrive_minute": 115,
        "capacity": 2, "note": "WLC 随返程车回甲总库",
    })
    expect(status == 201, "返程班车 BUS-BACK（乙→甲 105→115）已登记")
    status, reuse2 = client.request("POST", "/api/reservations", {
        "reservation_id": "RES-REUSE-2", "combination_id": "SET-WLC",
        "campus_id": "CA", "start_minute": 125, "end_minute": 145,
    })
    expect(status == 201 and reuse2["status"] == "confirmed"
           and [l["shuttle_id"] for l in reuse2["routes"]["WLC"]] == ["BUS-BACK"],
           "RES-REUSE-2（WLC @甲 [125,145)）规划搭乘 BUS-BACK 从乙回甲")

    client.request("POST", "/api/clock/advance", {"to_minute": 105})
    status, cb = client.request("POST", "/api/shuttles/BUS-BACK/confirm-loading", {})
    expect(status == 200 and cb["confirmed_asset_ids"] == ["WLC"],
           "分钟 105：BUS-BACK 确认实装 WLC（recovered/returned 在库实体均可装车）")
    client.request("POST", "/api/clock/advance", {"to_minute": 115})
    client.request("POST", "/api/shuttles/BUS-BACK/sign", {})
    client.request("POST", "/api/clock/advance", {"to_minute": 125})
    status, p2 = client.request("POST", "/api/reservations/RES-REUSE-2/pickup", {})
    expect(status == 200 and p2["status"] == "picked_up", "分钟 125：WLC 在甲校区被 RES-REUSE-2 实领")
    client.request("POST", "/api/clock/advance", {"to_minute": 145})
    status, r2 = client.request("POST", "/api/reservations/RES-REUSE-2/return", {})
    expect(status == 200 and r2["status"] == "completed", "分钟 145：RES-REUSE-2 归还完成")
    status, wlc_loc = client.request("GET", "/api/assets/WLC/location")
    expect(wlc_loc["location"]["kind"] == "at_campus"
           and wlc_loc["location"]["campus_id"] == "CA",
           "WLC 最终在甲校区总库正常周转库存中（同一预约的归还实体已继续两次领用 + 一趟班车）")
    kinds = [e["kind"] for e in wlc_loc["timeline"]]
    expect(kinds.count("returned") >= 2 and "loaded" in kinds and "signed" in kinds,
           "WLC 位置流水完整保留 遗失接回returned → 复用领还 → 返程装车/签收 链")

    # --------------------------------------------- 情节二：两校线索共同定身份
    step("4. 情节二：丙/丁两校区拾获报告与最大匹配强制认领（A/B 歧义例题）")
    client.request("POST", "/api/clock/advance", {"to_minute": 150})
    status, rpt_cc = client.request("POST", "/api/found-reports", {
        "report_id": "RPT-CC-01", "campus_id": "CC",
        "note": "丙校拾获一件编号磨花砝码，痕迹可能是 WLA 也可能是 WLB",
        "candidates": [
            {"reservation_id": "RES-LOAN", "asset_id": "WLA"},
            {"reservation_id": "RES-LOAN", "asset_id": "WLB"},
        ],
    })
    expect(status == 201 and len(rpt_cc["candidates"]) == 2,
           "丙校区登记 RPT-CC-01：一件独立保管实物，两个非空候选 WLA/WLB")

    status, matching = client.request("GET", "/api/loss/matching")
    expect(matching["max_matching_size"] == 1 and matching["forced_claims"] == [],
           "只有 RPT-CC-01 一份报告时：最大匹配可任选 WLA/WLB，没有可确认的强制认领")
    expect(rpt_cc["confirmable"] is False and rpt_cc["forced_loss_item_id"] is None,
           "报告详情标注 confirmable=false")
    expect_code(client, "POST", "/api/found-reports/RPT-CC-01/confirm-claim",
                {"reservation_id": "RES-LOAN", "asset_id": "WLA"},
                "claim-not-determinable", 409)
    status, wla_open = client.request("GET", "/api/loss-items?asset_id=WLA&status=open")
    expect(len(wla_open) == 1 and wla_open[0]["status"] == "open",
           "歧义确认被拒后 WLA 仍为未结遗失，归属与位置均未改变")

    client.request("POST", "/api/clock/advance", {"to_minute": 152})
    status, rpt_cd = client.request("POST", "/api/found-reports", {
        "report_id": "RPT-CD-01", "campus_id": "CD",
        "note": "丁校拾获一件，编号刻痕与 RES-LOAN 的 WLA 唯一吻合",
        "candidates": [{"reservation_id": "RES-LOAN", "asset_id": "WLA"}],
    })
    expect(status == 201 and len(rpt_cd["candidates"]) == 1,
           "丁校区登记 RPT-CD-01：候选只可能是 WLA")

    status, matching = client.request("GET", "/api/loss/matching")
    expect(matching["max_matching_size"] == 2,
           "两份报告同时存在：最大匹配可同时匹配 2 份报告（满配）")
    forced = {(c["report_id"]): c for c in matching["forced_claims"]}
    expect(set(forced) == {"RPT-CC-01", "RPT-CD-01"},
           "所有最大分配中每份报告的归属都唯一")
    expect(forced["RPT-CD-01"]["asset_id"] == "WLA"
           and forced["RPT-CD-01"]["report_campus_id"] == "CD",
           "强制结论：RPT-CD-01（丁校）→ WLA，即 WLA 的找回去向是丁校区库存")
    expect(forced["RPT-CC-01"]["asset_id"] == "WLB"
           and forced["RPT-CC-01"]["report_campus_id"] == "CC",
           "强制结论：RPT-CC-01（丙校）→ WLB（丙校报告只能在满配中拿 WLB）")

    table("当前可确认的强制认领（GET /api/loss/matching）",
          matching["forced_claims"],
          [("report_id", "拾获报告"), ("report_campus_id", "拾获/入库校区"),
           ("reservation_id", "原预约"), ("class_id", "领用班级"),
           ("asset_id", "确定实体"), ("loss_case_id", "遗失单")])
    table("待辨认报告与候选",
          client.request("GET", "/api/found-reports")[1],
          [("report_id", "报告"), ("campus_id", "拾获校区"), ("status", "状态"),
           ("candidates", "候选（含 forced 标记）")])

    # --------------------------------------------- 重启续办验证
    if restart is not None:
        step("5. 重启后端：同一 SQLite 库重新打开，线索与强制结论不变")
        restart()
        status, health = client.request("GET", "/api/health")
        expect(status == 200 and health["ok"] is True, "重启后健康检查正常")
        status, matching2 = client.request("GET", "/api/loss/matching")
        forced2 = {c["report_id"]: c["asset_id"] for c in matching2["forced_claims"]}
        expect(forced2 == {"RPT-CC-01": "WLB", "RPT-CD-01": "WLA"},
               f"重启后最大匹配与强制认领完全一致（持久化恢复）：{forced2}")
        status, case_open = client.request("GET", "/api/loss-cases/LOSS-DEMO-01")
        expect(case_open["status"] == "open" and case_open["open_item_count"] == 2,
               "重启后遗失单仍为 open、2 件未结，可继续办理认领")
        expect_code(client, "POST", "/api/found-reports/RPT-CC-01/confirm-claim",
                     {"reservation_id": "RES-LOAN", "asset_id": "WLA"},
                     "claim-not-determinable", 409)
    else:
        print("\n  （--base-url 外部模式：跳过进程内重启验证；重启续办由 tests/test_loss.py 覆盖）")

    # --------------------------------------------- 确认认领并入库
    step("6. 按当时有效线索确认认领：WLA 回丁校区，WLB 回丙校区，遗失单办结")
    client.request("POST", "/api/clock/advance", {"to_minute": 155})
    status, claim_cd = client.request("POST", "/api/found-reports/RPT-CD-01/confirm-claim",
                                      {"reservation_id": "RES-LOAN", "asset_id": "WLA"})
    expect(status == 200, "确认 RPT-CD-01 → WLA 成功（服务端按当前线索重新判定强制）")
    expect(claim_cd["claim"]["asset_id"] == "WLA"
           and claim_cd["claim"]["recovered_campus_id"] == "CD"
           and claim_cd["claim"]["recovered_at_minute"] == 155,
           "WLA 于分钟 155 按当前分钟放回丁校区 CD 周转库存")
    expect(claim_cd["claim"]["loss_case_closed"] is False,
           "WLB 仍未找回，遗失单保持 open（一单尚有遗失时保持可查）")

    status, wla_loc = client.request("GET", "/api/assets/WLA/location")
    expect(wla_loc["location"]["kind"] == "at_campus"
           and wla_loc["location"]["campus_id"] == "CD"
           and wla_loc["location"]["status_hint"] == "recovered-to-circulation",
           "WLA 位置 = 丁校区在库（recovered 流水）")
    expect_code(client, "POST", "/api/found-reports/RPT-CD-01/confirm-claim",
                {"reservation_id": "RES-LOAN", "asset_id": "WLA"},
                "report-already-claimed", 409)
    recovered_events = [e for e in wla_loc["timeline"] if e["kind"] == "recovered"]
    expect(len(recovered_events) == 1 and recovered_events[0]["detail"]["report_id"] == "RPT-CD-01",
           "重复确认没有重复入库：WLA 只有一条 recovered 流水")

    status, matching = client.request("GET", "/api/loss/matching")
    expect(matching["forced_by_report"] == {"RPT-CC-01": forced["RPT-CC-01"]["loss_item_id"]},
           "WLA 结清后，RPT-CD-01 退出匹配；RPT-CC-01 仅剩 WLB 有效候选并成为强制认领")

    status, claim_cc = client.request("POST", "/api/found-reports/RPT-CC-01/confirm-claim",
                                      {"reservation_id": "RES-LOAN", "asset_id": "WLB"})
    expect(status == 200, "确认 RPT-CC-01 → WLB 成功")
    expect(claim_cc["claim"]["recovered_campus_id"] == "CC"
           and claim_cc["claim"]["recovered_at_minute"] == 155,
           "WLB 于分钟 155 放回丙校区 CC 周转库存")
    expect(claim_cc["claim"]["loss_case_closed"] is True,
           "全部遗失项找回，遗失单 LOSS-DEMO-01 显示办结（closed）")

    # ------------------------------------------------------------ 7. 总查询
    step("7. 最终查询：遗失未结/已找回去向、报告状态与一屏总览")
    status, final_case = client.request("GET", "/api/loss-cases/LOSS-DEMO-01")
    table("遗失单最终状态", [final_case],
          [("id", "遗失单"), ("status", "状态"), ("registered_at_minute", "登记分钟"),
           ("closed_at_minute", "办结分钟"), ("returned_asset_ids", "已归还"),
           ("lost_asset_ids", "原遗失组"), ("recovered_item_count", "已找回")])
    table("全部遗失项与找回去向",
          client.request("GET", "/api/loss-items")[1],
          [("asset_id", "实体"), ("reservation_id", "原预约"), ("class_id", "领用班级"),
           ("status", "状态"), ("last_known_campus_name", "最后已知校区"),
           ("recovery", "找回去向")])
    table("拾获报告最终状态",
          client.request("GET", "/api/found-reports")[1],
          [("report_id", "报告"), ("campus_id", "拾获校区"), ("status", "状态"),
           ("forced_loss_item_id", "强制遗失项"), ("claim", "认领结果")])

    status, overview = client.request("GET", "/api/loss/overview")
    print("  时钟分钟:", overview["clock_minute"])
    print("  遗失/报告计数:", json.dumps(overview["counts"], ensure_ascii=False))
    expect(overview["counts"] == {
        "loss_cases_total": 1, "loss_cases_open": 0, "loss_cases_closed": 1,
        "loss_items_open": 0, "loss_items_recovered": 2,
        "found_reports_active": 0, "found_reports_withdrawn": 0,
        "found_reports_claimed": 2,
    }, "总览计数：1 单办结、2 件找回、2 份报告已认领")

    status, wlc_final = client.request("GET", "/api/assets/WLC/location")
    status, wla_final = client.request("GET", "/api/assets/WLA/location")
    status, wlb_final = client.request("GET", "/api/assets/WLB/location")
    print("\n  三件砝码最终位置：")
    print(f"    WLC（同单已归还） -> {wlc_final['location']['kind']}@{wlc_final['location']['campus_id']}（继续周转后回甲总库）")
    print(f"    WLA（两校线索共同确定） -> {wla_final['location']['kind']}@{wla_final['location']['campus_id']}（丁校区入库）")
    print(f"    WLB（满配分配确定）     -> {wlb_final['location']['kind']}@{wlb_final['location']['campus_id']}（丙校区入库）")
    expect(wlc_final["location"]["campus_id"] == "CA", "WLC 归宿甲校区")
    expect(wla_final["location"]["campus_id"] == "CD", "WLA 归宿丁校区（两校线索共同确定）")
    expect(wlb_final["location"]["campus_id"] == "CC", "WLB 归宿丙校区")

    report["counts"] = overview["counts"]
    report["final_locations"] = {
        "WLC": wlc_final["location"]["campus_id"],
        "WLA": wla_final["location"]["campus_id"],
        "WLB": wlb_final["location"]["campus_id"],
    }
    print("\n" + "=" * 88)
    print("遗失追索示例全部断言通过 ✔  复跑：./scripts/run_loss_tracing_demo.sh")
    print("可继续手工查询（进程内常驻模式默认 127.0.0.1:8012）：")
    print("  curl -s http://127.0.0.1:8012/api/loss-cases | python3 -m json.tool")
    print("  curl -s http://127.0.0.1:8012/api/loss/matching | python3 -m json.tool")
    print("  curl -s http://127.0.0.1:8012/api/found-reports | python3 -m json.tool")
    print("  curl -s http://127.0.0.1:8012/api/loss-items?status=recovered | python3 -m json.tool")
    print("=" * 88)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="跨校遗失追索可复跑 HTTP 示例")
    parser.add_argument("--base-url", help="连接已运行的服务；不给定则进程内启动")
    parser.add_argument("--db", default=str(ROOT / "data" / "loss_tracing_demo.db"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8012)
    parser.add_argument("--once", action="store_true", help="跑完场景即退出（脚本/CI 用）")
    args = parser.parse_args(argv)

    harness = None
    restart = None
    if args.base_url:
        client = HttpClient(args.base_url)
        print(f"连接外部服务 {args.base_url}（跳过进程内重启验证）")
    else:
        harness = ServerHarness(Path(args.db), args.host, args.port)
        client = HttpClient(f"http://{args.host}:{args.port}")
        print(f"已在进程内启动 Weight Lab HTTP 服务 http://{args.host}:{args.port} "
              f"(db={args.db})")
        restart = harness.restart

    try:
        run_scenario(client, restart=restart)
    except DemoFailure as exc:
        print(f"\n示例失败: {exc}", file=sys.stderr)
        if harness is not None:
            harness.stop()
        return 1

    if harness is not None:
        if not args.once:
            print(f"\n服务继续运行于 http://{args.host}:{args.port}；Ctrl+C 停止。")
            try:
                while True:
                    time.sleep(3600)
            except KeyboardInterrupt:
                pass
        harness.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
