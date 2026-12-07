#!/usr/bin/env python3
"""可复跑的担保账户 + 跨校担保预约 HTTP 示例。

在既有配组 / 班车 / 预约 / 遗失体系上演示新增的“担保额度”子系统，
完整覆盖题目要求的业务样例：

1. **一笔只能找单个账户出资的预约也获得承诺**：
   早先接单的 RES-FLEX（SET-G2，WG04/WG05，每件 6）允许
   GA-SOLO 与 GA-SHARED 两个账户分担；后接单的 RES-GUAR（SET-G3，
   WG01/WG02/WG03，额度 3/4/5）每件都只允许 GA-SOLO 一个账户，
   而 GA-SOLO 总额度恰好 12。联合担保流会把早先未实领的 RES-FLEX
   整体重配到 GA-SHARED（12），于是 RES-GUAR 的 12 全部由
   GA-SOLO 承担并得到 confirmed 承诺——按接单顺序保住实物周转的
   同时也保住担保。
2. **部分交回后从账目核对占用**：
   RES-GUAR 在分钟 40 整组实领时逐件锁定 GA-SOLO 的实际来源；
   分钟 80 办理遗失登记，WG01 已交回（释放其 3 额度），
   WG02/WG03 遗失（继续锁定 4+5=9）。GET /api/guarantee-accounts/GA-SOLO
   可核对：quota=12、未释放实领 locked_used=9、可用 3、
   实领明细只剩 WG02(4)/WG03(5)，WG01 的 3 以 loss-returned 释放。
   随后演示额度下调底线（不得低于 9）、校准停用与拾获线索都不释放；
   两份线索的强制匹配确认找回 WG02/WG03 后，额度才按原账户
   GA-SOLO 逐笔回到账上。

脚本全程只通过真实 HTTP 接口操作；进程内模式会在部分交回核对后
真实重启一次服务（同一 SQLite 库、同一端口），证明重启后账目与
锁定来源可继续办理。

用法：
    python3 examples/guarantee_http_demo.py --once
    ./scripts/run_guarantee_demo.sh
    python3 examples/guarantee_http_demo.py            # 播种并常驻服务
    python3 examples/guarantee_http_demo.py --base-url http://127.0.0.1:8000 --once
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
    print(f"\n{'=' * 92}\n{title}\n{'=' * 92}")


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
            f"实际 HTTP {status}/{code}: {json.dumps(payload, ensure_ascii=False)[:500]}"
        )
    print(f"  ✔ {method} {path} → HTTP {status} {code}（符合预期拒绝）")
    return payload


def _cell(value) -> str:
    if isinstance(value, list):
        if value and all(isinstance(item, dict) and "asset_id" in item for item in value):
            return "[" + ", ".join(
                f"{item['asset_id']}:{item.get('amount', '')}" if "amount" in item
                else str(item["asset_id"]) for item in value) + "]"
        if value and all(isinstance(item, str) for item in value):
            return "[" + ", ".join(value) + "]"
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, dict):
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
        print("  ↻ 服务已恢复：时钟、担保账户、承诺与实领锁定均仍在")

    def stop(self) -> None:
        if self.server is not None:
            self.server.shutdown()
            self.server.server_close()
        if self.thread is not None:
            self.thread.join(timeout=5)


def run_scenario(client: HttpClient, restart=None) -> dict:
    report: dict = {}

    # ------------------------------------------------------------ 0. 建档
    step("0. 建档：班级 / 宽量程课题 / 5 块砝码与精确证据 / 2 个配组 / 3 个校区 / 2 个担保账户")
    status, _ = client.request("POST", "/api/classes",
                              {"class_id": "CLASS-GUAR", "name": "担保额度示范校"})
    expect(status == 201, "班级 CLASS-GUAR 已创建")
    status, _ = client.request("POST", "/api/projects", {
        "class_id": "CLASS-GUAR", "project_id": "PROJ-GUAR", "code": "PROJ-GUAR",
        "name": "担保演示宽量程课题", "min_mass_g": "0", "max_mass_g": "10000",
    })
    expect(status == 201, "课题 PROJ-GUAR 已创建")
    for aid in ("WG01", "WG02", "WG03", "WG04", "WG05"):
        status, _ = client.request("POST", "/api/assets",
                                    {"asset_id": aid, "label": f"100g 教学砝码 {aid}"})
        expect(status == 201, f"砝码 {aid} 已建档")
        status, _ = client.request("POST", "/api/measurements", {
            "measurement_no": f"M-{aid}", "kind": "individual", "asset_id": aid,
            "lower_g": "100", "upper_g": "100",
        })
        expect(status == 201, f"{aid} 精确单重测量 [100,100] 已注册")
    for cid, name in [("CA", "甲校区·总库（出资学校）"),
                      ("CB", "乙校区·使用校区"),
                      ("CC", "丙校区·拾获站")]:
        status, _ = client.request("POST", "/api/campuses", {"campus_id": cid, "name": name})
        expect(status == 201, f"校区 {cid} 已创建")
    for cid, assets in [("SET-G3", ["WG01", "WG02", "WG03"]),
                        ("SET-G2", ["WG04", "WG05"])]:
        status, combo = client.request("POST", "/api/combinations", {
            "class_id": "CLASS-GUAR", "project_id": "PROJ-GUAR",
            "asset_ids": assets, "combination_id": cid, "code": cid,
        })
        expect(status == 201 and combo.get("continuable"),
               f"配组 {cid}（{'/'.join(assets)}）已签发且具备量程资格")

    status, _ = client.request("POST", "/api/circulation/register", {
        "campus_id": "CA",
        "asset_ids": ["WG01", "WG02", "WG03", "WG04", "WG05"],
    })
    expect(status == 201, "5 块砝码在时钟 0 登记于甲校区，加入跨校周转")

    # 各校拿出有限额度开设担保账户（非负整数）。
    status, solo = client.request("POST", "/api/guarantee-accounts", {
        "account_id": "GA-SOLO", "name": "甲校·单账户专属担保线", "quota": 12,
        "note": "本笔样例预约只允许该账户出资",
    })
    expect(status == 201 and solo["quota"] == 12, "担保账户 GA-SOLO 已开设，总额度 12")
    status, shared = client.request("POST", "/api/guarantee-accounts", {
        "account_id": "GA-SHARED", "name": "联校·共享担保线", "quota": 12,
    })
    expect(status == 201 and shared["quota"] == 12, "担保账户 GA-SHARED 已开设，总额度 12")

    status, bus = client.request("POST", "/api/shuttles", {
        "shuttle_id": "BUS-G", "origin_campus_id": "CA",
        "destination_campus_id": "CB", "depart_minute": 10,
        "arrive_minute": 30, "capacity": 5,
        "note": "甲→乙直达车，5 件正好共乘",
    })
    expect(status == 201 and bus["id"] == "BUS-G", "班车 BUS-G（甲→乙 10→30，容量 5）已登记")

    # ------------------------------------------------------------ 1. 担保下单
    step("1. 两笔担保预约按接单顺序下单：灵活单 RF 在前，单账户单 RG 在后")
    status, res_flex = client.request("POST", "/api/reservations", {
        "reservation_id": "RES-FLEX", "combination_id": "SET-G2",
        "campus_id": "CB", "start_minute": 35, "end_minute": 60,
        "guarantees": [
            {"asset_id": "WG04", "amount": 6, "account_ids": ["GA-SOLO", "GA-SHARED"]},
            {"asset_id": "WG05", "amount": 6, "account_ids": ["GA-SOLO", "GA-SHARED"]},
        ],
    })
    expect(status == 201 and res_flex["status"] == "confirmed",
           "早先接单的 RES-FLEX（每件需 6，两账户可分担）获得承诺")

    status, res_guar = client.request("POST", "/api/reservations", {
        "reservation_id": "RES-GUAR", "combination_id": "SET-G3",
        "campus_id": "CB", "start_minute": 40, "end_minute": 80,
        "guarantees": [
            {"asset_id": "WG01", "amount": 3, "account_ids": ["GA-SOLO"]},
            {"asset_id": "WG02", "amount": 4, "account_ids": ["GA-SOLO"]},
            {"asset_id": "WG03", "amount": 5, "account_ids": ["GA-SOLO"]},
        ],
    })
    expect(status == 201 and res_guar["status"] == "confirmed",
           "只能找 GA-SOLO 单个账户出资的 RES-GUAR 也获得承诺（足额担保）")
    expect(res_guar["guarantee"]["total_required_amount"] == 12,
           "RES-GUAR 逐件正整数额度合计 12（3+4+5）")

    status, accounts = client.request("GET", "/api/guarantee-accounts")
    table("担保账目：承诺未领（planned）占用在下单后的分布", accounts,
          [("account_id", "账户"), ("name", "名称"), ("quota", "总额度"),
           ("locked_used", "未释放实领"), ("committed_used", "仍承诺未领"),
           ("available_quota", "可用"), ("committed_details", "承诺明细")])
    ga_solo = next(a for a in accounts if a["account_id"] == "GA-SOLO")
    ga_shared = next(a for a in accounts if a["account_id"] == "GA-SHARED")
    expect(ga_solo["committed_used"] == 12 and ga_solo["locked_used"] == 0
           and ga_solo["available_quota"] == 0,
           "GA-SOLO：仍承诺未领 12（全部来自 RES-GUAR），额度恰好占满")
    expect(sorted((d["reservation_id"], d["asset_id"], d["amount"])
                  for d in ga_solo["committed_details"])
           == [("RES-GUAR", "WG01", 3), ("RES-GUAR", "WG02", 4), ("RES-GUAR", "WG03", 5)],
           "GA-SOLO 的承诺明细逐件锁定为 RES-GUAR 的 WG01=3/WG02=4/WG03=5")
    expect(ga_shared["committed_used"] == 12
           and sorted((d["reservation_id"], d["asset_id"], d["amount"])
                      for d in ga_shared["committed_details"])
           == [("RES-FLEX", "WG04", 6), ("RES-FLEX", "WG05", 6)],
           "联合担保重配：未实领的 RES-FLEX 整体改由 GA-SHARED 出资 12，"
           "把 GA-SOLO 让给唯一需要它的 RES-GUAR")

    table("RES-GUAR 逐件担保来源（承诺阶段）",
          [{"asset_id": i["asset_id"], "required": i["required_amount"],
            "allowed": ",".join(i["allowed_account_ids"]),
            "state": i["state"],
            "sources": ", ".join(f"{a['account_id']}={a['amount']}"
                                 for a in i["allocations"])}
           for i in res_guar["guarantee"]["items"]],
          [("asset_id", "砝码"), ("required", "所需额度"), ("allowed", "允许账户"),
           ("state", "状态"), ("sources", "承诺来源")])

    # ------------------------------------------------------------ 2. 实物交接
    step("2. 执行班车链与整组实领：承诺来源在实领时逐件锁定，此后不能换账")
    client.request("POST", "/api/clock/advance", {"to_minute": 10})
    status, loaded = client.request("POST", "/api/shuttles/BUS-G/confirm-loading", {})
    expect(status == 200 and set(loaded["confirmed_asset_ids"])
           == {"WG01", "WG02", "WG03", "WG04", "WG05"},
           "分钟 10：BUS-G 确认实装 5 件砝码")
    client.request("POST", "/api/clock/advance", {"to_minute": 30})
    status, signed = client.request("POST", "/api/shuttles/BUS-G/sign", {})
    expect(status == 200 and signed["receipt"]["signed_at_minute"] == 30,
           "分钟 30：BUS-G 在计划到达分钟由乙校区整车签收，5 件到齐")

    client.request("POST", "/api/clock/advance", {"to_minute": 35})
    status, pickup_flex = client.request("POST", "/api/reservations/RES-FLEX/pickup", {})
    expect(status == 200 and pickup_flex["status"] == "picked_up",
           "分钟 35：RES-FLEX 整组实领 WG04/WG05")
    expect(pickup_flex["guarantee_lock"]["account_amounts"] == {"GA-SHARED": 12},
           "RES-FLEX 实领锁定：WG04/WG05 的担保来源固定为 GA-SHARED 各 6")

    client.request("POST", "/api/clock/advance", {"to_minute": 40})
    status, pickup_guar = client.request("POST", "/api/reservations/RES-GUAR/pickup", {})
    expect(status == 200 and pickup_guar["status"] == "picked_up",
           "分钟 40：RES-GUAR 整组到齐并实领 WG01/WG02/WG03")
    expect(pickup_guar["guarantee_lock"]["account_amounts"] == {"GA-SOLO": 12},
           "RES-GUAR 实领逐件锁定实际来源：GA-SOLO 占用 3+4+5=12，此后不能换账")

    status, ga_solo_now = client.request("GET", "/api/guarantee-accounts/GA-SOLO")
    expect(ga_solo_now["locked_used"] == 12 and ga_solo_now["committed_used"] == 0,
           "实领后 GA-SOLO：未释放实领 12，仍承诺未领 0（承诺转实领锁定）")

    expect_code(client, "POST", "/api/guarantee-accounts/GA-SOLO/quota",
                {"quota": 5}, "guarantee-quota-below-locked", 409)

    client.request("POST", "/api/clock/advance", {"to_minute": 60})
    status, ret_flex = client.request("POST", "/api/reservations/RES-FLEX/return", {})
    expect(status == 200 and ret_flex["status"] == "completed",
           "分钟 60：RES-FLEX 到结束分钟整组实还（普通预约/普通担保走整组释放）")
    expect(ret_flex["guarantee_release"]["released_amount"] == 12
           and ret_flex["guarantee_release"]["release_reason"] == "whole-return",
           "普通实还一次性释放 RES-FLEX 整组担保 12（GA-SHARED）")
    status, ga_shared_after = client.request("GET", "/api/guarantee-accounts/GA-SHARED")
    expect(ga_shared_after["locked_used"] == 0
           and len(ga_shared_after["released_details"]) == 2,
           "GA-SHARED 账目：实领占用清零，留下 WG04/WG05 两条 whole-return 释放明细")

    # ------------------------------------------------------------ 3. 部分交回
    step("3. 规定情节：分钟 80 部分交回（WG01 归还，WG02/WG03 遗失），从账目核对占用")
    client.request("POST", "/api/clock/advance", {"to_minute": 80})
    status, ga_before_loss = client.request("GET", "/api/guarantee-accounts/GA-SOLO")
    expect(ga_before_loss["locked_used"] == 12,
           "仅到达计划结束分钟、尚未办理交接：GA-SOLO 实领占用仍为 12（结束分钟不解除）")

    status, loss_case = client.request("POST", "/api/loss-cases", {
        "reservation_id": "RES-GUAR", "loss_case_id": "LOSS-GUAR-01",
        "returned_asset_ids": ["WG01"],
        "lost_asset_ids": ["WG02", "WG03"],
        "note": "库管接回 WG01；WG02/WG03 随使用校区遗失登记",
    })
    expect(status in (200, 201) and loss_case["id"] == "LOSS-GUAR-01",
           "遗失登记成功：归还组 {WG01} + 遗失组 {WG02,WG03} 精确覆盖实领清单")
    expect(loss_case["guarantee_release"]["released_amount"] == 3
           and loss_case["guarantee_release"]["items"][0]["asset_id"] == "WG01",
           "遗失登记只释放已交回实体 WG01 的担保 3（loss-returned）；遗失组继续锁定")

    status, ga_ledger = client.request("GET", "/api/guarantee-accounts/GA-SOLO")
    table("★ 账目核对：部分交回后 GA-SOLO 的总额度与未释放实领明细",
          [ga_ledger],
          [("account_id", "账户"), ("quota", "总额度"),
           ("locked_used", "未释放实领"), ("committed_used", "仍承诺未领"),
           ("used_total", "合计占用"), ("available_quota", "可用额度"),
           ("locked_details", "未释放实领明细"), ("released_details", "已释放明细")])
    expect(ga_ledger["quota"] == 12, "GA-SOLO 总额度仍为 12")
    expect(ga_ledger["locked_used"] == 9, "未释放的实领担保 = 4(WG02) + 5(WG03) = 9")
    expect(ga_ledger["committed_used"] == 0, "没有仍承诺未领的担保")
    expect(ga_ledger["available_quota"] == 3, "账目可用额度 = 12 - 9 = 3")
    expect(sorted((d["asset_id"], d["amount"], d["reservation_id"])
                   for d in ga_ledger["locked_details"])
           == [("WG02", 4, "RES-GUAR"), ("WG03", 5, "RES-GUAR")],
           "未释放实领明细逐件可查：RES-GUAR/WG02=4、RES-GUAR/WG03=5")
    expect([(d["asset_id"], d["amount"], d["release_reason"], d["released_at_minute"])
            for d in ga_ledger["released_details"]]
           == [("WG01", 3, "loss-returned", 80)],
           "释放明细：WG01 的 3 于分钟 80 以 loss-returned 回到 GA-SOLO 额度")

    status, res_guar_after = client.request("GET", "/api/reservations/RES-GUAR")
    table("RES-GUAR 逐件担保来源与释放情况（部分交回后）",
          [{"asset_id": i["asset_id"], "required": i["required_amount"],
            "state": i["state"],
            "sources": ", ".join(
                f"{a['account_id']}={a['amount']}/{a['phase']}"
                + (f"/{a['release_reason']}@{a['released_at_minute']}"
                   if a["phase"] == "released" else "")
                for a in i["allocations"])}
           for i in res_guar_after["guarantee"]["items"]],
          [("asset_id", "砝码"), ("required", "所需"), ("state", "担保状态"),
           ("sources", "来源/阶段/释放")])
    states = {i["asset_id"]: i["state"] for i in res_guar_after["guarantee"]["items"]}
    expect(states == {"WG01": "released", "WG02": "locked", "WG03": "locked"},
           "预约查询可见逐件释放情况：WG01 已释放，WG02/WG03 仍锁定原账户")

    # 校准停用不解除实领占用。
    status, _ = client.request("POST", "/api/calibration-events", {
        "asset_id": "WG02", "event_type": "expired",
        "occurred_at": "2026-12-07T09:00:00Z", "due_date": "2026-12-01",
        "note": "演示：校准停用只暂停配组资格，不解除实领担保",
    })
    expect(status == 201, "WG02 校准到期事件已登记（配组随之暂停重排）")
    status, ga_cal = client.request("GET", "/api/guarantee-accounts/GA-SOLO")
    expect(ga_cal["locked_used"] == 9, "校准停用后 GA-SOLO 实领占用仍为 9（不解除）")

    # 额度下调底线随未释放实领变化：8 被拒，9（恰好底线）允许并立即重排。
    expect_code(client, "POST", "/api/guarantee-accounts/GA-SOLO/quota",
                {"quota": 8}, "guarantee-quota-below-locked", 409)
    status, cut9 = client.request("POST", "/api/guarantee-accounts/GA-SOLO/quota",
                                  {"quota": 9, "reason": "部分交回后把额度压到实领底线"})
    expect(status == 200 and cut9["quota"] == 9
           and cut9["locked_used"] == 9 and cut9["available_quota"] == 0,
           "额度调整为 9（= 未释放实领底线）成功并立即触发重排；账目占用 9/9")

    # ------------------------------------------------------------ 4. 重启
    if restart is not None:
        step("4. 重启后端：同一 SQLite 库重新打开，担保账目与锁定来源不变")
        restart()
        status, health = client.request("GET", "/api/health")
        expect(status == 200 and health["ok"] is True, "重启后健康检查正常")
        status, ga_reboot = client.request("GET", "/api/guarantee-accounts/GA-SOLO")
        expect(ga_reboot["quota"] == 9 and ga_reboot["locked_used"] == 9
               and sorted(d["asset_id"] for d in ga_reboot["locked_details"]) == ["WG02", "WG03"],
               "重启后账目可查：额度 9、实领锁定 WG02/WG03 共 9，无重复占用/释放")
        status, res_reboot = client.request("GET", "/api/reservations/RES-GUAR")
        expect(res_reboot["guarantee"]["commitment_state"] == "locked",
               "重启后 RES-GUAR 的逐件锁定担保与释放情况完整保留")

    # ------------------------------------------------------------ 5. 线索与找回
    step("5. 拾获线索不释放；两校线索强制认领确认找回后，额度回到原担保账户")
    client.request("POST", "/api/clock/advance", {"to_minute": 90})
    status, rpt_cc = client.request("POST", "/api/found-reports", {
        "report_id": "RPT-G-CC", "campus_id": "CC",
        "note": "丙校拾到编号磨花的一件，可能是 WG02 或 WG03",
        "candidates": [
            {"reservation_id": "RES-GUAR", "asset_id": "WG02"},
            {"reservation_id": "RES-GUAR", "asset_id": "WG03"},
        ],
    })
    expect(status == 201 and rpt_cc["status"] == "active", "丙校歧义报告 RPT-G-CC 已登记")
    status, ga_clue = client.request("GET", "/api/guarantee-accounts/GA-SOLO")
    expect(ga_clue["locked_used"] == 9, "出现拾获线索（仅报告）不解除实领占用，仍为 9")
    status, matching1 = client.request("GET", "/api/loss/matching")
    expect(matching1["forced_by_report"].get("RPT-G-CC") is None,
           "单份歧义报告没有强制结论（WG02/WG03 都可能），不可确认")
    expect_code(client, "POST", "/api/found-reports/RPT-G-CC/confirm-claim",
                {"reservation_id": "RES-GUAR", "asset_id": "WG02"},
                "claim-not-determinable", 409)
    status, ga_reject = client.request("GET", "/api/guarantee-accounts/GA-SOLO")
    expect(ga_reject["locked_used"] == 9, "被拒的错配认领不写任何状态，账目仍为 9")

    status, rpt_cb = client.request("POST", "/api/found-reports", {
        "report_id": "RPT-G-CB", "campus_id": "CB",
        "note": "乙校拾到一件编号清晰为 WG02",
        "candidates": [{"reservation_id": "RES-GUAR", "asset_id": "WG02"}],
    })
    expect(status == 201, "乙校唯一候选报告 RPT-G-CB（仅 WG02）已登记")
    status, loss_items = client.request("GET", "/api/loss-items?reservation_id=RES-GUAR")
    loss_id = {(it["asset_id"]): it["id"] for it in loss_items}
    status, matching2 = client.request("GET", "/api/loss/matching")
    expect(matching2["max_matching_size"] == 2,
           "两份报告的最大匹配基数 K=2")
    expect(matching2["forced_by_report"]["RPT-G-CB"] == loss_id["WG02"]
           and matching2["forced_by_report"]["RPT-G-CC"] == loss_id["WG03"],
           "强制分配：RPT-G-CB→WG02（入乙校区）、RPT-G-CC→WG03（入丙校区）")

    status, claim_w2 = client.request(
        "POST", "/api/found-reports/RPT-G-CB/confirm-claim",
        {"reservation_id": "RES-GUAR", "asset_id": "WG02"})
    expect(status == 200 and claim_w2["claim"]["recovered_campus_id"] == "CB",
           "分钟 90：RPT-G-CB 强制认领 WG02 成功，实体入乙校区库存")
    expect(claim_w2["guarantee_release"]["released_amount"] == 4
           and claim_w2["guarantee_release"]["release_reason"] == "loss-recovered",
           "WG02 确认找回才释放其锁定担保 4（loss-recovered），账户仍是原 GA-SOLO")
    status, ga_w2 = client.request("GET", "/api/guarantee-accounts/GA-SOLO")
    expect(ga_w2["locked_used"] == 5
           and [d["asset_id"] for d in ga_w2["locked_details"]] == ["WG03"],
           "GA-SOLO 剩余未释放实领仅 WG03=5")

    status, claim_w3 = client.request(
        "POST", "/api/found-reports/RPT-G-CC/confirm-claim",
        {"reservation_id": "RES-GUAR", "asset_id": "WG03"})
    expect(status == 200 and claim_w3["claim"]["recovered_campus_id"] == "CC"
           and claim_w3["claim"]["loss_case_closed"] is True,
           "RPT-G-CC 强制认领 WG03 成功（入丙校区），遗失单 LOSS-GUAR-01 办结")
    status, ga_final = client.request("GET", "/api/guarantee-accounts/GA-SOLO")
    expect(ga_final["locked_used"] == 0 and ga_final["committed_used"] == 0
           and ga_final["quota"] == 9 and ga_final["available_quota"] == 9,
           "全部遗失项找回后 GA-SOLO 实领占用清零，9 额度全部可用")
    final_reasons = {(d["asset_id"], d["amount"], d["release_reason"], d["account_id"])
                     for d in ga_final["released_details"]}
    expect(final_reasons == {
        ("WG01", 3, "loss-returned", "GA-SOLO"),
        ("WG02", 4, "loss-recovered", "GA-SOLO"),
        ("WG03", 5, "loss-recovered", "GA-SOLO"),
    }, "三笔担保都回到该次实领的原担保账户 GA-SOLO，释放原因与金额完整可查")

    status, res_final = client.request("GET", "/api/reservations/RES-GUAR")
    expect(res_final["guarantee"]["commitment_state"] == "released"
           and all(i["state"] == "released" for i in res_final["guarantee"]["items"]),
           "从预约可查：承诺、逐件担保来源与全部释放情况均已闭环")

    # ------------------------------------------------------------ 6. 总览
    step("6. 账目与总览查询")
    status, all_accounts = client.request("GET", "/api/guarantee-accounts")
    table("全部担保账户最终账目（列表视图）", all_accounts,
          [("account_id", "账户"), ("quota", "总额度"),
           ("locked_used", "未释放实领"), ("committed_used", "承诺未领"),
           ("available_quota", "可用"), ("locked_detail_count", "实领明细数"),
           ("committed_detail_count", "承诺明细数")])
    status, ga_solo_detail = client.request("GET", "/api/guarantee-accounts/GA-SOLO")
    table("GA-SOLO 完整账目（含释放历史）",
          [{"asset_id": d["asset_id"], "amount": d["amount"],
            "phase": d["phase"] if "phase" in d else "released",
            "release_reason": d["release_reason"],
            "released_at_minute": d["released_at_minute"]}
           for d in ga_solo_detail["released_details"]],
          [("asset_id", "砝码"), ("amount", "额度"), ("release_reason", "释放原因"),
           ("released_at_minute", "释放分钟")])
    status, overview = client.request("GET", "/api/guarantee/overview")
    print("  担保总览:", json.dumps(overview["totals"], ensure_ascii=False))
    status, allocs = client.request("GET", "/api/guarantee-allocations")
    table("全部担保占用流水（按预约/砝码/账户）", allocs,
          [("reservation_id", "预约"), ("asset_id", "砝码"),
           ("account_id", "账户"), ("amount", "额度"), ("phase", "阶段"),
           ("release_reason", "释放原因"), ("released_at_minute", "释放分钟")])

    report["ga_solo_final"] = {
        "quota": ga_final["quota"], "locked_used": ga_final["locked_used"],
        "released": [(d["asset_id"], d["amount"], d["release_reason"])
                    for d in ga_final["released_details"]],
    }
    print("\n" + "=" * 92)
    print("担保业务样例全部断言通过 ✔  复跑：./scripts/run_guarantee_demo.sh")
    print("可继续手工查询（进程内常驻模式默认 127.0.0.1:8013）：")
    print("  curl -s http://127.0.0.1:8013/api/guarantee-accounts | python3 -m json.tool")
    print("  curl -s http://127.0.0.1:8013/api/guarantee-accounts/GA-SOLO | python3 -m json.tool")
    print("  curl -s http://127.0.0.1:8013/api/reservations/RES-GUAR | python3 -m json.tool")
    print("  curl -s 'http://127.0.0.1:8013/api/guarantee-allocations?reservation_id=RES-GUAR' | python3 -m json.tool")
    print("=" * 92)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="担保账户与跨校担保预约可复跑 HTTP 示例")
    parser.add_argument("--base-url", help="连接已运行的服务；不给定则进程内启动")
    parser.add_argument("--db", default=str(ROOT / "data" / "guarantee_demo.db"))
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8013)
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
