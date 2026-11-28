"""承运接转共享领域规则。

装船回执和接转交割分开记账，互不覆盖：

* 装船回执只记录原船实际装了多少。撤回接转不会删除回执，也不会改写原承运航次。
* 接转交割单只记录哪些运单还要交给接替船。接替船签收之前，运单的当前承运航次
  仍然是原航次；签收以后才切换为接替航次。
* 一张运单在同一时刻只能有一个当前承运航次。已经开始装船（装船中/已装船）的运单
  不再进入接替船签收范围，避免同一票被两艘船同时履行。

模块 key 采用 ``cargo_transfer``，实体为「承运接转交割单」。所有函数直接操作内存
store，供 cargo_manifest / cargo_transfer / pipeline 复用。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

from app.store import store

TRANSFER_MODULE = "cargo_transfer"
MANIFEST_MODULE = "cargo_manifest"

# ── 交割单状态 ───────────────────────────────────────────────────────

TRANSFER_DRAFT = "草稿"
TRANSFER_PENDING = "待接转"
TRANSFER_ACTIVE = "交割中"
TRANSFER_DONE = "已完成"
TRANSFER_WITHDRAWN = "已撤回"

TRANSFER_STATUS_ORDER = [
    TRANSFER_DRAFT,
    TRANSFER_PENDING,
    TRANSFER_ACTIVE,
    TRANSFER_DONE,
    TRANSFER_WITHDRAWN,
]
OPEN_TRANSFER_STATUSES = (TRANSFER_DRAFT, TRANSFER_PENDING, TRANSFER_ACTIVE)

# ── 交割明细状态 ─────────────────────────────────────────────────────

ITEM_PENDING_SUBMIT = "待提交"
ITEM_PENDING = "待接转"
ITEM_SIGNED = "已签收"
ITEM_CONFLICT = "冲突保留原船"
ITEM_WITHDRAWN = "已撤回"

# ── 运单装船 / 签收状态 ─────────────────────────────────────────────

LOAD_NONE = "未装船"
LOADING = "装船中"
LOADED = "已装船"

SIGN_NONE = "未签收"
SIGN_ORIGINAL = "原船已签收"
SIGN_REPLACEMENT = "接替船已签收"

# ── 运单接转状态 ─────────────────────────────────────────────────────

TRANSFER_NONE = "未接转"
TRANSFER_REQUESTED = "接转申请中"
TRANSFER_SIGNED = "接转已签收"
TRANSFER_WITHDRAWN_STATE = "接转已撤回"
TRANSFER_CONFLICT = "冲突保留原船"

MANIFEST_DOMAIN_DEFAULTS: dict[str, Any] = {
    "承运航次_id": None,
    "承运船舶_id": None,
    "原承运航次_id": None,
    "原承运船舶_id": None,
    "装船航次_id": None,
    "装船状态": LOAD_NONE,
    "已装重量": 0,
    "装船时间": "",
    "签收状态": SIGN_NONE,
    "签收时间": "",
    "接转状态": TRANSFER_NONE,
    "接转交割单_id": None,
    "最近接转交割单_id": None,
    "接替已签收重量": 0,
}

def now_text() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def as_number(value: Any, default: float = 0.0) -> float:
    if value is None or value == "":
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def weight_text(value: Any) -> int | float:
    """重量对外保持整数优先，避免 4500.0 这种展示。"""
    number = as_number(value)
    return int(number) if abs(number - int(number)) < 1e-9 else round(number, 3)


def as_id(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def find_voyage(value: Any) -> dict[str, Any] | None:
    """支持用数字 id 或航次编号定位航次。"""
    if value is None or value == "":
        return None
    voyage_id = as_id(value)
    if voyage_id is not None:
        found = store.find("voyage", voyage_id)
        if found is not None:
            return found
    text = str(value).strip()
    for row in store.rows("voyage"):
        if str(row.get("航次编号", "")).strip() == text:
            return row
    return None


def find_manifest(value: Any) -> dict[str, Any] | None:
    if value is None or value == "":
        return None
    manifest_id = as_id(value)
    if manifest_id is not None:
        found = store.find(MANIFEST_MODULE, manifest_id)
        if found is not None:
            return found
    text = str(value).strip()
    for row in store.rows(MANIFEST_MODULE):
        if str(row.get("登记编号", "")).strip() == text:
            return row
    return None


def find_transfer(value: Any) -> dict[str, Any] | None:
    transfer_id = as_id(value)
    if transfer_id is None:
        return None
    return store.find(TRANSFER_MODULE, transfer_id)


def pick_value(values: dict[str, Any], keys: tuple[str, ...]) -> Any:
    """按候选字段名依次取值，兼容中英文/带 id 后缀的写法。"""
    for key in keys:
        if values.get(key) not in (None, ""):
            return values[key]
    return None


ORIGINAL_VOYAGE_KEYS = (
    "原承运航次", "原承运航次_id", "original_voyage_id",
    "原航次", "原航次_id", "original_voyage",
)
REPLACEMENT_VOYAGE_KEYS = (
    "接替航次", "接替航次_id", "replacement_voyage_id",
    "接替船航次", "接替船航次_id", "replacement_voyage",
    "新航次", "新航次_id",
)


def manifest_carrier_id(manifest: dict[str, Any]) -> int | None:
    """运单当前唯一承运航次：优先承运航次字段，历史数据回退 voyage_id。"""
    return as_id(manifest.get("承运航次_id")) or as_id(manifest.get("voyage_id"))


def voyage_of_manifest(manifest: dict[str, Any]) -> dict[str, Any] | None:
    carrier = manifest_carrier_id(manifest)
    return store.find("voyage", carrier) if carrier else None


def vessel_of_voyage(voyage: dict[str, Any] | None) -> dict[str, Any] | None:
    if not voyage:
        return None
    vessel_id = as_id(voyage.get("vessel_id"))
    return store.find("vessel", vessel_id) if vessel_id else None


def ensure_manifest_state(manifest: dict[str, Any]) -> dict[str, Any]:
    """补齐历史数据/示例数据里没有的装船与接转字段。"""
    voyage = store.find("voyage", as_id(manifest.get("voyage_id")))
    voyage_id = voyage.get("id") if voyage else as_id(manifest.get("voyage_id"))
    vessel = vessel_of_voyage(voyage)
    vessel_id = vessel.get("id") if vessel else None

    if not manifest.get("承运航次_id"):
        manifest["承运航次_id"] = voyage_id
    if not manifest.get("承运船舶_id"):
        manifest["承运船舶_id"] = vessel_id
    if not manifest.get("原承运航次_id"):
        manifest["原承运航次_id"] = manifest["承运航次_id"]
    if not manifest.get("原承运船舶_id"):
        manifest["原承运船舶_id"] = manifest["承运船舶_id"]
    for field, default in MANIFEST_DOMAIN_DEFAULTS.items():
        manifest.setdefault(field, default)
        if manifest[field] is None and default not in (None, 0, ""):
            manifest[field] = default
    return manifest


def transfer_items(transfer: dict[str, Any]) -> list[dict[str, Any]]:
    items = transfer.get("items")
    if not isinstance(items, list):
        items = []
        transfer["items"] = items
    return items


def manifest_item(transfer: dict[str, Any], manifest_id: Any) -> dict[str, Any] | None:
    for item in transfer_items(transfer):
        if as_id(item.get("manifest_id")) == as_id(manifest_id):
            return item
    return None


def open_transfers() -> list[dict[str, Any]]:
    return [
        row for row in store.rows(TRANSFER_MODULE)
        if row.get("status") in OPEN_TRANSFER_STATUSES
    ]


def active_transfer_for_manifest(manifest_id: int) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """返回该运单当前有效的接转交割单及明细（同一票只允许一个）。"""
    for transfer in open_transfers():
        item = manifest_item(transfer, manifest_id)
        if item is not None and item.get("status") == ITEM_PENDING:
            return transfer, item
    return None, None


def has_other_open_transfer(manifest_id: int, transfer_id: int | None) -> bool:
    for transfer in open_transfers():
        if as_id(transfer.get("id")) == as_id(transfer_id):
            continue
        item = manifest_item(transfer, manifest_id)
        if item is not None and item.get("status") in (ITEM_PENDING_SUBMIT, ITEM_PENDING):
            return True
    return False


def loading_progress(manifest: dict[str, Any]) -> str:
    ensure_manifest_state(manifest)
    state = str(manifest.get("装船状态") or LOAD_NONE)
    weight = weight_text(manifest.get("已装重量"))
    if state == LOADED:
        return f"已装船 {weight}"
    if state == LOADING:
        return f"装船中 {weight}"
    return "未装船"


def transfer_progress(transfer: dict[str, Any]) -> dict[str, Any]:
    counts = {
        ITEM_PENDING_SUBMIT: 0,
        ITEM_PENDING: 0,
        ITEM_SIGNED: 0,
        ITEM_CONFLICT: 0,
        ITEM_WITHDRAWN: 0,
    }
    for item in transfer_items(transfer):
        status = str(item.get("status") or ITEM_PENDING_SUBMIT)
        counts[status] = counts.get(status, 0) + 1
    total = sum(counts.values())
    return {
        "total": total,
        **{f"count_{key}": value for key, value in counts.items()},
        "draft": counts[ITEM_PENDING_SUBMIT],
        "scope": counts[ITEM_PENDING_SUBMIT] + counts[ITEM_PENDING],
        "pending": counts[ITEM_PENDING_SUBMIT] + counts[ITEM_PENDING],
        "signed": counts[ITEM_SIGNED],
        "conflict": counts[ITEM_CONFLICT],
        "withdrawn": counts[ITEM_WITHDRAWN],
    }


def refresh_transfer_summary(transfer: dict[str, Any]) -> None:
    """把明细进度写回交割单展示字段。"""
    items = transfer_items(transfer)
    manifests = [
        manifest for manifest in (find_manifest(item.get("manifest_id")) for item in items)
        if manifest is not None
    ]
    loaded = sum(1 for manifest in manifests if str(manifest.get("装船状态")) in (LOADING, LOADED))
    signed = sum(1 for item in items if item.get("status") == ITEM_SIGNED)
    pending = sum(1 for item in items if item.get("status") == ITEM_PENDING)
    conflict = sum(1 for item in items if item.get("status") == ITEM_CONFLICT)
    withdrawn = sum(1 for item in items if item.get("status") == ITEM_WITHDRAWN)

    transfer["接转范围"] = f"共{len(items)}票（待接转{pending}票/已装{loaded}票）"
    transfer["装船进度"] = f"已装{loaded}票，待接转{pending}票"
    transfer["接替签收进度"] = (
        f"已签收{signed}票，冲突保留{conflict}票，已撤回{withdrawn}票"
    )
    transfer["items"] = items
    progress = transfer_progress(transfer)

    if transfer.get("status") in (TRANSFER_WITHDRAWN, TRANSFER_DRAFT):
        # 草稿仍在备单，不能因为明细存在就直接推进到待接转；
        # 已撤回只保留进度展示，不回写状态。
        transfer["pending"] = transfer.get("status") == TRANSFER_DRAFT
        return
    if progress["signed"] and progress["pending"] == 0:
        transfer["status"] = TRANSFER_DONE
    elif progress["signed"]:
        transfer["status"] = TRANSFER_ACTIVE
    elif progress["pending"]:
        transfer["status"] = TRANSFER_PENDING
    transfer["pending"] = transfer.get("status") not in (
        TRANSFER_DONE, TRANSFER_WITHDRAWN)


def manifest_transfer_summary(manifest: dict[str, Any]) -> dict[str, Any]:
    """单票视角的装船进度与接转范围，接替船签收前即可查询。"""
    ensure_manifest_state(manifest)
    transfer, item = active_transfer_for_manifest(int(manifest.get("id")))
    latest = find_transfer(manifest.get("最近接转交割单_id"))
    current_voyage = voyage_of_manifest(manifest)
    current_vessel = vessel_of_voyage(current_voyage)
    loading_voyage = store.find("voyage", as_id(manifest.get("装船航次_id")))
    loading_vessel = vessel_of_voyage(loading_voyage)

    unit_status = str(manifest.get("接转状态") or TRANSFER_NONE)
    scope = None
    if transfer is not None:
        scope = {
            "transfer_id": transfer.get("id"),
            "status": transfer.get("status"),
            "original_voyage": transfer.get("原承运航次"),
            "replacement_voyage": transfer.get("接替航次"),
            "item_status": item.get("status") if item else None,
        }
    elif latest is not None and unit_status in (
            TRANSFER_SIGNED, TRANSFER_WITHDRAWN_STATE, TRANSFER_CONFLICT):
        latest_item = manifest_item(latest, manifest.get("id"))
        scope = {
            "transfer_id": latest.get("id"),
            "status": latest.get("status"),
            "original_voyage": latest.get("原承运航次"),
            "replacement_voyage": latest.get("接替航次"),
            "item_status": latest_item.get("status") if latest_item else None,
        }

    loading_state = str(manifest.get("装船状态") or LOAD_NONE)
    sign_state = str(manifest.get("签收状态") or SIGN_NONE)
    return {
        "manifest_id": manifest.get("id"),
        "goods": manifest.get("货物品名"),
        "declared_weight": weight_text(manifest.get("托运重量")),
        "loading_status": loading_state,
        "loading_progress": loading_progress(manifest),
        "loaded_weight": weight_text(manifest.get("已装重量")),
        "loading_voyage_id": as_id(manifest.get("装船航次_id")),
        "loading_voyage_no": loading_voyage.get("航次编号") if loading_voyage else None,
        "loading_vessel": loading_vessel.get("船名") if loading_vessel else None,
        "current_voyage_id": current_voyage.get("id") if current_voyage else None,
        "current_voyage_no": current_voyage.get("航次编号") if current_voyage else None,
        "current_vessel": current_vessel.get("船名") if current_vessel else None,
        "sign_status": sign_state,
        "transfer_status": unit_status,
        "transfer_scope": scope,
        "can_sign_by_original": (
            loading_state == LOADED
            and sign_state == SIGN_NONE
            and unit_status != TRANSFER_SIGNED
        ),
        "can_sign_by_replacement": bool(
            transfer is not None
            and item is not None
            and item.get("status") == ITEM_PENDING
            and loading_state != LOADED
            and loading_state != LOADING
        ),
    }


def manifest_ids_in(values: dict[str, Any]) -> list[int]:
    """从登记参数里提取接转运单，兼容多种字段写法。"""
    raw: Any = None
    for key in (
        "cargo_manifest_ids", "manifest_ids", "运单ids", "接转运单",
        "运单编号", "cargo_manifests", "manifests",
    ):
        if key in values and values[key] not in (None, "", []):
            raw = values[key]
            break
    if raw is None:
        return []
    if isinstance(raw, (list, tuple, set)):
        candidates: Iterable[Any] = raw
    elif isinstance(raw, str):
        candidates = [part for part in raw.replace("，", ",").replace("、", ",").split(",") if part.strip()]
    else:
        candidates = [raw]
    ids: list[int] = []
    for candidate in candidates:
        manifest = find_manifest(candidate)
        if manifest is not None:
            manifest_id = int(manifest.get("id"))
            if manifest_id not in ids:
                ids.append(manifest_id)
    return ids


# ── 承运人变更记录 ───────────────────────────────────────────────────


def carrier_history(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    history = manifest.get("承运变更记录")
    if not isinstance(history, list):
        history = []
        manifest["承运变更记录"] = history
    return history


def append_carrier_change(
    manifest: dict[str, Any],
    from_voyage_id: int | None,
    to_voyage_id: int | None,
    reason: str,
    transfer_id: int | None = None,
) -> None:
    carrier_history(manifest).append({
        "at": now_text(),
        "from_voyage_id": from_voyage_id,
        "to_voyage_id": to_voyage_id,
        "reason": reason,
        "transfer_id": transfer_id,
    })


# ── 装船回执 ─────────────────────────────────────────────────────────


def record_loading(
    manifest: dict[str, Any],
    weight: Any = None,
    *,
    complete: bool = True,
) -> tuple[dict[str, Any] | None, str]:
    """登记原船装船。装船中/已装船都算原船已经实际接收该票。

    如果此时该票正处于待接转状态，说明接转申请与原船装船回执发生冲突：
    明细转为「冲突保留原船」，运单继续由原航次承运，接替船不能签收。
    """
    ensure_manifest_state(manifest)
    manifest_id = manifest.get("id")
    sign_state = str(manifest.get("签收状态") or SIGN_NONE)
    if sign_state == SIGN_REPLACEMENT:
        return None, f"运单 {manifest_id} 已由接替船签收，不能由原船再登记装船"

    carrier_id = manifest_carrier_id(manifest)
    original_id = as_id(manifest.get("原承运航次_id"))
    if original_id is not None and carrier_id != original_id:
        return None, f"运单 {manifest_id} 当前承运航次已不是原船，不能由原船登记装船"

    declared = as_number(manifest.get("托运重量"))
    loaded = as_number(weight) if weight not in (None, "") else (
        declared if complete else as_number(manifest.get("已装重量")))
    if loaded < 0:
        return None, "装船重量不能为负数"
    if declared and loaded > declared + 1e-9:
        return None, f"装船重量 {weight_text(loaded)} 超过托运重量 {weight_text(declared)}"

    manifest["装船状态"] = LOADED if complete else LOADING
    manifest["已装重量"] = weight_text(loaded)
    manifest["装船航次_id"] = carrier_id
    manifest["装船时间"] = now_text()
    if not manifest.get("原承运航次_id"):
        manifest["原承运航次_id"] = carrier_id

    conflict_message = ""
    transfer, item = active_transfer_for_manifest(int(manifest_id))
    if transfer is not None and item is not None:
        item["previous_status"] = item.get("status")
        item["status"] = ITEM_CONFLICT
        item["reason"] = "接转申请提交后原船又确认装船，装船回执优先，保留原船"
        item["conflict_at"] = now_text()
        item["snapshot_loading_status"] = manifest["装船状态"]
        item["snapshot_loaded_weight"] = weight_text(loaded)
        item["snapshot_loading_progress"] = loading_progress(manifest)
        mark_manifest_conflict(manifest, transfer, item["reason"])
        refresh_transfer_summary(transfer)
        conflict_message = (
            f"；该票还在接转申请中，已按装船回执判定为冲突，保留原船承运，"
            f"接替船不能签收（接转交割单 {transfer.get('id')}）"
        )

    state_text = "已装船" if complete else "装船中"
    return manifest, f"运单 {manifest_id} {state_text} {weight_text(loaded)}{conflict_message}"


def mark_manifest_transfer_request(
    manifest: dict[str, Any],
    transfer: dict[str, Any],
) -> None:
    ensure_manifest_state(manifest)
    manifest["接转状态"] = TRANSFER_REQUESTED
    manifest["接转交割单_id"] = as_id(transfer.get("id"))
    manifest["最近接转交割单_id"] = as_id(transfer.get("id"))


def mark_manifest_conflict(
    manifest: dict[str, Any],
    transfer: dict[str, Any],
    reason: str = "",
) -> None:
    """冲突时运单仍保留原承运航次和装船回执，只做标记。"""
    ensure_manifest_state(manifest)
    manifest["接转状态"] = TRANSFER_CONFLICT
    manifest["接转冲突原因"] = reason
    manifest["接转交割单_id"] = None
    manifest["最近接转交割单_id"] = as_id(transfer.get("id"))


def release_manifest_after_withdraw(
    manifest: dict[str, Any],
    transfer: dict[str, Any],
) -> None:
    """撤回接转：只撤销接转标记，承运航次、原承运和装船回执原样保留。"""
    ensure_manifest_state(manifest)
    if str(manifest.get("签收状态")) == SIGN_REPLACEMENT:
        # 已由接替船签收的票不随撤回回滚。
        return
    transfer_id = as_id(transfer.get("id"))
    if as_id(manifest.get("接转交割单_id")) == transfer_id:
        manifest["接转交割单_id"] = None
    if str(manifest.get("接转状态")) in (TRANSFER_REQUESTED, TRANSFER_CONFLICT):
        manifest["接转状态"] = TRANSFER_WITHDRAWN_STATE
        manifest["最近接转交割单_id"] = transfer_id
        manifest["接转撤销时间"] = now_text()


# ── 原船签收 ─────────────────────────────────────────────────────────


def record_original_sign(manifest: dict[str, Any]) -> tuple[dict[str, Any] | None, str]:
    ensure_manifest_state(manifest)
    manifest_id = manifest.get("id")
    sign_state = str(manifest.get("签收状态") or SIGN_NONE)
    if sign_state == SIGN_REPLACEMENT:
        return None, f"运单 {manifest_id} 已由接替船签收，不能由原船重复签收"
    if sign_state == SIGN_ORIGINAL:
        return manifest, f"运单 {manifest_id} 已由原船签收"

    transfer, item = active_transfer_for_manifest(int(manifest_id))
    if transfer is not None and item is not None:
        return None, (
            f"运单 {manifest_id} 正在接转交割单 {transfer.get('id')} 中待接替船签收，"
            "原船不能同时签收"
        )
    if str(manifest.get("装船状态")) != LOADED:
        return None, f"运单 {manifest_id} 尚未完成装船，原船不能签收"

    carrier_id = manifest_carrier_id(manifest)
    original_id = as_id(manifest.get("原承运航次_id"))
    if original_id is not None and carrier_id != original_id:
        return None, f"运单 {manifest_id} 已不归原船承运，不能由原船签收"

    manifest["签收状态"] = SIGN_ORIGINAL
    manifest["签收时间"] = now_text()
    manifest["原船签收重量"] = weight_text(manifest.get("已装重量"))
    if str(manifest.get("接转状态")) == TRANSFER_REQUESTED:
        manifest["接转状态"] = TRANSFER_NONE
    return manifest, f"原船已签收运单 {manifest_id}"


# ── 接替船签收 ───────────────────────────────────────────────────────


def record_replacement_sign(
    manifest: dict[str, Any],
    transfer: dict[str, Any],
    item: dict[str, Any],
) -> tuple[dict[str, Any] | None, str]:
    """接替船签收：校验唯一承运航次后，才把当前承运航次切换给接替船。"""
    ensure_manifest_state(manifest)
    manifest_id = manifest.get("id")
    if str(manifest.get("签收状态")) == SIGN_REPLACEMENT:
        return None, f"运单 {manifest_id} 已由接替船签收"
    if str(manifest.get("签收状态")) == SIGN_ORIGINAL:
        return None, f"运单 {manifest_id} 已由原船签收，不能由接替船重复签收"
    if str(manifest.get("装船状态")) in (LOADING, LOADED):
        return None, (
            f"运单 {manifest_id} 已有原船装船回执，不能由接替船签收"
        )

    original_id = as_id(transfer.get("original_voyage_id"))
    replacement_id = as_id(transfer.get("replacement_voyage_id"))
    carrier_id = manifest_carrier_id(manifest)
    if carrier_id != original_id:
        carrier = store.find("voyage", carrier_id) if carrier_id else None
        carrier_no = carrier.get("航次编号") if carrier else carrier_id
        return None, (
            f"运单 {manifest_id} 当前由航次 {carrier_no} 承运，与接转交割单的原承运航次不一致"
        )

    replacement_voyage = store.find("voyage", replacement_id) if replacement_id else None
    if replacement_voyage is None:
        return None, "接替航次不存在，无法签收"
    replacement_vessel = vessel_of_voyage(replacement_voyage)

    manifest["承运航次_id"] = replacement_id
    manifest["承运船舶_id"] = replacement_vessel.get("id") if replacement_vessel else None
    # voyage_id 是运单对外的主关联字段，签收后才随之切换到接替航次；
    # 原承运航次保留在 原承运航次_id 和承运变更记录里。
    manifest["voyage_id"] = replacement_id
    manifest["签收状态"] = SIGN_REPLACEMENT
    manifest["签收时间"] = now_text()
    manifest["接替已签收重量"] = weight_text(
        manifest.get("托运重量")) if not manifest.get("已装重量") else weight_text(manifest.get("已装重量"))
    manifest["接转状态"] = TRANSFER_SIGNED
    manifest["接转交割单_id"] = as_id(transfer.get("id"))
    manifest["最近接转交割单_id"] = as_id(transfer.get("id"))
    manifest.pop("接转冲突原因", None)
    append_carrier_change(
        manifest, original_id, replacement_id, "承运接转交割", as_id(transfer.get("id")))

    item["previous_status"] = item.get("status")
    item["status"] = ITEM_SIGNED
    item["reason"] = ""
    item["signed_at"] = now_text()
    item["signed_weight"] = manifest["接替已签收重量"]
    item["signed_vessel"] = replacement_vessel.get("船名") if replacement_vessel else ""
    refresh_transfer_summary(transfer)
    return manifest, f"接替船已签收运单 {manifest_id}"


# ── 查询视图 ─────────────────────────────────────────────────────────


def transfer_scope_for_voyage(voyage_id: int) -> dict[str, Any]:
    """某航次当前的接转范围：哪些票待接出、哪些票接进来。"""
    outbound: list[dict[str, Any]] = []
    inbound: list[dict[str, Any]] = []
    for transfer in store.rows(TRANSFER_MODULE):
        summary = {
            "transfer_id": transfer.get("id"),
            "status": transfer.get("status"),
            "original_voyage": transfer.get("原承运航次"),
            "replacement_voyage": transfer.get("接替航次"),
        }
        if as_id(transfer.get("original_voyage_id")) == as_id(voyage_id):
            for item in transfer_items(transfer):
                summary_item = {**summary, "manifest_id": item.get("manifest_id"),
                                "item_status": item.get("status")}
                outbound.append(summary_item)
        if as_id(transfer.get("replacement_voyage_id")) == as_id(voyage_id):
            for item in transfer_items(transfer):
                summary_item = {**summary, "manifest_id": item.get("manifest_id"),
                                "item_status": item.get("status")}
                inbound.append(summary_item)
    return {"voyage_id": voyage_id, "outbound": outbound, "inbound": inbound}

