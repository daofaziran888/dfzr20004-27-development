"""货物运单领域服务：关联航次，运单随某航次运输。

新增装船回执与接转状态：

* 装船回执（装船中/已装船）只由原船登记，登记后即视为原船实际接收该票；
* 运单收到接转请求时，通过关联的承运接转交割单校验唯一承运航次；
* 原船签收与接替船签收互斥，同一票不会由两艘船同时履行。
"""
from __future__ import annotations

import re
from typing import Any

from app.services import transfer_rules as rules
from app.services.base import BaseModuleService
from app.store import store

LOAD_ACTIONS = {
    "确认装船", "装船确认", "确认装船回执", "登记装船", "装船登记",
    "开始装船", "装船中", "装载", "确认装载", "装船",
    "confirm_loading", "load", "record_loading",
}
ORIGINAL_SIGN_ACTIONS = {"原船签收", "原船接收", "原承运签收", "original_sign"}
TRANSFER_REQUEST_ACTIONS = {
    "申请接转", "发起接转", "接转申请", "请求接转", "提交接转",
    "request_transfer",
}

# 运单列表里展示的接转/装船相关字段（不改变原有列表字段）。
TRANSFER_VIEW_FIELDS = (
    "承运航次_id", "承运船舶_id", "原承运航次_id", "原承运船舶_id",
    "装船航次_id", "装船状态", "已装重量", "装船时间", "签收状态", "签收时间",
    "接转状态", "接转交割单_id", "最近接转交割单_id", "接替已签收重量",
)


def _split_action(action: str) -> str:
    text = (action or "").strip()
    text = re.sub(r"[0-9]+", "", text)
    for token in ("运单", "票", "manifest", "::", ":", "：", "#"):
        text = text.replace(token, " ")
    return text.strip(" \t-_/\\,，。.、")


class CargoManifestService(BaseModuleService):
    MODULE = "cargo_manifest"
    ENTITY = "运单"
    OPERATION_TERM = "签收运单"
    LIST_FIELDS = ["货物品名", "托运重量", "装货港", "卸货港", "登记编号", "负责人", "生效版本", "备注说明"]
    REQUIRED_FIELDS = ["货物品名", "托运重量", "装货港", "卸货港"]
    STATUS_ORDER = ["草稿", "待确认", "已确认", "已撤回"]
    ACTION_RULES = {
        "签收运单": "已确认",
        "提交确认": "待确认",
        "撤回记录": "已撤回",
        "确认装船": "已确认",
        "原船签收": "已确认",
    }
    NEGATIVE_ACTIONS = []

    REF_FIELDS = ["voyage_id"]

    # ── 登记 ─────────────────────────────────────────────────────

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        entry, missing = super().create_entry(values)
        if entry is None:
            return None, missing
        rules.ensure_manifest_state(entry)
        # 允许在登记时直接带上装船进度，方便模拟岸上已确认装船的场景。
        if values.get("装船状态") or values.get("已装重量") not in (None, ""):
            weight = values.get("已装重量")
            if values.get("装船状态") in (rules.LOADING, rules.LOADED):
                complete = values.get("装船状态") == rules.LOADED
            else:
                complete = True
            manifest, message = rules.record_loading(entry, weight, complete=complete)
            if manifest is None:
                store.rows(self.MODULE).remove(entry)
                return None, [message]
        return entry, []

    # ── 查询 ─────────────────────────────────────────────────────

    def list_entries(self, *args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        for row in store.rows(self.MODULE):
            rules.ensure_manifest_state(row)
        return super().list_entries(*args, **kwargs)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is not None:
            rules.ensure_manifest_state(entry)
        return entry

    def get_load_plans(self, manifest_id: int) -> list[dict[str, Any]]:
        """获取该运单的配载方案。"""
        return [r for r in store.rows("load_plan") if r.get("cargo_manifest_id") == manifest_id]

    def get_discharges(self, manifest_id: int) -> list[dict[str, Any]]:
        """获取该运单的卸货记录。"""
        return [r for r in store.rows("discharge") if r.get("cargo_manifest_id") == manifest_id]

    def get_cargo_damages(self, manifest_id: int) -> list[dict[str, Any]]:
        """获取该运单的货损记录。"""
        return [r for r in store.rows("cargo_damage") if r.get("cargo_manifest_id") == manifest_id]

    def get_transfers(self, manifest_id: int) -> list[dict[str, Any]]:
        """获取与该运单相关的全部接转交割单（含已撤回）。"""
        result = []
        for transfer in store.rows(rules.TRANSFER_MODULE):
            if rules.manifest_item(transfer, manifest_id) is not None:
                result.append(transfer)
        return result

    def transfer_summary(self, manifest_id: int) -> dict[str, Any]:
        entry = self.get_entry(manifest_id)
        if entry is None:
            return {"found": False, "manifest_id": manifest_id}
        summary = rules.manifest_transfer_summary(entry)
        summary["found"] = True
        summary["transfers"] = [
            {
                "transfer_id": transfer.get("id"),
                "status": transfer.get("status"),
                "original_voyage": transfer.get("原承运航次"),
                "replacement_voyage": transfer.get("接替航次"),
                "item_status": (rules.manifest_item(transfer, manifest_id) or {}).get("status"),
            }
            for transfer in self.get_transfers(manifest_id)
        ]
        return summary

    # ── 动作 ─────────────────────────────────────────────────────

    def run_action(
        self,
        entry_id: int,
        action: str,
        *,
        remark: str | None = None,
        values: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, str]:
        entry = store.find(self.MODULE, entry_id)
        if entry is None:
            return None, f"{self.ENTITY} {entry_id} 不存在或已归档"
        rules.ensure_manifest_state(entry)
        base = _split_action(action)

        if base in LOAD_ACTIONS:
            weight = None
            complete = True
            if values:
                if values.get("已装重量") not in (None, ""):
                    weight = values.get("已装重量")
                if values.get("装船状态") in (rules.LOADING, rules.LOADED):
                    complete = values.get("装船状态") == rules.LOADED
                elif values.get("部分装船") or values.get("complete") is False:
                    complete = False
            elif "装船中" in action or "开始装船" in action:
                complete = False
            entry, message = rules.record_loading(entry, weight, complete=complete)
            return entry, message

        if base in ORIGINAL_SIGN_ACTIONS:
            return rules.record_original_sign(entry)

        if base in TRANSFER_REQUEST_ACTIONS:
            return self.request_transfer(entry, values or {})

        return super().run_action(entry_id, action, remark=remark, values=values)

    def request_transfer(
        self,
        manifest: dict[str, Any],
        values: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        """运单收到接转请求：校验唯一承运航次后再交给交割单处理。"""
        manifest_id = int(manifest["id"])
        carrier_id = rules.manifest_carrier_id(manifest)
        if carrier_id is None:
            return None, f"运单 {manifest_id} 没有承运航次，不能接转"
        if rules.active_transfer_for_manifest(manifest_id)[0] is not None:
            return None, f"运单 {manifest_id} 已有未办完的接转交割单"
        if str(manifest.get("装船状态")) in (rules.LOADING, rules.LOADED):
            return None, f"运单 {manifest_id} 已有原船装船回执，不能申请接转"
        if str(manifest.get("签收状态")) != rules.SIGN_NONE:
            return None, f"运单 {manifest_id} 已签收，不能申请接转"

        replacement_id = rules.pick_value(values, rules.REPLACEMENT_VOYAGE_KEYS)
        if replacement_id in (None, ""):
            return None, "接转请求缺少接替航次"
        replacement = rules.find_voyage(replacement_id)
        if replacement is None:
            return None, f"接替航次 {replacement_id} 不存在"
        if int(replacement["id"]) == int(carrier_id):
            return None, "接替航次不能与原承运航次相同"

        transfer_id = rules.pick_value(
            values, ("接转交割单_id", "transfer_id", "cargo_transfer_id"))
        if transfer_id not in (None, ""):
            transfer = rules.find_transfer(transfer_id)
            if transfer is None:
                return None, f"接转交割单 {transfer_id} 不存在"
            item = rules.manifest_item(transfer, manifest_id)
            if item is None:
                return None, f"运单 {manifest_id} 不在接转交割单 {transfer_id} 的接转范围内"
            if rules.as_id(transfer.get("replacement_voyage_id")) != int(replacement["id"]):
                return None, "接替航次与接转交割单不一致"
            if rules.as_id(transfer.get("original_voyage_id")) != int(carrier_id):
                return None, "原承运航次与接转交割单不一致"
        else:
            original = store.find("voyage", carrier_id)
            transfer, reason = self._ensure_transfer(
                manifest, original, replacement, values)
            if transfer is None:
                return None, reason or "无法创建接转交割单"
        rules.mark_manifest_transfer_request(manifest, transfer)
        return manifest, (
            f"运单 {manifest_id} 已提交接转请求，关联承运接转交割单 {transfer.get('id')}"
            f"（原承运航次唯一：{transfer.get('原承运航次')}）"
        )

    def _ensure_transfer(
        self,
        manifest: dict[str, Any],
        original: dict[str, Any] | None,
        replacement: dict[str, Any],
        values: dict[str, Any],
    ) -> tuple[dict[str, Any] | None, str]:
        """按运单请求补登一张草稿交割单，保持单车单票的唯一关系。"""
        from app.services import service_for

        transfer_service = service_for(rules.TRANSFER_MODULE)
        if transfer_service is None:
            return None, "承运接转交割单模块未注册"
        entry, errors = transfer_service.create_entry({
            # 用航次 id 精确定位，避免同编号航次造成歧义。
            "原承运航次": original.get("id") if original else None,
            "接替航次": replacement.get("id"),
            "cargo_manifest_ids": [manifest.get("id")],
            "负责人": values.get("负责人") or "调度员",
            "备注说明": values.get("备注说明") or "运单侧发起接转请求",
        })
        if entry is None:
            return None, "；".join(errors)
        return entry, ""
