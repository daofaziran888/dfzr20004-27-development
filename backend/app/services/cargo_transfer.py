"""承运接转交割单领域服务：原船停航后把未装船运单交给接替船。

状态流：草稿 → 待接转 → 交割中 → 已完成；待接转/交割中可撤回为已撤回。

关键约束：
* 一张运单同时只能有一张未办完的接转交割单，且只能有一个当前承运航次；
* 提交接转时若原船已经装船（装船中/已装船），该票转为「冲突保留原船」，不进入接替船签收范围；
* 接替船签收前，运单仍由原航次承运；签收后才切换承运航次；
* 撤回接转只释放待接转明细，不删除原承运航次、装船回执和已签收结果。
"""
from __future__ import annotations

import re
from typing import Any

from app.services import transfer_rules as rules
from app.services.base import BaseModuleService
from app.store import store

SUBMIT_ACTIONS = {
    "提交接转", "提交交割", "提交确认", "发起接转", "申请接转",
    "提交承运接转", "submit", "submit_transfer", "confirm",
}
WITHDRAW_ACTIONS = {
    "撤回接转", "撤销接转", "撤回记录", "撤销交割", "撤销承运接转",
    "withdraw", "cancel_transfer", "revoke",
}
SIGN_ACTIONS = {
    "接替船签收", "接替签收", "接替船接收", "签收接转",
    "接替船签收全部", "sign", "sign_by_replacement", "replacement_sign",
}
COMPLETE_ACTIONS = {
    "完成交割", "确认交割", "完成接转", "complete", "complete_transfer",
}


def _split_action(action: str) -> tuple[str, bool]:
    """把「接替船签收:4」拆成基础动作与是否全部签收。"""
    text = (action or "").strip()
    bulk = "全部" in text or "all" in text.casefold()
    base = re.sub(r"[0-9]+", "", text)
    for token in ("全部", "运单", "票", "manifest", "::", ":", "：", "#"):
        base = base.replace(token, " ")
    base = re.sub(r"(?i)\ball\b", " ", base)
    base = base.strip(" \t-_/\\,，。.、")
    return base, bulk


def _target_ids(action: str, remark: str | None, values: dict[str, Any] | None) -> list[int]:
    """从动作、备注或请求值里提取目标运单 id。"""
    raw: list[Any] = []
    for source in (action, remark or ""):
        raw.extend(re.findall(r"[0-9]+", source))
    for key in (
        "manifest_id", "cargo_manifest_id", "manifest_ids", "cargo_manifest_ids",
        "运单id", "运单_id", "运单编号", "接转运单",
    ):
        if values and values.get(key) not in (None, "", []):
            value = values[key]
            if isinstance(value, (list, tuple, set)):
                raw.extend(value)
            else:
                raw.append(value)
    ids: list[int] = []
    for value in raw:
        try:
            number = int(str(value).strip())
        except (TypeError, ValueError):
            continue
        if number not in ids:
            ids.append(number)
    return ids


class CargoTransferService(BaseModuleService):
    MODULE = "cargo_transfer"
    ENTITY = "承运接转交割单"
    OPERATION_TERM = "提交接转"
    LIST_FIELDS = [
        "原承运航次", "接替航次", "原承运船舶", "接替船舶", "接转范围",
        "装船进度", "接替签收进度", "登记编号", "负责人", "生效版本", "备注说明",
    ]
    REQUIRED_FIELDS = ["原承运航次", "接替航次"]
    STATUS_ORDER = ["草稿", "待接转", "交割中", "已完成", "已撤回"]
    ACTION_RULES = {
        "提交接转": "待接转",
        "提交确认": "待接转",
        "撤回接转": "已撤回",
        "撤回记录": "已撤回",
        "完成交割": "已完成",
    }
    NEGATIVE_ACTIONS = ["撤回接转", "撤回记录"]
    REF_FIELDS = [
        "original_voyage_id", "replacement_voyage_id",
        "original_vessel_id", "replacement_vessel_id",
    ]

    # ── 登记 ─────────────────────────────────────────────────────

    def list_entries(self, *args: Any, **kwargs: Any) -> tuple[list[dict[str, Any]], int]:
        for row in store.rows(self.MODULE):
            rules.refresh_transfer_summary(row)
        return super().list_entries(*args, **kwargs)

    def get_entry(self, entry_id: int) -> dict[str, Any] | None:
        entry = store.find(self.MODULE, entry_id)
        if entry is not None:
            rules.refresh_transfer_summary(entry)
        return entry

    def create_entry(self, values: dict[str, Any]) -> tuple[dict[str, Any] | None, list[str]]:
        original = rules.find_voyage(rules.pick_value(values, rules.ORIGINAL_VOYAGE_KEYS))
        replacement = rules.find_voyage(rules.pick_value(values, rules.REPLACEMENT_VOYAGE_KEYS))
        errors: list[str] = []
        if original is None:
            errors.append("原承运航次不存在")
        if replacement is None:
            errors.append("接替航次不存在")
        if errors:
            return None, errors

        assert original is not None and replacement is not None
        if int(original["id"]) == int(replacement["id"]):
            return None, ["接替航次不能与原承运航次相同"]

        original_vessel = rules.vessel_of_voyage(original)
        replacement_vessel = rules.vessel_of_voyage(replacement)
        if original_vessel is not None and replacement_vessel is not None:
            if int(original_vessel["id"]) == int(replacement_vessel["id"]):
                return None, ["接替船不能与原船相同"]

        manifest_ids = rules.manifest_ids_in(values)
        if not manifest_ids:
            return None, ["接转范围缺少货物运单"]

        for manifest_id in manifest_ids:
            manifest = rules.find_manifest(manifest_id)
            if manifest is None:
                return None, [f"运单 {manifest_id} 不存在"]
            rules.ensure_manifest_state(manifest)
            carrier_id = rules.manifest_carrier_id(manifest)
            if carrier_id != int(original["id"]):
                carrier = store.find("voyage", carrier_id) if carrier_id else None
                carrier_no = carrier.get("航次编号") if carrier else carrier_id
                return None, [
                    f"运单 {manifest_id} 当前由航次 {carrier_no} 承运，不能接转到本单"
                ]
            if rules.has_other_open_transfer(manifest_id, None):
                return None, [f"运单 {manifest_id} 已在其他未办完的接转交割单中"]
            sign_state = str(manifest.get("签收状态") or rules.SIGN_NONE)
            if sign_state != rules.SIGN_NONE:
                return None, [f"运单 {manifest_id} 已签收，不能再接转"]
            # 已装船/装船中的票仍允许放入接转单备查，提交时按装船回执判冲突。

        rows = store.rows(self.MODULE)
        transfer_id = max((int(row.get("id", 0)) for row in rows), default=0) + 1
        original_vessel_id = original_vessel.get("id") if original_vessel else None
        replacement_vessel_id = replacement_vessel.get("id") if replacement_vessel else None
        entry: dict[str, Any] = {
            "id": transfer_id,
            "status": rules.TRANSFER_DRAFT,
            "pending": True,
            "abnormal": False,
            "original_voyage_id": int(original["id"]),
            "replacement_voyage_id": int(replacement["id"]),
            "original_vessel_id": original_vessel_id,
            "replacement_vessel_id": replacement_vessel_id,
            "原承运航次": str(original.get("航次编号") or original["id"]),
            "接替航次": str(replacement.get("航次编号") or replacement["id"]),
            "原承运船舶": original_vessel.get("船名") if original_vessel else "—",
            "接替船舶": replacement_vessel.get("船名") if replacement_vessel else "—",
            "原航次状态": original.get("status", ""),
            "接转范围": "",
            "装船进度": "",
            "接替签收进度": "",
            "登记编号": values.get("登记编号") or f"TRAN-{transfer_id:04d}",
            "负责人": values.get("负责人") or "调度员",
            "生效版本": values.get("生效版本") or "v1.0",
            "备注说明": values.get("备注说明") or "",
            "登记时间": rules.now_text(),
            "提交时间": "",
            "撤回时间": "",
            "items": [],
        }
        for manifest_id in manifest_ids:
            manifest = rules.find_manifest(manifest_id)
            assert manifest is not None
            rules.ensure_manifest_state(manifest)
            entry["items"].append({
                "manifest_id": manifest_id,
                "manifest_no": manifest.get("登记编号", ""),
                "goods": manifest.get("货物品名", ""),
                "declared_weight": rules.weight_text(manifest.get("托运重量")),
                "status": rules.ITEM_PENDING_SUBMIT,
                "reason": "",
                "previous_status": "",
                "snapshot_loading_status": manifest.get("装船状态", rules.LOAD_NONE),
                "snapshot_loaded_weight": rules.weight_text(manifest.get("已装重量")),
                "snapshot_loading_progress": rules.loading_progress(manifest),
                "requested_at": "",
                "signed_at": "",
                "signed_weight": 0,
                "signed_vessel": "",
                "conflict_at": "",
            })
        rules.refresh_transfer_summary(entry)
        rows.append(entry)
        return entry, []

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
        base, bulk = _split_action(action)

        if base in SUBMIT_ACTIONS or base in WITHDRAW_ACTIONS or base in SIGN_ACTIONS:
            if base in SUBMIT_ACTIONS:
                return self.submit(entry)
            if base in WITHDRAW_ACTIONS:
                return self.withdraw(entry)
            return self.sign_items(entry, _target_ids(action, remark, values), bulk=bulk)

        if base in COMPLETE_ACTIONS:
            return self.complete(entry)

        return super().run_action(entry_id, action)

    # ── 提交 / 撤回 / 签收 ────────────────────────────────────────

    def submit(self, transfer: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if transfer.get("status") != rules.TRANSFER_DRAFT:
            return None, "只有草稿状态的接转交割单可以提交"
        items = rules.transfer_items(transfer)
        if not items:
            return None, "接转范围为空，不能提交"

        original_id = rules.as_id(transfer.get("original_voyage_id"))
        conflicts = 0
        pending = 0
        for item in items:
            if item.get("status") != rules.ITEM_PENDING_SUBMIT:
                continue
            manifest = rules.find_manifest(item.get("manifest_id"))
            if manifest is None:
                item["status"] = rules.ITEM_CONFLICT
                item["reason"] = "运单不存在，无法接转"
                item["conflict_at"] = rules.now_text()
                conflicts += 1
                continue
            rules.ensure_manifest_state(manifest)
            item["snapshot_loading_status"] = manifest.get("装船状态", rules.LOAD_NONE)
            item["snapshot_loaded_weight"] = rules.weight_text(manifest.get("已装重量"))
            item["snapshot_loading_progress"] = rules.loading_progress(manifest)

            reason = ""
            carrier_id = rules.manifest_carrier_id(manifest)
            if carrier_id != original_id:
                reason = "运单当前承运航次已变化，不能接转"
            elif rules.has_other_open_transfer(int(manifest["id"]), int(transfer["id"])):
                reason = "运单已在其他未办完的接转交割单中"
            elif str(manifest.get("装船状态")) in (rules.LOADING, rules.LOADED):
                reason = "原船已有装船回执，接转申请与原船装船冲突，保留原船"
            elif str(manifest.get("签收状态")) != rules.SIGN_NONE:
                reason = "运单已签收，不能再接转"

            if reason:
                item["previous_status"] = item.get("status")
                item["status"] = rules.ITEM_CONFLICT
                item["reason"] = reason
                item["conflict_at"] = rules.now_text()
                rules.mark_manifest_conflict(manifest, transfer, reason)
                conflicts += 1
            else:
                item["status"] = rules.ITEM_PENDING
                item["reason"] = ""
                item["requested_at"] = rules.now_text()
                rules.mark_manifest_transfer_request(manifest, transfer)
                pending += 1

        transfer["status"] = rules.TRANSFER_PENDING
        transfer["submit_time"] = rules.now_text()
        transfer["提交时间"] = transfer["submit_time"]
        rules.refresh_transfer_summary(transfer)
        if conflicts and pending:
            message = f"接转已提交：{pending}票待接替船签收，{conflicts}票因原船装船回执冲突保留原船"
        elif conflicts:
            message = f"接转已提交：{conflicts}票均因原船装船回执冲突保留原船，接替船无可签收运单"
        else:
            message = f"接转已提交：{pending}票待接替船签收"
        return transfer, message

    def withdraw(self, transfer: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if transfer.get("status") in (rules.TRANSFER_DONE, rules.TRANSFER_WITHDRAWN):
            return None, "已完成或已撤回的接转交割单不能再次撤回"
        items = rules.transfer_items(transfer)
        signed = 0
        released = 0
        kept = 0
        for item in items:
            manifest = rules.find_manifest(item.get("manifest_id"))
            if item.get("status") == rules.ITEM_SIGNED:
                signed += 1
                kept += 1
                continue
            item["previous_status"] = item.get("status")
            item["status"] = rules.ITEM_WITHDRAWN
            item["withdrawn_at"] = rules.now_text()
            if manifest is not None:
                rules.ensure_manifest_state(manifest)
                # 只释放待接转/冲突标记，不动承运航次和装船回执。
                rules.release_manifest_after_withdraw(manifest, transfer)
            released += 1

        transfer["status"] = rules.TRANSFER_WITHDRAWN
        transfer["pending"] = False
        transfer["withdraw_time"] = rules.now_text()
        transfer["撤回时间"] = transfer["withdraw_time"]
        rules.refresh_transfer_summary(transfer)
        message = f"接转已撤回：释放{released}票待接转货物，保留{kept}票已签收结果"
        if signed:
            message += "；已签收运单的承运航次和签收记录保持不变"
        return transfer, message

    def sign_items(
        self,
        transfer: dict[str, Any],
        manifest_ids: list[int],
        *,
        bulk: bool = False,
    ) -> tuple[dict[str, Any] | None, str]:
        if transfer.get("status") not in (rules.TRANSFER_PENDING, rules.TRANSFER_ACTIVE):
            return None, "只有待接转或交割中的接转交割单可以签收"

        items = [
            item for item in rules.transfer_items(transfer)
            if item.get("status") == rules.ITEM_PENDING
        ]
        if not items:
            conflicts = sum(
                1 for item in rules.transfer_items(transfer)
                if item.get("status") == rules.ITEM_CONFLICT
            )
            if conflicts:
                return None, "本单没有待接转运单，装船冲突的票已保留原船，不能由接替船签收"
            return None, "本单没有待接转运单"

        if manifest_ids:
            targets = [
                item for item in items
                if rules.as_id(item.get("manifest_id")) in manifest_ids
            ]
            if not targets:
                available = "、".join(str(item.get("manifest_id")) for item in items)
                return None, f"指定运单不在待接转范围内，可签收运单：{available}"
        elif bulk or len(items) == 1:
            targets = items
        else:
            available = "、".join(str(item.get("manifest_id")) for item in items)
            return None, f"请指定要签收的运单，可签收运单：{available}"

        signed_ids: list[int] = []
        for item in targets:
            manifest = rules.find_manifest(item.get("manifest_id"))
            if manifest is None:
                return None, f"运单 {item.get('manifest_id')} 不存在"
            entry, message = rules.record_replacement_sign(manifest, transfer, item)
            if entry is None:
                return None, message
            signed_ids.append(int(manifest["id"]))

        rules.refresh_transfer_summary(transfer)
        done = transfer.get("status") == rules.TRANSFER_DONE
        suffix = "，接转交割已完成" if done else ""
        return transfer, f"接替船已签收运单：{'、'.join(map(str, signed_ids))}{suffix}"

    def complete(self, transfer: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
        if transfer.get("status") == rules.TRANSFER_WITHDRAWN:
            return None, "已撤回的接转交割单不能完成"
        pending = [
            item for item in rules.transfer_items(transfer)
            if item.get("status") in (rules.ITEM_PENDING_SUBMIT, rules.ITEM_PENDING)
        ]
        if pending:
            return None, "仍有待接转运单，不能完成交割"
        transfer["status"] = rules.TRANSFER_DONE
        transfer["pending"] = False
        transfer["完成时间"] = rules.now_text()
        rules.refresh_transfer_summary(transfer)
        return transfer, "接转交割已完成"

    # ── 查询 ─────────────────────────────────────────────────────

    def progress(self, transfer_id: int) -> dict[str, Any]:
        transfer = store.find(self.MODULE, transfer_id)
        if transfer is None:
            return {"found": False, "transfer_id": transfer_id}
        items = []
        original_signable: list[int] = []
        replacement_signable: list[int] = []
        conflicts: list[int] = []
        signed: list[int] = []
        withdrawn: list[int] = []
        for item in rules.transfer_items(transfer):
            manifest = rules.find_manifest(item.get("manifest_id"))
            if manifest is None:
                items.append({**item, "found": False})
                continue
            rules.ensure_manifest_state(manifest)
            summary = rules.manifest_transfer_summary(manifest)
            carrier_voyage = store.find("voyage", rules.manifest_carrier_id(manifest))
            carrier_vessel = rules.vessel_of_voyage(carrier_voyage)
            row = {
                **item,
                "found": True,
                "manifest_id": manifest.get("id"),
                "goods": manifest.get("货物品名"),
                "declared_weight": rules.weight_text(manifest.get("托运重量")),
                "loading_status": manifest.get("装船状态", rules.LOAD_NONE),
                "loading_progress": rules.loading_progress(manifest),
                "loaded_weight": rules.weight_text(manifest.get("已装重量")),
                "loading_voyage_id": rules.as_id(manifest.get("装船航次_id")),
                "sign_status": manifest.get("签收状态", rules.SIGN_NONE),
                "transfer_status": manifest.get("接转状态", rules.TRANSFER_NONE),
                "carrier_voyage_id": rules.manifest_carrier_id(manifest),
                "carrier_voyage_no": carrier_voyage.get("航次编号") if carrier_voyage else None,
                "carrier_vessel": carrier_vessel.get("船名") if carrier_vessel else None,
                "can_sign_by_original": summary["can_sign_by_original"],
                "can_sign_by_replacement": summary["can_sign_by_replacement"],
            }
            items.append(row)
            if summary["can_sign_by_original"]:
                original_signable.append(int(manifest["id"]))
            if summary["can_sign_by_replacement"]:
                replacement_signable.append(int(manifest["id"]))
            if item.get("status") == rules.ITEM_CONFLICT:
                conflicts.append(int(manifest["id"]))
            elif item.get("status") == rules.ITEM_SIGNED:
                signed.append(int(manifest["id"]))
            elif item.get("status") == rules.ITEM_WITHDRAWN:
                withdrawn.append(int(manifest["id"]))

        return {
            "found": True,
            "transfer_id": transfer.get("id"),
            "status": transfer.get("status"),
            "pending": transfer.get("pending"),
            "original_voyage": transfer.get("原承运航次"),
            "original_voyage_id": transfer.get("original_voyage_id"),
            "original_vessel": transfer.get("原承运船舶"),
            "replacement_voyage": transfer.get("接替航次"),
            "replacement_voyage_id": transfer.get("replacement_voyage_id"),
            "replacement_vessel": transfer.get("接替船舶"),
            "scope": rules.transfer_progress(transfer),
            "items": items,
            "original_signable": original_signable,
            "replacement_signable": replacement_signable,
            "conflicts": conflicts,
            "signed": signed,
            "withdrawn": withdrawn,
        }
