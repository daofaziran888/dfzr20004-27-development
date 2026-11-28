"""承运接转交割业务测试。

覆盖任务场景：
* 原船停航后把货物运单交给接替船，逐票可查装船进度与接转范围；
* 调度员提交接转时岸上刚为同一张运单确认装船，接转申请与原船装船回执冲突；
* 一张已出运的票不能由两艘船同时履行（承运航次唯一）；
* 撤销未办完的接转不删除原承运和装船记录；
* 放两票在原船（一票装船中、一票待装），交错装船确认与接转，再撤回未办完的接转，
  核对两条船分别能签收哪些票。
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def _create(module: str, fields: dict) -> dict:
    resp = client.post(f"/api/{module}", json={"values": fields})
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["ok"], data.get("message")
    return data["entry"]


def _get(module: str, entry_id: int) -> dict:
    resp = client.get(f"/api/{module}/{entry_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


def _action(module: str, entry_id: int, action: str, **extra) -> dict:
    resp = client.post(f"/api/{module}/{entry_id}/actions", json={"action": action, **extra})
    assert resp.status_code == 200, resp.text
    return resp.json()


def _pipeline(path: str) -> dict:
    resp = client.get(path)
    assert resp.status_code == 200, resp.text
    return resp.json()


@pytest.fixture()
def fleet() -> dict:
    """两条船、两条航次，原船停航改由接替船承运。"""
    original_vessel = _create("vessel", {
        "船名": "接转测试原船", "船舶类型": "散货船", "载重吨位": "5000吨"})["id"]
    replacement_vessel = _create("vessel", {
        "船名": "接转测试接替船", "船舶类型": "散货船", "载重吨位": "5000吨"})["id"]
    route = _create("route", {
        "起点港": "测试装货港", "终点港": "测试卸货港", "航程公里": "600公里"})["id"]
    original_voyage = _create("voyage", {
        "航次编号": "TRANS-ORI-001", "计划开航": "2026-12-01", "预计到达": "2026-12-05",
        "vessel_id": original_vessel, "route_id": route})["id"]
    replacement_voyage = _create("voyage", {
        "航次编号": "TRANS-REP-001", "计划开航": "2026-12-02", "预计到达": "2026-12-06",
        "vessel_id": replacement_vessel, "route_id": route})["id"]
    _action("voyage", original_voyage, "撤回记录")
    return {
        "route": route,
        "original_voyage": original_voyage,
        "replacement_voyage": replacement_voyage,
        "original_vessel": original_vessel,
        "replacement_vessel": replacement_vessel,
    }


def _manifest(fleet: dict, goods: str, weight: int) -> int:
    return _create("cargo_manifest", {
        "货物品名": goods, "托运重量": str(weight),
        "装货港": "测试装货港", "卸货港": "测试卸货港",
        "voyage_id": fleet["original_voyage"]})["id"]


def _transfer(fleet: dict, manifest_ids: list[int]) -> int:
    entry = _create("cargo_transfer", {
        "原承运航次": str(fleet["original_voyage"]),
        "接替航次": str(fleet["replacement_voyage"]),
        "cargo_manifest_ids": manifest_ids,
    })
    return entry["id"]


# ── 场景 1：提交接转时原船刚确认装船 → 冲突保留原船 ─────────────────

def test_submit_conflicts_with_loading_receipt(fleet):
    manifest_id = _manifest(fleet, "冲突测试煤", 1000)
    transfer_id = _transfer(fleet, [manifest_id])

    # 岸上先为同一张运单确认装船（装船中）
    loaded = _action("cargo_manifest", manifest_id, "确认装船",
                     values={"已装重量": 400, "装船状态": "装船中"})
    assert loaded["ok"], loaded["message"]

    submitted = _action("cargo_transfer", transfer_id, "提交接转")
    assert submitted["ok"], submitted["message"]

    track = _pipeline(f"/api/pipeline/transfer/{transfer_id}/full-track")
    assert track["conflicts"] == [manifest_id]
    assert track["signable"]["replacement_voyage"] == []
    item = next(i for i in track["items"] if i["manifest_id"] == manifest_id)
    assert item["status"] == "冲突保留原船"
    assert item["loading_status"] == "装船中"
    assert item["loaded_weight"] == 400

    # 原船装船回执保留，承运航次仍是原航次
    manifest = _get("cargo_manifest", manifest_id)
    assert manifest["装船状态"] == "装船中"
    assert manifest["已装重量"] == 400
    assert manifest["承运航次_id"] == fleet["original_voyage"]
    assert manifest["接转状态"] == "冲突保留原船"

    # 接替船不能签收冲突票
    denied = _action("cargo_transfer", transfer_id, "接替船签收", remark=str(manifest_id))
    assert not denied["ok"]
    assert "没有待接转运单" in denied["message"] or "不在待接转范围" in denied["message"]


# ── 场景 2：一票已出运不能由两艘船同时履行 ─────────────────────────

def test_one_manifest_only_one_carrier(fleet):
    manifest_id = _manifest(fleet, "唯一承运测试", 800)
    transfer_id = _transfer(fleet, [manifest_id])
    assert _action("cargo_transfer", transfer_id, "提交接转")["ok"]

    # 待接替船签收期间，原船不能同时签收
    signed = _action("cargo_manifest", manifest_id, "原船签收")
    assert not signed["ok"]
    assert "接转" in signed["message"]

    # 接替船签收后，当前承运航次切换为接替航次，原船不能再签收
    ok = _action("cargo_transfer", transfer_id, "接替船签收", remark=str(manifest_id))
    assert ok["ok"], ok["message"]
    manifest = _get("cargo_manifest", manifest_id)
    assert manifest["承运航次_id"] == fleet["replacement_voyage"]
    assert manifest["voyage_id"] == fleet["replacement_voyage"]
    assert manifest["签收状态"] == "接替船已签收"

    again = _action("cargo_manifest", manifest_id, "原船签收")
    assert not again["ok"]
    assert "接替船" in again["message"]

    # 原船签收接口也不能把已签给接替船的票再签回去
    assert _get("cargo_manifest", manifest_id)["签收状态"] == "接替船已签收"


# ── 场景 3：撤销未办完接转不删原承运和装船记录 ─────────────────────

def test_withdraw_keeps_carrier_and_loading_receipt(fleet):
    loaded_id = _manifest(fleet, "已装测试", 700)
    pending_id = _manifest(fleet, "待装测试", 500)
    transfer_id = _transfer(fleet, [loaded_id, pending_id])

    assert _action("cargo_manifest", loaded_id, "确认装船",
                   values={"已装重量": 700})["ok"]
    assert _action("cargo_transfer", transfer_id, "提交接转")["ok"]

    # 提交后待装票处于待接转，已装票冲突保留原船
    before_loaded = _get("cargo_manifest", loaded_id)
    before_pending = _get("cargo_manifest", pending_id)
    assert before_loaded["装船状态"] == "已装船"
    assert before_pending["接转状态"] == "接转申请中"

    withdrawn = _action("cargo_transfer", transfer_id, "撤回接转")
    assert withdrawn["ok"], withdrawn["message"]
    assert _get("cargo_transfer", transfer_id)["status"] == "已撤回"

    after_loaded = _get("cargo_manifest", loaded_id)
    after_pending = _get("cargo_manifest", pending_id)
    # 原承运航次与装船回执一字未改
    assert after_loaded["承运航次_id"] == fleet["original_voyage"]
    assert after_loaded["装船状态"] == "已装船"
    assert after_loaded["已装重量"] == 700
    assert after_loaded["装船航次_id"] == fleet["original_voyage"]
    assert after_pending["承运航次_id"] == fleet["original_voyage"]
    assert after_pending["接转状态"] == "接转已撤回"
    assert after_pending["接转交割单_id"] is None

    # 撤回以后仍可继续办理待运货：原船给待装票装船并签收
    assert _action("cargo_manifest", pending_id, "确认装船",
                   values={"已装重量": 500})["ok"]
    assert _action("cargo_manifest", pending_id, "原船签收")["ok"]
    assert _get("cargo_manifest", pending_id)["签收状态"] == "原船已签收"

    # 接替船不能再签收已撤回的票
    denied = _action("cargo_transfer", transfer_id, "接替船签收", remark=str(pending_id))
    assert not denied["ok"]


# ── 场景 4：两票交错装船与接转，撤回后核对两条船各自可签收的票 ────

def test_interleaved_loading_and_transfer_then_withdraw(fleet):
    started_id = _manifest(fleet, "交错已开始装船", 1000)
    waiting_id = _manifest(fleet, "交错待装", 600)

    # 一票已开始装船，一票待装
    assert _action("cargo_manifest", started_id, "确认装船",
                   values={"已装重量": 200, "装船状态": "装船中"})["ok"]

    transfer_id = _transfer(fleet, [started_id, waiting_id])

    # 交错：先提交接转，再给"待装"那票确认装船（与待接转状态交叉）
    assert _action("cargo_transfer", transfer_id, "提交接转")["ok"]
    # 待装票在原船继续装船，此时原船装船回执与接转申请交叉
    interleaved = _action("cargo_manifest", waiting_id, "确认装船",
                          values={"已装重量": 600})
    assert interleaved["ok"], interleaved["message"]
    assert "冲突" in interleaved["message"]

    track = _pipeline(f"/api/pipeline/transfer/{transfer_id}/full-track")
    # 两票都因装船回执保留原船，接替船暂时无可签收
    assert set(track["conflicts"]) == {started_id, waiting_id}
    assert track["signable"]["replacement_voyage"] == []
    # 原船可签收的票：交错后完成装船的 waiting 票；started 票仍在装船中，装完才可签收
    assert track["signable"]["original_voyage"] == [waiting_id]
    by_id = {item["manifest_id"]: item for item in track["items"]}
    assert by_id[started_id]["loading_status"] == "装船中"
    assert by_id[waiting_id]["loading_status"] == "已装船"
    # 两张票的当前承运航次仍唯一，都是原船
    for manifest_id in (started_id, waiting_id):
        assert _get("cargo_manifest", manifest_id)["承运航次_id"] == fleet["original_voyage"]

    # 撤回未办完的接转
    assert _action("cargo_transfer", transfer_id, "撤回接转")["ok"]
    track = _pipeline(f"/api/pipeline/transfer/{transfer_id}/full-track")
    assert set(track["withdrawn"]) == {started_id, waiting_id}
    assert track["signable"]["replacement_voyage"] == []

    # 撤回后两票仍归原船：started 装完后由原船签收，waiting 直接由原船签收
    assert _action("cargo_manifest", started_id, "确认装船",
                   values={"已装重量": 1000})["ok"]
    original_scope = _pipeline(f"/api/pipeline/voyage/{fleet['original_voyage']}/transfer-scope")
    replacement_scope = _pipeline(
        f"/api/pipeline/voyage/{fleet['replacement_voyage']}/transfer-scope")
    assert set(original_scope["signable_original"]) == {started_id, waiting_id}
    assert replacement_scope["signable_replacement"] == []
    assert replacement_scope["carried_manifests"] == []

    for manifest_id in (started_id, waiting_id):
        signed = _action("cargo_manifest", manifest_id, "原船签收")
        assert signed["ok"], signed["message"]
        manifest = _get("cargo_manifest", manifest_id)
        assert manifest["签收状态"] == "原船已签收"
        assert manifest["装船航次_id"] == fleet["original_voyage"]
        assert manifest["承运航次_id"] == fleet["original_voyage"]


# ── 场景 5：接替船签收之前可查每票实际装船进度与接转范围 ──────────

def test_progress_visible_before_replacement_signs(fleet):
    loaded_id = _manifest(fleet, "进度已装", 900)
    waiting_id = _manifest(fleet, "进度待装", 300)
    transfer_id = _transfer(fleet, [loaded_id, waiting_id])
    assert _action("cargo_manifest", loaded_id, "确认装船",
                   values={"已装重量": 900})["ok"]
    assert _action("cargo_transfer", transfer_id, "提交接转")["ok"]

    track = _pipeline(f"/api/pipeline/transfer/{transfer_id}/full-track")
    by_id = {item["manifest_id"]: item for item in track["items"]}
    assert by_id[loaded_id]["loading_progress"] == "已装船 900"
    assert by_id[loaded_id]["status"] == "冲突保留原船"
    assert by_id[waiting_id]["loading_progress"] == "未装船"
    assert by_id[waiting_id]["status"] == "待接转"
    assert track["scope"]["total"] == 2
    assert track["scope"]["conflict"] == 1
    assert track["scope"]["pending"] == 1

    single = _pipeline(f"/api/pipeline/manifest/{waiting_id}/transfer")
    assert single["transfer_scope"]["transfer_id"] == transfer_id
    assert single["can_sign_by_replacement"] is True
    assert single["can_sign_by_original"] is False


# ── 场景 6：运单侧收到接转请求时校验唯一承运航次 ───────────────────

def test_manifest_transfer_request_creates_unique_link(fleet):
    manifest_id = _manifest(fleet, "请求接转运单", 450)
    requested = _action("cargo_manifest", manifest_id, "申请接转",
                        values={"接替航次": str(fleet["replacement_voyage"])})
    assert requested["ok"], requested["message"]

    manifest = _get("cargo_manifest", manifest_id)
    assert manifest["接转状态"] == "接转申请中"
    transfer_id = manifest["接转交割单_id"]
    assert transfer_id is not None

    transfer = _get("cargo_transfer", transfer_id)
    assert transfer["original_voyage_id"] == fleet["original_voyage"]
    assert transfer["replacement_voyage_id"] == fleet["replacement_voyage"]
    # 运单请求生成的交割单处于草稿，提交后才进入待接转
    assert transfer["status"] == "草稿"
    submitted = _action("cargo_transfer", transfer_id, "提交接转")
    assert submitted["ok"], submitted["message"]

    # 同一票不能同时进入第二张未办完的交割单
    second = client.post("/api/cargo_transfer", json={"values": {
        "原承运航次": str(fleet["original_voyage"]),
        "接替航次": str(fleet["replacement_voyage"]),
        "cargo_manifest_ids": [manifest_id],
    }}).json()
    assert second["ok"] is False
    assert "接转" in second["message"]

    # 接转请求之后原船又确认装船：装船回执优先，明细转冲突保留原船
    conflicted = _action("cargo_manifest", manifest_id, "确认装船",
                         values={"已装重量": 450})
    assert conflicted["ok"], conflicted["message"]
    assert "冲突" in conflicted["message"]
    refreshed = _get("cargo_transfer", transfer_id)
    item = next(i for i in refreshed["items"] if i["manifest_id"] == manifest_id)
    assert item["status"] == "冲突保留原船"
    assert _get("cargo_manifest", manifest_id)["承运航次_id"] == fleet["original_voyage"]


# ── 场景 7：种子示例数据可直接查询两条船的签收范围 ─────────────────

def test_seed_transfer_scenario():
    transfer = _get("cargo_transfer", 1)
    assert transfer["status"] == "待接转"
    track = _pipeline("/api/pipeline/transfer/1/full-track")
    assert track["conflicts"] == [4]
    assert track["signable"]["replacement_voyage"] == [5]
    original_scope = _pipeline("/api/pipeline/voyage/3/transfer-scope")
    assert original_scope["signable_original"] == []
    replacement_scope = _pipeline("/api/pipeline/voyage/4/transfer-scope")
    assert replacement_scope["carried_manifests"] == []
    assert _get("cargo_manifest", 4)["装船状态"] == "装船中"
    assert _get("cargo_manifest", 5)["装船状态"] == "未装船"
