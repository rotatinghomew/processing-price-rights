"""不可变输入模型与加载器。

四个文件各自代表一个业务方的视图，因此只做格式与内部引用校验；
跨来源的关联（实绩引用的价格权、更正指向的原指数）在服务层按时间判断。
所有金额使用 Decimal，时间使用带时区的 datetime。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Iterable, Optional

from .errors import InputError


def parse_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError, AttributeError) as exc:
        raise InputError(f"无法解析时间：{value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise InputError(f"时间必须带偏移量：{value!r}")
    return parsed


def parse_month(value: str) -> str:
    try:
        datetime.strptime(value, "%Y-%m")
    except (TypeError, ValueError) as exc:
        raise InputError(f"账期必须形如 YYYY-MM：{value!r}") from exc
    return value


def month_of(moment: datetime) -> str:
    """加工事件所属账期：按实际发生时间，而不是报送时间。"""
    return moment.strftime("%Y-%m")


def parse_decimal(value: Any, label: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise InputError(f"{label} 不是有效金额：{value!r}") from exc
    if not parsed.is_finite():
        raise InputError(f"{label} 不是有限金额：{value!r}")
    return parsed


def _require(mapping: Any, key: str, label: str) -> Any:
    if not isinstance(mapping, dict) or key not in mapping:
        raise InputError(f"{label} 缺少字段 {key!r}")
    return mapping[key]


def _require_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value:
        raise InputError(f"{label} 必须是非空字符串")
    return value


def _require_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise InputError(f"{label} 必须是整数千克")
    if isinstance(value, float) and not value.is_integer():
        raise InputError(f"{label} 必须是整数千克")
    if value < 0:
        raise InputError(f"{label} 不能为负")
    return int(value)


# --------------------------------------------------------------------------- pricing


@dataclass(frozen=True)
class Site:
    site: str
    region: str
    floor_kg: int


@dataclass(frozen=True)
class Right:
    id: str
    site: str
    max_kg: int
    month: str
    quote_limit: datetime


@dataclass(frozen=True)
class Transfer:
    id: str
    right: str
    from_site: str
    to_site: str
    kg: int
    at: datetime


@dataclass(frozen=True)
class Fallback:
    region: Optional[str]
    provisional: bool


@dataclass(frozen=True)
class ApprovedQuote:
    """未锁基础价时签认的非锁价报价。"""

    id: str
    site: str
    month: str
    price_per_kg: Decimal
    approved_at: datetime
    right: Optional[str] = None


@dataclass(frozen=True)
class Confirmation:
    """客户（或受权厂点）在报价期限内就某个月份确认的锁价覆盖量。

    数量在确认时即从可锁余额中划出保留，直到被实绩耗用、退单/停机通知释放或取消。
    """

    id: str
    right: str
    site: str
    month: str
    kg: int
    confirmed_at: datetime
    confirmed_by: str = "customer"  # customer 或受权厂点
    note: str = ""
    cancelled_at: Optional[datetime] = None

    def active_at(self, moment: datetime) -> bool:
        return self.confirmed_at <= moment and (
            self.cancelled_at is None or self.cancelled_at > moment
        )


@dataclass(frozen=True)
class Notice:
    """退单或停机通知：释放尚未加工的锁价保留量。

    kind 为 cancellation（退单）或 shutdown（停机）；可指定某张确认，
    也可按厂点/月份从最早确认起依次释放。
    """

    id: str
    kind: str
    site: str
    month: str
    kg: int
    at: datetime
    confirmation_id: Optional[str] = None
    note: str = ""


@dataclass(frozen=True)
class RightCancellation:
    """撤回一项价格权；不追溯已经发生的实绩。"""

    right: str
    at: datetime
    note: str = ""


@dataclass(frozen=True)
class Contract:
    contract: str
    customer: str
    currency: str
    sites: dict[str, Site]
    floor_owner: str
    floor_charge_per_kg: Decimal
    locked_base_per_kg: Optional[Decimal]
    index_factor: Decimal
    settlement_period: str
    periods: tuple[str, ...]
    fallbacks: dict[str, Fallback]
    rights: dict[str, Right]
    transfers: tuple[Transfer, ...]
    rework_chargeable: tuple[str, ...]
    allow_provisional: bool = True
    quotes: tuple[ApprovedQuote, ...] = ()
    confirmations: tuple["Confirmation", ...] = ()
    notices: tuple["Notice", ...] = ()
    right_cancellations: tuple["RightCancellation", ...] = ()
    quote_limits: dict[str, datetime] = field(default_factory=dict)
    index_component: str = "energy"

    def site_region(self, site: str) -> str:
        try:
            return self.sites[site].region
        except KeyError as exc:
            raise InputError(f"未知厂点 {site!r}") from exc

    @property
    def floor_charge(self) -> Decimal:
        return self.floor_charge_per_kg


def parse_contract(raw: dict) -> Contract:
    label = "pricing.json"
    if not isinstance(raw, dict):
        raise InputError("pricing.json 必须是对象")
    contract_id = _require_str(_require(raw, "contract", label), "contract")
    customer = _require_str(_require(raw, "customer", label), "customer")

    sites: dict[str, Site] = {}
    for entry in raw.get("plats") or []:
        site_id = _require_str(_require(entry, "site", label), "厂点 site")
        if site_id in sites:
            raise InputError(f"厂点重复：{site_id}")
        region = _require_str(_require(entry, "region", label), f"厂点 {site_id} 的 region")
        sites[site_id] = Site(
            site=site_id,
            region=region,
            floor_kg=_require_int(entry.get("floor_kg", 0), f"厂点 {site_id} floor_kg"),
        )
    if not sites:
        raise InputError("plats 不能为空")

    floor_owner = raw.get("floor_owner", "site")
    if floor_owner not in {"site", "legal"}:
        raise InputError("floor_owner 只能是 site 或 legal")

    base = raw.get("locked_base_per_kg")
    locked_base = None if base is None else parse_decimal(base, "locked_base_per_kg")
    factor = parse_decimal(_require(raw, "index_factor", label), "index_factor")
    charge = parse_decimal(_require(raw, "floor_charge_per_kg", label), "floor_charge_per_kg")

    periods: list[str] = []
    for month in raw.get("periods") or []:
        periods.append(parse_month(month))

    fallbacks: dict[str, Fallback] = {}
    for region, entry in (raw.get("fallback") or {}).items():
        if entry is None:
            fallbacks[region] = Fallback(region=None, provisional=False)
            continue
        alt = entry.get("region")
        if alt is not None:
            if not isinstance(alt, str) or not alt:
                raise InputError(f"fallback[{region}].region 无效")
            if alt == region:
                raise InputError(f"fallback[{region}] 不能指向自身")
        fallbacks[region] = Fallback(region=alt, provisional=bool(entry.get("provisional", False)))

    rights: dict[str, Right] = {}
    for entry in raw.get("rights") or []:
        right_id = _require_str(_require(entry, "id", label), "价格权 id")
        if right_id in rights:
            raise InputError(f"价格权重复：{right_id}")
        site = _require_str(_require(entry, "site", label), f"价格权 {right_id} 的 site")
        if site not in sites:
            raise InputError(f"价格权 {right_id} 指向未知厂点 {site}")
        rights[right_id] = Right(
            id=right_id,
            site=site,
            max_kg=_require_int(_require(entry, "max_kg", label), f"价格权 {right_id} max_kg"),
            month=parse_month(_require(entry, "month", label)),
            quote_limit=parse_time(_require(entry, "quote_limit", label)),
        )

    transfers: list[Transfer] = []
    raw_transfers = raw.get("approved_transfer")
    if raw_transfers:
        entries = raw_transfers if isinstance(raw_transfers, list) else [raw_transfers]
        for raw_transfer in entries:
            transfer = Transfer(
                id=_require_str(_require(raw_transfer, "id", label), "转让 id"),
                right=_require_str(_require(raw_transfer, "right", label), "转让 right"),
                from_site=_require_str(_require(raw_transfer, "from", label), "转让 from"),
                to_site=_require_str(_require(raw_transfer, "to", label), "转让 to"),
                kg=_require_int(_require(raw_transfer, "kg", label), "approved_transfer kg"),
                at=parse_time(_require(raw_transfer, "at", label)),
            )
            if transfer.right not in rights:
                raise InputError(f"转让 {transfer.id} 指向未知价格权 {transfer.right}")
            if transfer.from_site not in sites or transfer.to_site not in sites:
                raise InputError(f"转让 {transfer.id} 指向未知厂点")
            if transfer.from_site == transfer.to_site:
                raise InputError(f"转让 {transfer.id} 的转出与转入厂点相同")
            if rights[transfer.right].site != transfer.from_site:
                raise InputError(f"转让 {transfer.id} 的转出方不是价格权 {transfer.right} 的受权厂点")
            if transfer.kg > rights[transfer.right].max_kg:
                raise InputError(f"转让 {transfer.id} 超过价格权 {transfer.right} 的总额")
            transfers.append(transfer)
    seen_transfers: set[str] = set()
    for transfer in transfers:
        if transfer.id in seen_transfers:
            raise InputError(f"转让 id 重复：{transfer.id}")
        seen_transfers.add(transfer.id)

    rework = raw.get("rework_chargeable") or []
    if not isinstance(rework, list) or not all(isinstance(c, str) for c in rework):
        raise InputError("rework_chargeable 必须是字符串数组")

    quote_limits: dict[str, datetime] = {}
    for month, value in (raw.get("quote_limits") or {}).items():
        quote_limits[parse_month(month)] = parse_time(value)

    confirmations: list[Confirmation] = []
    for entry in raw.get("confirmations") or []:
        confirmation = Confirmation(
            id=_require_str(_require(entry, "id", label), "确认 id"),
            right=_require_str(_require(entry, "right", label), "确认 right"),
            site=_require_str(_require(entry, "site", label), "确认 site"),
            month=parse_month(_require(entry, "month", label)),
            kg=_require_int(_require(entry, "kg", label), "确认 kg"),
            confirmed_at=parse_time(_require(entry, "confirmed_at", label)),
            confirmed_by=entry.get("confirmed_by") or "customer",
            note=entry.get("note") or "",
            cancelled_at=parse_time(entry["cancelled_at"]) if entry.get("cancelled_at") else None,
        )
        if confirmation.right not in rights:
            raise InputError(f"确认 {confirmation.id} 指向未知价格权 {confirmation.right}")
        if confirmation.site not in sites:
            raise InputError(f"确认 {confirmation.id} 指向未知厂点 {confirmation.site}")
        if confirmation.month != rights[confirmation.right].month:
            raise InputError(f"确认 {confirmation.id} 的月份与价格权 {confirmation.right} 不一致")
        if confirmation.confirmed_by != "customer" and confirmation.confirmed_by not in sites:
            raise InputError(f"确认 {confirmation.id} 的确认方 {confirmation.confirmed_by} 既非客户也非合同厂点")
        confirmations.append(confirmation)
    seen_confirmations: set[str] = set()
    for confirmation in confirmations:
        if confirmation.id in seen_confirmations:
            raise InputError(f"确认 id 重复：{confirmation.id}")
        seen_confirmations.add(confirmation.id)

    notices: list[Notice] = []
    for entry in raw.get("notices") or []:
        notice = Notice(
            id=_require_str(_require(entry, "id", label), "通知 id"),
            kind=_require_str(_require(entry, "kind", label), "通知 kind"),
            site=_require_str(_require(entry, "site", label), "通知 site"),
            month=parse_month(_require(entry, "month", label)),
            kg=_require_int(_require(entry, "kg", label), "通知 kg"),
            at=parse_time(_require(entry, "at", label)),
            confirmation_id=entry.get("confirmation_id"),
            note=entry.get("note") or "",
        )
        if notice.kind not in {"cancellation", "shutdown"}:
            raise InputError(f"通知 {notice.id} 的 kind 只能是 cancellation 或 shutdown")
        if notice.site not in sites:
            raise InputError(f"通知 {notice.id} 指向未知厂点 {notice.site}")
        if notice.confirmation_id is not None and notice.confirmation_id not in seen_confirmations:
            raise InputError(f"通知 {notice.id} 指向未知确认 {notice.confirmation_id}")
        notices.append(notice)
    seen_notices: set[str] = set()
    for notice in notices:
        if notice.id in seen_notices:
            raise InputError(f"通知 id 重复：{notice.id}")
        seen_notices.add(notice.id)

    cancellations: list[RightCancellation] = []
    for entry in raw.get("right_cancellations") or []:
        cancellation = RightCancellation(
            right=_require_str(_require(entry, "right", label), "撤权 right"),
            at=parse_time(_require(entry, "at", label)),
            note=entry.get("note") or "",
        )
        if cancellation.right not in rights:
            raise InputError(f"撤权指向未知价格权 {cancellation.right}")
        cancellations.append(cancellation)

    quotes: list[ApprovedQuote] = []
    for entry in raw.get("unlocked_quotes") or []:
        quote_id = _require_str(_require(entry, "id", label), "未锁价报价 id")
        site = _require_str(_require(entry, "site", label), f"未锁价报价 {quote_id} 的 site")
        if site not in sites:
            raise InputError(f"未锁价报价 {quote_id} 指向未知厂点 {site}")
        right = entry.get("right")
        if right is not None and right not in rights:
            raise InputError(f"未锁价报价 {quote_id} 指向未知价格权 {right}")
        quotes.append(
            ApprovedQuote(
                id=quote_id,
                site=site,
                month=parse_month(_require(entry, "month", label)),
                price_per_kg=parse_decimal(
                    _require(entry, "price_per_kg", label), f"未锁价报价 {quote_id} 单价"
                ),
                approved_at=parse_time(_require(entry, "approved_at", label)),
                right=right,
            )
        )

    return Contract(
        contract=contract_id,
        customer=customer,
        currency=raw.get("currency") or "CNY",
        sites=sites,
        floor_owner=floor_owner,
        floor_charge_per_kg=charge,
        locked_base_per_kg=locked_base,
        index_factor=factor,
        settlement_period=raw.get("settlement_period") or "month",
        periods=tuple(periods),
        fallbacks=fallbacks,
        rights=rights,
        transfers=tuple(transfers),
        rework_chargeable=tuple(rework),
        allow_provisional=raw.get("allow_provisional", True) is not False,
        quotes=tuple(quotes),
        confirmations=tuple(confirmations),
        notices=tuple(notices),
        right_cancellations=tuple(cancellations),
        quote_limits=quote_limits,
        index_component=raw.get("index_component") or "energy",
    )


# ------------------------------------------------------------------------ processing


@dataclass(frozen=True)
class ProcessingRecord:
    id: str
    site: str
    kg: int
    right: Optional[str]
    worked_at: datetime
    sent_at: datetime
    rework_of: Optional[str] = None
    cause: Optional[str] = None
    revision_of: Optional[str] = None
    revision_no: int = 0

    @property
    def month(self) -> str:
        return month_of(self.worked_at)


def parse_processing(rows: Iterable[dict]) -> list[ProcessingRecord]:
    if isinstance(rows, dict):
        rows = rows.get("records") or rows.get("processing")
    if not isinstance(rows, list):
        raise InputError("processing.json 必须是数组")
    # 工厂可以重新提交自己的同一记录：以 id 归并，取最后报送的一版。
    latest: dict[str, ProcessingRecord] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise InputError("processing.json 的每条记录必须是对象")
        record_id = _require_str(row.get("id"), "加工记录 id")
        worked_at = parse_time(_require(row, "worked_at", f"加工记录 {record_id}"))
        sent_at = parse_time(row.get("sent_at") or row["worked_at"])
        if sent_at < worked_at:
            raise InputError(f"加工记录 {record_id} 的报送时间早于加工时间")
        record = ProcessingRecord(
            id=record_id,
            site=_require_str(_require(row, "site", f"加工记录 {record_id}"), f"加工记录 {record_id} site"),
            kg=_require_int(_require(row, "kg", f"加工记录 {record_id}"), f"加工记录 {record_id} kg"),
            right=row.get("right"),
            worked_at=worked_at,
            sent_at=sent_at,
            rework_of=row.get("rework_of"),
            cause=row.get("cause"),
            revision_of=row.get("revision_of"),
            revision_no=int(row.get("revision_no", 0) or 0),
        )
        previous = latest.get(record_id)
        if previous is None or (record.sent_at, record.revision_no) >= (previous.sent_at, previous.revision_no):
            latest[record_id] = record
    return sorted(latest.values(), key=lambda r: (r.worked_at, r.sent_at, r.id))


# ---------------------------------------------------------------------------- indexes


@dataclass(frozen=True)
class IndexRecord:
    id: str
    region: str
    month: str
    component: str
    value: Optional[Decimal]
    release: datetime
    final: bool
    replaces: Optional[str] = None
    superseded_by: Optional[str] = None
    withdrawn_at: Optional[datetime] = None
    # 同一逻辑编号重新报送时用于区分版本，不参与对外引用。
    version: int = 1

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.region, self.month, self.component)

    def usable_at(self, moment: datetime) -> bool:
        """在 moment 这个业务时点上，该值是否可作为正式依据。"""
        return (
            self.value is not None
            and self.release <= moment
            and self.superseded_by is None
            and (self.withdrawn_at is None or self.withdrawn_at > moment)
        )

    @property
    def version_key(self) -> str:
        return self.id if self.version == 1 else f"{self.id}#{self.version}"


def parse_indexes(rows: Iterable[dict]) -> list[IndexRecord]:
    if isinstance(rows, dict):
        rows = rows.get("records") or rows.get("indexes") or []
    if not isinstance(rows, list):
        raise InputError("indexes.json 必须是数组")
    # 指数方可以重新提交自己的同一记录：同一 id 取最后发布的一版，
    # 内容完全相同的重复报送只保留一次。
    by_id: dict[str, IndexRecord] = {}
    order: list[str] = []
    for row in rows:
        if not isinstance(row, dict):
            raise InputError("indexes.json 的每条记录必须是对象")
        index_id = _require_str(row.get("id"), "指数记录 id")
        value = row.get("value")
        withdrawn_raw = row.get("withdrawn_at")
        record = IndexRecord(
            id=index_id,
            region=_require_str(_require(row, "region", f"指数记录 {index_id}"), f"指数记录 {index_id} region"),
            month=parse_month(_require(row, "month", f"指数记录 {index_id}")),
            component=_require_str(
                _require(row, "component", f"指数记录 {index_id}"), f"指数记录 {index_id} component"
            ),
            value=None if value is None else parse_decimal(value, f"指数记录 {index_id} value"),
            release=parse_time(_require(row, "release", f"指数记录 {index_id}")),
            final=row.get("final") is True,
            replaces=row.get("replaces"),
            withdrawn_at=parse_time(withdrawn_raw) if withdrawn_raw else None,
        )
        previous = by_id.get(index_id)
        if previous is None:
            order.append(index_id)
            by_id[index_id] = record
            continue
        if _same_record(previous, record):
            # 完全相同的重报：保留先发布的一版，不产生新版本。
            continue
        if record.release < previous.release:
            # 迟到的旧版不覆盖已收到的较新版本，但仍算一次独立报送。
            by_id[index_id] = replace(previous, version=previous.version + 1)
        else:
            by_id[index_id] = replace(record, version=previous.version + 1)
    records = [by_id[index_id] for index_id in order]
    _link_revisions(records)
    return records


def _same_record(a: IndexRecord, b: IndexRecord) -> bool:
    return (
        a.region == b.region
        and a.month == b.month
        and a.component == b.component
        and a.value == b.value
        and a.release == b.release
        and a.final == b.final
        and a.replaces == b.replaces
        and a.withdrawn_at == b.withdrawn_at
    )


def _link_revisions(records: list[IndexRecord]) -> None:
    """把 replaces 关系落到 superseded_by，并校验更正只能发生在同一指数组。"""
    by_id = {record.id: record for record in records}
    superseded: dict[str, str] = {}
    for record in records:
        if record.replaces is None:
            continue
        target = by_id.get(record.replaces)
        if target is None:
            raise InputError(f"指数 {record.id} 更正了不存在的记录 {record.replaces}")
        if target.key != record.key:
            raise InputError(
                f"指数 {record.id} 不能跨组更正 {record.replaces}"
                f"（{target.region}/{target.month}/{target.component}）"
            )
        if record.release < target.release:
            raise InputError(f"指数 {record.id} 的更正早于原记录 {target.id} 的发布")
        if target.id in superseded:
            raise InputError(f"指数 {target.id} 被多次更正")
        superseded[target.id] = record.id
    for index, record in enumerate(records):
        if record.id in superseded:
            records[index] = replace(record, superseded_by=superseded[record.id])


# --------------------------------------------------------------------------- accounts


@dataclass(frozen=True)
class SealedSnapshot:
    """封账时落定的那一版金额，作为差额比较的原账。"""

    base_amount: Decimal
    index_amount: Decimal
    floor_amount: Decimal
    floor_shortage_kg: int
    pending_work: tuple[str, ...] = ()
    index_records: tuple[str, ...] = ()
    # 封账时每条实绩的金额与依据，避免之后的重报回头改写原账。
    lines: tuple["SealedLine", ...] = ()

    @property
    def work_amount(self) -> Decimal:
        return self.base_amount + self.index_amount

    @property
    def total_amount(self) -> Optional[Decimal]:
        return None if self.pending_work else self.work_amount + self.floor_amount

    def to_dict(self) -> dict[str, Any]:
        return {
            "base_amount": format(self.base_amount, "f"),
            "index_amount": format(self.index_amount, "f"),
            "floor_amount": format(self.floor_amount, "f"),
            "floor_shortage_kg": self.floor_shortage_kg,
            "pending_work": list(self.pending_work),
            "index_records": list(self.index_records),
            "lines": [line.to_dict() for line in self.lines],
            "total_amount": None if self.total_amount is None else format(self.total_amount, "f"),
        }


@dataclass(frozen=True)
class SealedLine:
    """封账时一条实绩的定价凭据。"""

    record_id: str
    kg: int
    right: Optional[str]
    base_amount: Optional[Decimal]
    index_amount: Optional[Decimal]
    basis_record: Optional[str]
    basis_status: Optional[str]
    status: str

    @property
    def total_amount(self) -> Optional[Decimal]:
        if self.status == "pending":
            return None
        return (self.base_amount or Decimal(0)) + (self.index_amount or Decimal(0))

    def to_dict(self) -> dict[str, Any]:
        return {
            "record": self.record_id,
            "kg": self.kg,
            "right": self.right,
            "base_amount": None if self.base_amount is None else format(self.base_amount, "f"),
            "index_amount": None if self.index_amount is None else format(self.index_amount, "f"),
            "index_record": self.basis_record,
            "index_status": self.basis_status,
            "status": self.status,
        }


@dataclass(frozen=True)
class Closing:
    id: str
    month: str
    signed_at: datetime
    work: tuple[str, ...]
    used_indices: tuple[str, ...]
    booked_floor_shortage_kg: int
    confirmed_by: tuple[str, ...] = ("factory_finance", "customer_finance")
    # 封账当时那一版的金额快照；双方确认后不再随之后的更正变化。
    sealed: Optional["SealedSnapshot"] = None

    @property
    def finance_signed(self) -> bool:
        return self.is_commitment

    @property
    def is_commitment(self) -> bool:
        """只有财务双方都确认，才成为对账承诺。"""
        return len(set(self.confirmed_by)) >= 2


def parse_accounts(raw: dict) -> list[Closing]:
    if not isinstance(raw, dict):
        raise InputError("accounts.json 必须是对象")
    closings: list[Closing] = []
    entries = raw.get("closings")
    if entries is None:
        entries = [raw["closing"]] if raw.get("closing") else []
    if not isinstance(entries, list):
        raise InputError("closings 必须是数组")
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            raise InputError("账期签认记录必须是对象")
        closing_id = _require_str(entry.get("id"), "签认记录 id")
        if closing_id in seen:
            raise InputError(f"签认记录 id 重复：{closing_id}")
        seen.add(closing_id)
        work = entry.get("work") or []
        used = entry.get("used_indices") or []
        if not isinstance(work, list) or not all(isinstance(w, str) for w in work):
            raise InputError(f"签认记录 {closing_id} 的 work 必须为字符串数组")
        if not isinstance(used, list) or not all(isinstance(w, str) for w in used):
            raise InputError(f"签认记录 {closing_id} 的 used_indices 必须为字符串数组")
        if len(set(work)) != len(work):
            raise InputError(f"签认记录 {closing_id} 重复列示同一实绩")
        closings.append(
            Closing(
                id=closing_id,
                month=parse_month(_require(entry, "month", f"签认记录 {closing_id}")),
                signed_at=parse_time(_require(entry, "signed_at", f"签认记录 {closing_id}")),
                work=tuple(work),
                used_indices=tuple(used),
                booked_floor_shortage_kg=_require_int(
                    entry.get("booked_floor_shortage_kg", 0), f"签认记录 {closing_id} 的保底缺额"
                ),
                confirmed_by=_parse_confirmers(entry, closing_id),
                sealed=_parse_sealed(entry.get("sealed"), closing_id),
            )
        )
    return closings


def _parse_confirmers(entry: dict, closing_id: str) -> tuple[str, ...]:
    raw = entry.get("confirmed_by")
    if raw is not None:
        if not isinstance(raw, list) or not all(isinstance(party, str) and party for party in raw):
            raise InputError(f"签认记录 {closing_id} 的 confirmed_by 必须是字符串数组")
        return tuple(raw)
    if entry.get("finance_signed") is False:
        # 只有一方财务签认，尚不构成对账承诺。
        return ("factory_finance",)
    return ("factory_finance", "customer_finance")


def _parse_sealed(raw: Any, closing_id: str) -> Optional[SealedSnapshot]:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise InputError(f"签认记录 {closing_id} 的 sealed 必须是对象")

    def amount(key: str) -> Decimal:
        return parse_decimal(raw.get(key, 0), f"签认记录 {closing_id} 的 sealed.{key}")

    pending = raw.get("pending_work") or []
    records = raw.get("index_records") or []
    if not isinstance(pending, list) or not all(isinstance(w, str) for w in pending):
        raise InputError(f"签认记录 {closing_id} 的 sealed.pending_work 必须是字符串数组")
    if not isinstance(records, list) or not all(isinstance(w, str) for w in records):
        raise InputError(f"签认记录 {closing_id} 的 sealed.index_records 必须是字符串数组")
    lines: list[SealedLine] = []
    for entry in raw.get("lines") or []:
        if not isinstance(entry, dict):
            raise InputError(f"签认记录 {closing_id} 的 sealed.lines 元素必须是对象")
        record_id = _require_str(entry.get("record"), f"签认记录 {closing_id} 的 sealed 明细")
        lines.append(
            SealedLine(
                record_id=record_id,
                kg=_require_int(entry.get("kg", 0), f"签认记录 {closing_id} 的 sealed 明细千克"),
                right=entry.get("right"),
                base_amount=None
                if entry.get("base_amount") is None
                else parse_decimal(entry["base_amount"], "sealed.base_amount"),
                index_amount=None
                if entry.get("index_amount") is None
                else parse_decimal(entry["index_amount"], "sealed.index_amount"),
                basis_record=entry.get("index_record"),
                basis_status=entry.get("index_status"),
                status=entry.get("status") or "priced",
            )
        )
    return SealedSnapshot(
        base_amount=amount("base_amount"),
        index_amount=amount("index_amount"),
        floor_amount=amount("floor_amount"),
        floor_shortage_kg=_require_int(
            raw.get("floor_shortage_kg", 0), f"签认记录 {closing_id} 的 sealed.floor_shortage_kg"
        ),
        pending_work=tuple(pending),
        index_records=tuple(records),
        lines=tuple(lines),
    )


# ------------------------------------------------------------------------------ loads


def load_inputs(
    directory: str | Path,
) -> tuple[Contract, list[ProcessingRecord], list[IndexRecord], list[Closing]]:
    directory = Path(directory)

    def load(name: str) -> Any:
        path = directory / f"{name}.json"
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise InputError(f"缺少输入文件 {path}") from exc
        except json.JSONDecodeError as exc:
            raise InputError(f"{path} 不是有效 JSON：{exc}") from exc

    return (
        parse_contract(load("pricing")),
        parse_processing(load("processing")),
        parse_indexes(load("indexes")),
        parse_accounts(load("accounts")),
    )
