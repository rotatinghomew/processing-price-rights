"""委托加工锁价、实绩与指数月结的交易服务。

服务只追加事实（确认、转让、通知、撤权、回执、封账），所有余额和金额按业务
时点重算。封账记录是某一版的快照，之后的指数更正和跨期实绩只形成与原账
有对应关系的差额，不回头改写已签认的对账承诺。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Any, Iterable, Optional

from .errors import BusinessError, InputError
from .indices import PENDING, IndexBasis, IndexBook
from .model import (
    ApprovedQuote,
    Closing,
    Confirmation,
    Contract,
    IndexRecord,
    Notice,
    ProcessingRecord,
    Right,
    RightCancellation,
    SealedLine,
    SealedSnapshot,
    Transfer,
    load_inputs,
)

CENT = Decimal("0.01")
ZERO = Decimal("0")
_MAX_FIXPOINT = 12


def money(value: Optional[Decimal]) -> Optional[Decimal]:
    if value is None:
        return None
    return value.quantize(CENT, rounding=ROUND_HALF_UP)


def _str(value: Optional[Decimal]) -> Optional[str]:
    return None if value is None else format(value, "f")


@dataclass
class Reservation:
    """一张确认当前被实绩耗用与通知释放的情况。"""

    confirmation: Confirmation
    reported_kg: int = 0
    released_kg: int = 0
    active: bool = True

    @property
    def held_kg(self) -> int:
        """仍为后续实绩保留、不可再被他人锁定的量。"""
        if not self.active:
            return 0
        return max(0, self.confirmation.kg - self.reported_kg - self.released_kg)

    def to_dict(self) -> dict[str, Any]:
        confirmation = self.confirmation
        return {
            "confirmation": confirmation.id,
            "right": confirmation.right,
            "site": confirmation.site,
            "month": confirmation.month,
            "kg": confirmation.kg,
            "confirmed_at": confirmation.confirmed_at.isoformat(),
            "confirmed_by": confirmation.confirmed_by,
            "reported_kg": self.reported_kg,
            "released_kg": self.released_kg,
            "held_kg": self.held_kg,
            "active": self.active,
            "cancelled_at": confirmation.cancelled_at.isoformat() if confirmation.cancelled_at else None,
        }


@dataclass
class WorkLine:
    """一条加工回执在某个业务时点上的定价结果。"""

    record_id: str
    site: str
    month: str
    kg: int
    right: Optional[str]
    confirmation: Optional[str]
    region: str
    status: str  # priced / pending / excluded
    base_amount: Optional[Decimal]
    index_amount: Optional[Decimal]
    total_amount: Optional[Decimal]
    basis_status: Optional[str]
    basis_region: Optional[str]
    basis_record: Optional[str]
    waiting_for: tuple[tuple[str, str, str], ...]
    reason: str
    rework_of: Optional[str] = None
    chargeable: Optional[bool] = None
    counted_kg: int = 0
    confirmations_used: tuple[tuple[str, int], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "record": self.record_id,
            "site": self.site,
            "month": self.month,
            "kg": self.kg,
            "right": self.right,
            "confirmation": self.confirmation,
            "confirmations_used": [{"confirmation": cid, "kg": kg} for cid, kg in self.confirmations_used],
            "region": self.region,
            "status": self.status,
            "base_amount": _str(money(self.base_amount)),
            "index_amount": _str(money(self.index_amount)),
            "total_amount": _str(money(self.total_amount)),
            "index_status": self.basis_status,
            "index_region": self.basis_region,
            "index_record": self.basis_record,
            "waiting_for": ["/".join(key) for key in self.waiting_for],
            "reason": self.reason,
            "rework_of": self.rework_of,
            "chargeable": self.chargeable,
        }


@dataclass
class FloorView:
    owner: str
    month: str
    floor_kg: int
    worked_kg: int
    shortage_kg: int
    amount: Decimal
    sites: dict[str, dict[str, int]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "owner": self.owner,
            "month": self.month,
            "floor_kg": self.floor_kg,
            "worked_kg": self.worked_kg,
            "shortage_kg": self.shortage_kg,
            "amount": _str(money(self.amount)),
            "sites": self.sites,
        }


@dataclass
class ClosingView:
    closing: Closing
    work: list[WorkLine]
    base_amount: Decimal
    index_amount: Decimal
    work_amount: Decimal
    pending_work: list[str]
    floor_shortage_kg: int
    floor_amount: Decimal
    total_amount: Optional[Decimal]
    resolved: bool
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "closing": self.closing.id,
            "month": self.closing.month,
            "signed_at": self.closing.signed_at.isoformat(),
            "committed": self.closing.is_commitment,
            "confirmed_by": list(self.closing.confirmed_by),
            "work": [line.to_dict() for line in self.work],
            "base_amount": _str(money(self.base_amount)),
            "index_amount": _str(money(self.index_amount)),
            "work_amount": _str(money(self.work_amount)),
            "pending_work": list(self.pending_work),
            "floor_shortage_kg": self.floor_shortage_kg,
            "floor_amount": _str(money(self.floor_amount)),
            "total_amount": _str(money(self.total_amount)),
            "resolved": self.resolved,
            "reason": self.reason,
        }


@dataclass
class Adjustment:
    """指数补正或跨期追加实绩形成的、与原账对应的差额。"""

    closing_id: str
    kind: str  # index_revision / late_work / floor_recompute / price_authority
    reference: str
    month: str
    amount: Optional[Decimal]
    kg: int
    determined: bool
    reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "closing": self.closing_id,
            "kind": self.kind,
            "reference": self.reference,
            "month": self.month,
            "kg": self.kg,
            "amount": _str(money(self.amount)),
            "determined": self.determined,
            "reason": self.reason,
            **self.details,
        }


@dataclass
class _State:
    """确认占用分配与实绩价格权归属的固定点结果。"""

    allocation: dict[str, list[tuple[str, int]]]
    released: list[tuple[datetime, str, int]] = field(default_factory=list)
    effective_right: dict[str, Optional[str]] = field(default_factory=dict)

    def released_at(self, confirmation_id: str, moment: datetime) -> int:
        return sum(
            kg
            for at, cid, kg in self.released
            if cid == confirmation_id and at <= moment
        )

    def released_total(self, confirmation_id: str) -> int:
        return sum(kg for _, cid, kg in self.released if cid == confirmation_id)


class SettlementService:
    """以一份合同和四个交换文件为基础的交易服务。"""

    def __init__(
        self,
        contract: Contract,
        work: Iterable[ProcessingRecord],
        indexes: Iterable[IndexRecord],
        closings: Iterable[Closing] = (),
    ):
        self.contract = contract
        self.work: dict[str, ProcessingRecord] = {record.id: record for record in work}
        self.book = IndexBook(list(indexes))
        self.closings: dict[str, Closing] = {closing.id: closing for closing in closings}

        self.confirmations: dict[str, Confirmation] = {
            confirmation.id: confirmation for confirmation in contract.confirmations
        }
        self.transfers: list[Transfer] = list(contract.transfers)
        self.notices: list[Notice] = list(contract.notices)
        self.cancellations: list[RightCancellation] = list(contract.right_cancellations)

        self._cache: Optional[_State] = None
        self._validate_closings()

    # ------------------------------------------------------------------ 载入

    @classmethod
    def from_directory(cls, directory: str) -> "SettlementService":
        contract, work, indexes, closings = load_inputs(directory)
        return cls(contract, work, indexes, closings)

    def _validate_closings(self) -> None:
        for closing in self.closings.values():
            for work_id in closing.work:
                if work_id not in self.work:
                    raise InputError(f"签认记录 {closing.id} 引用了不存在的实绩 {work_id}")
                record = self.work[work_id]
                if record.month != closing.month:
                    raise InputError(
                        f"签认记录 {closing.id} 的账期 {closing.month} 与实绩 {work_id} "
                        f"的加工月份 {record.month} 不一致"
                    )
            for index_id in closing.used_indices:
                if index_id not in self.book.by_id:
                    raise InputError(f"签认记录 {closing.id} 引用了不存在的指数 {index_id}")

    def _invalidate(self) -> None:
        self._cache = None

    # -------------------------------------------------------------- 业务时点

    @property
    def knowledge_at(self) -> datetime:
        """本次交换掌握到的最晚时点，作为“今天”的默认查询截面。"""
        moments: list[datetime] = [record.sent_at for record in self.work.values()]
        moments.extend(record.worked_at for record in self.work.values())
        for record in self.book.records:
            moments.append(record.release)
            if record.withdrawn_at:
                moments.append(record.withdrawn_at)
        moments.extend(closing.signed_at for closing in self.closings.values())
        for confirmation in self.confirmations.values():
            moments.append(confirmation.confirmed_at)
            if confirmation.cancelled_at:
                moments.append(confirmation.cancelled_at)
        moments.extend(transfer.at for transfer in self.transfers)
        moments.extend(notice.at for notice in self.notices)
        moments.extend(cancellation.at for cancellation in self.cancellations)
        if not moments:
            return datetime.now(timezone.utc)
        return max(moments)

    def _as_of(self, as_of: Optional[datetime]) -> datetime:
        return self.knowledge_at if as_of is None else as_of

    # -------------------------------------------------------------- 授权

    def _right(self, right_id: str) -> Right:
        try:
            return self.contract.rights[right_id]
        except KeyError as exc:
            raise BusinessError("unknown_right", f"未知价格权 {right_id}") from exc

    def _cancelled_at(self, right_id: str) -> Optional[datetime]:
        times = [c.at for c in self.cancellations if c.right == right_id]
        return min(times) if times else None

    def _transfers_in(self, right_id: str, site: str, at: datetime) -> list[Transfer]:
        return [
            transfer
            for transfer in self.transfers
            if transfer.right == right_id
            and transfer.to_site == site
            and transfer.at <= at
        ]

    def _transfers_out(self, right_id: str, at: datetime) -> list[Transfer]:
        return [
            transfer for transfer in self.transfers if transfer.right == right_id and transfer.at <= at
        ]

    def authorized(self, right_id: str, site: str, moment: datetime) -> bool:
        """在 moment 这个时点，site 是否有权使用该价格权。"""
        right = self._right(right_id)
        cancelled = self._cancelled_at(right_id)
        if cancelled is not None and moment >= cancelled:
            return False
        if site == right.site:
            return True
        return any(transfer.to_site == site for transfer in self._transfers_in(right_id, site, moment))

    def _capacity(self, right_id: str, site: str, at: datetime) -> int:
        """截至 at，该厂点在这项价格权下可用的千克数（含已转让进来的量）。"""
        right = self._right(right_id)
        if site == right.site:
            capacity = right.max_kg - sum(transfer.kg for transfer in self._transfers_out(right_id, at))
        else:
            capacity = sum(transfer.kg for transfer in self._transfers_in(right_id, site, at))
        return max(0, capacity)

    # ------------------------------------- 确认占用与价格权归属：固定点分配

    def _state(self) -> _State:
        if self._cache is not None:
            return self._cache
        released = {confirmation.id: 0 for confirmation in self.confirmations.values()}
        allocation: dict[str, list[tuple[str, int]]] = {}
        for _ in range(_MAX_FIXPOINT):
            allocation = self._allocate(released)
            new_released = self._release_amounts(allocation)
            if new_released == released:
                break
            released = new_released
        effective = self._assign_rights(allocation)
        self._cache = _State(
            allocation=allocation,
            released=self._release_entries(allocation),
            effective_right=effective,
        )
        return self._cache

    def _candidate_confirmations(self, record: ProcessingRecord) -> list[Confirmation]:
        candidates = []
        for confirmation in self.confirmations.values():
            if confirmation.site != record.site or confirmation.month != record.month:
                continue
            if confirmation.confirmed_at > record.worked_at:
                continue
            if confirmation.cancelled_at is not None and confirmation.cancelled_at <= record.worked_at:
                continue
            if record.right is not None and confirmation.right != record.right:
                continue
            if not self.authorized(confirmation.right, record.site, record.worked_at):
                continue
            candidates.append(confirmation)
        return sorted(candidates, key=lambda c: (c.confirmed_at, c.id))

    def _allocate(self, released: dict[str, int]) -> dict[str, list[tuple[str, int]]]:
        allocation: dict[str, list[tuple[str, int]]] = {}
        used: dict[str, int] = defaultdict(int)
        for record in sorted(self.work.values(), key=lambda r: (r.worked_at, r.sent_at, r.id)):
            if record.rework_of is not None or record.kg == 0:
                continue
            remaining = record.kg
            for confirmation in self._candidate_confirmations(record):
                free = confirmation.kg - released.get(confirmation.id, 0) - used[confirmation.id]
                if free <= 0:
                    continue
                take = min(remaining, free)
                allocation.setdefault(record.id, []).append((confirmation.id, take))
                used[confirmation.id] += take
                remaining -= take
                if remaining == 0:
                    break
        return allocation

    def _release_amounts(self, allocation: dict[str, list[tuple[str, int]]]) -> dict[str, int]:
        released = {confirmation.id: 0 for confirmation in self.confirmations.values()}
        for _, confirmation_id, kg in self._release_entries(allocation):
            released[confirmation_id] += kg
        return released

    def _release_entries(
        self, allocation: dict[str, list[tuple[str, int]]]
    ) -> list[tuple[datetime, str, int]]:
        """按通知时点回放，返回 (通知时间, 确认, 释放量)。

        一张确认只释放它在通知时点尚未被实绩耗用的量，因此后续到的退单
        不会释放已经加工的部分。
        """
        entries: list[tuple[datetime, str, int]] = []
        released = {confirmation.id: 0 for confirmation in self.confirmations.values()}
        for notice in sorted(self.notices, key=lambda n: (n.at, n.id)):
            if notice.confirmation_id is not None:
                targets = [self.confirmations[notice.confirmation_id]]
            else:
                targets = sorted(
                    (
                        confirmation
                        for confirmation in self.confirmations.values()
                        if confirmation.site == notice.site and confirmation.month == notice.month
                    ),
                    key=lambda c: (c.confirmed_at, c.id),
                )
            remaining = notice.kg
            for confirmation in targets:
                if remaining <= 0:
                    break
                if confirmation.confirmed_at > notice.at:
                    # 通知早于确认，不能预先释放尚不存在的保留量。
                    continue
                if notice.confirmation_id is None:
                    if confirmation.cancelled_at is not None and confirmation.cancelled_at <= notice.at:
                        continue
                worked = sum(
                    allocated
                    for record_id, parts in allocation.items()
                    for confirmation_id, allocated in parts
                    if confirmation_id == confirmation.id
                    and self.work[record_id].worked_at <= notice.at
                )
                free = max(0, confirmation.kg - worked - released[confirmation.id])
                take = min(remaining, free)
                if take:
                    entries.append((notice.at, confirmation.id, take))
                released[confirmation.id] += take
                remaining -= take
        return entries

    def _assign_rights(
        self, allocation: dict[str, list[tuple[str, int]]]
    ) -> dict[str, Optional[str]]:
        """按加工日期顺序给每条实绩归属价格权。

        显式引用的价格权优先；未引用时先看同厂点同月确认所用的价格权，
        再按受权范围与剩余容量归入最早可用的一项。
        """
        consumed: dict[tuple[str, str], int] = defaultdict(int)
        effective: dict[str, Optional[str]] = {}
        for record in sorted(self.work.values(), key=lambda r: (r.worked_at, r.sent_at, r.id)):
            if record.rework_of is not None:
                effective[record.id] = None
                continue
            right_id = record.right
            if right_id is not None and not (
                self.authorized(right_id, record.site, record.worked_at)
                and self._right(right_id).month == record.month
            ):
                # 显式引用在加工时点不成立时，不把这条实绩计入该价格权的授权量。
                effective[record.id] = None
                continue
            if right_id is None:
                for confirmation_id, _ in allocation.get(record.id, ()):
                    right_id = self.confirmations[confirmation_id].right
                    break
            if right_id is None:
                for right in sorted(self.contract.rights.values(), key=lambda r: r.id):
                    if right.month != record.month:
                        continue
                    if not self.authorized(right.id, record.site, record.worked_at):
                        continue
                    capacity = self._capacity(right.id, record.site, record.worked_at)
                    if consumed[(right.id, record.site)] + record.kg <= capacity:
                        right_id = right.id
                        break
            effective[record.id] = right_id
            if right_id is not None:
                consumed[(right_id, record.site)] += record.kg
        return effective

    def _record_confirmations(self, record_id: str) -> tuple[tuple[str, int], ...]:
        return tuple(self._state().allocation.get(record_id, ()))

    def _record_confirmation(self, record_id: str) -> Optional[str]:
        parts = self._record_confirmations(record_id)
        if not parts:
            return None
        return max(parts, key=lambda part: (part[1], part[0]))[0]

    def _released(self, confirmation_id: str) -> int:
        return self._state().released_total(confirmation_id)

    def _active(self, confirmation: Confirmation, moment: datetime) -> bool:
        if confirmation.confirmed_at > moment:
            return False
        return confirmation.cancelled_at is None or confirmation.cancelled_at > moment

    def _held(self, confirmation: Confirmation, moment: Optional[datetime] = None) -> int:
        moment = self._as_of(moment)
        if not self._active(confirmation, moment):
            return 0
        cancelled = self._cancelled_at(confirmation.right)
        if cancelled is not None and moment >= cancelled:
            # 价格权撤回后，未加工部分不再保留给新单。
            return 0
        state = self._state()
        reported = sum(
            allocated
            for record_id, parts in state.allocation.items()
            for confirmation_id, allocated in parts
            if confirmation_id == confirmation.id
            and self.work[record_id].worked_at <= moment
        )
        return max(0, confirmation.kg - reported - state.released_at(confirmation.id, moment))

    # --------------------------------------------------------- 价格权归属

    def _effective_right(self, record_id: str) -> Optional[str]:
        return self._state().effective_right.get(record_id)

    def _work_consumption(
        self,
        right_id: str,
        site: str,
        at: Optional[datetime] = None,
        exclude: Optional[str] = None,
    ) -> int:
        effective = self._state().effective_right
        total = 0
        for record in self.work.values():
            if record.id == exclude or record.rework_of is not None:
                continue
            if record.site != site:
                continue
            if at is not None and record.worked_at > at:
                continue
            if effective.get(record.id) == right_id:
                total += record.kg
        return total

    # -------------------------------------------------------------- 查询

    def lockable(
        self,
        site: str,
        right_id: Optional[str] = None,
        month: Optional[str] = None,
        at: Optional[datetime] = None,
    ) -> dict[str, Any]:
        """销售在开新单前查询：该厂点还能锁多少。"""
        moment = self._as_of(at)
        if site not in self.contract.sites:
            raise BusinessError("unknown_site", f"未知厂点 {site}")
        result: list[dict[str, Any]] = []
        for right in sorted(self.contract.rights.values(), key=lambda r: r.id):
            if right_id is not None and right.id != right_id:
                continue
            if month is not None and right.month != month:
                continue
            if not self.authorized(right.id, site, moment):
                continue
            capacity = self._capacity(right.id, site, moment)
            consumed = self._work_consumption(right.id, site, at=moment)
            # 未完工的确认量仍保留，包括按确认锁定后尚未转出的部分。
            held = sum(
                self._held(confirmation, moment)
                for confirmation in self.confirmations.values()
                if confirmation.right == right.id and confirmation.site == site
            )
            result.append(
                {
                    "right": right.id,
                    "site": site,
                    "month": right.month,
                    "capacity_kg": capacity,
                    "worked_kg": consumed,
                    "held_kg": held,
                    "lockable_kg": max(0, capacity - consumed - held),
                    "quote_limit": right.quote_limit.isoformat(),
                }
            )
        return {
            "site": site,
            "as_of": moment.isoformat(),
            "rights": result,
            "lockable_kg": sum(row["lockable_kg"] for row in result),
        }

    def reservations(
        self,
        month: Optional[str] = None,
        site: Optional[str] = None,
    ) -> list[Reservation]:
        moment = self.knowledge_at
        rows: list[Reservation] = []
        allocation = self._state().allocation
        for confirmation in sorted(self.confirmations.values(), key=lambda c: (c.confirmed_at, c.id)):
            if month is not None and confirmation.month != month:
                continue
            if site is not None and confirmation.site != site:
                continue
            reported = sum(
                allocated
                for parts in allocation.values()
                for confirmation_id, allocated in parts
                if confirmation_id == confirmation.id
            )
            rows.append(
                Reservation(
                    confirmation=confirmation,
                    reported_kg=reported,
                    released_kg=self._released(confirmation.id),
                    active=self._active(confirmation, moment),
                )
            )
        return rows

    def floor_outstanding(self, month: str, at: Optional[datetime] = None) -> dict[str, Any]:
        """谁仍欠多少保底：按合同约定跟随厂点或跟随法人。"""
        return self._floor(self._as_of(at), month).to_dict()

    def _floor(self, moment: datetime, month: str) -> FloorView:
        contract = self.contract
        if contract.floor_owner == "legal":
            floor = sum(site.floor_kg for site in contract.sites.values())
            worked = sum(
                record.kg
                for record in self.work.values()
                if record.rework_of is None and record.month == month and record.sent_at <= moment
            )
            shortage = max(0, floor - worked)
            return FloorView(
                owner="legal",
                month=month,
                floor_kg=floor,
                worked_kg=worked,
                shortage_kg=shortage,
                amount=shortage * contract.floor_charge_per_kg,
                sites={},
            )
        sites: dict[str, dict[str, int]] = {}
        for site in contract.sites.values():
            worked = sum(
                record.kg
                for record in self.work.values()
                if record.rework_of is None
                and record.site == site.site
                and record.month == month
                and record.sent_at <= moment
            )
            sites[site.site] = {
                "floor_kg": site.floor_kg,
                "worked_kg": worked,
                "shortage_kg": max(0, site.floor_kg - worked),
            }
        shortage_total = sum(item["shortage_kg"] for item in sites.values())
        return FloorView(
            owner="site",
            month=month,
            floor_kg=sum(site.floor_kg for site in contract.sites.values()),
            worked_kg=sum(item["worked_kg"] for item in sites.values()),
            shortage_kg=shortage_total,
            amount=shortage_total * contract.floor_charge_per_kg,
            sites=sites,
        )

    # -------------------------------------------------------------- 追加事实

    def confirm(
        self,
        confirmation_id: str,
        right_id: str,
        site: str,
        month: str,
        kg: int,
        at: datetime,
        note: str = "",
        confirmed_by: str = "customer",
    ) -> Confirmation:
        """客户（或受权厂点）在报价期限内确认某月最多覆盖量。"""
        right = self._right(right_id)
        if confirmation_id in self.confirmations:
            raise BusinessError("duplicate_confirmation", f"确认 {confirmation_id} 已存在")
        if kg <= 0:
            raise BusinessError("invalid_kg", "确认量必须大于零")
        if site not in self.contract.sites:
            raise BusinessError("unknown_site", f"未知厂点 {site}")
        if month != right.month:
            raise BusinessError("wrong_month", f"价格权 {right_id} 只覆盖 {right.month}")
        if at > right.quote_limit:
            raise BusinessError(
                "quote_expired", f"价格权 {right_id} 的报价期限到 {right.quote_limit.isoformat()}"
            )
        if not self.authorized(right_id, site, at):
            raise BusinessError(
                "unauthorized_site", f"厂点 {site} 在 {at.isoformat()} 无权使用价格权 {right_id}"
            )
        if confirmed_by != "customer" and confirmed_by != site:
            raise BusinessError(
                "unauthorized_confirmer",
                f"确认方 {confirmed_by} 必须是客户本人或受权厂点 {site}",
            )
        available = self.lockable(site, right_id=right_id, month=month, at=at)["lockable_kg"]
        if kg > available:
            raise BusinessError(
                "over_balance",
                f"厂点 {site} 在价格权 {right_id} 下只有 {available} 千克可锁，申请 {kg} 千克",
                available_kg=available,
            )
        confirmation = Confirmation(
            id=confirmation_id,
            right=right_id,
            site=site,
            month=month,
            kg=kg,
            confirmed_at=at,
            confirmed_by=confirmed_by,
            note=note,
        )
        self.confirmations[confirmation.id] = confirmation
        self._invalidate()
        return confirmation

    def transfer(
        self,
        transfer_id: str,
        right_id: str,
        from_site: str,
        to_site: str,
        kg: int,
        at: datetime,
    ) -> Transfer:
        """未开工的量转给同一合同的另一厂点。"""
        right = self._right(right_id)
        if any(transfer.id == transfer_id for transfer in self.transfers):
            raise BusinessError("duplicate_transfer", f"转让 {transfer_id} 已存在")
        if kg <= 0:
            raise BusinessError("invalid_kg", "转让量必须大于零")
        if to_site not in self.contract.sites:
            raise BusinessError("unknown_site", f"未知厂点 {to_site}")
        if from_site != right.site:
            raise BusinessError("unauthorized_site", f"价格权 {right_id} 的转出方应为 {right.site}")
        if to_site == from_site:
            raise BusinessError("same_site", "转出与转入厂点相同")
        if at > right.quote_limit:
            raise BusinessError("quote_expired", f"价格权 {right_id} 的报价期限已过")
        if not self.authorized(right_id, from_site, at):
            raise BusinessError("right_cancelled", f"价格权 {right_id} 在 {at.isoformat()} 已不可用")
        available = self.lockable(from_site, right_id=right_id, month=right.month, at=at)["lockable_kg"]
        if kg > available:
            raise BusinessError(
                "over_balance",
                f"厂点 {from_site} 只有 {available} 千克未用可转，申请 {kg} 千克",
                available_kg=available,
            )
        transfer = Transfer(
            id=transfer_id,
            right=right_id,
            from_site=from_site,
            to_site=to_site,
            kg=kg,
            at=at,
        )
        self.transfers.append(transfer)
        self._invalidate()
        return transfer

    def release(
        self,
        notice_id: str,
        kind: str,
        site: str,
        month: str,
        kg: int,
        at: datetime,
        confirmation_id: Optional[str] = None,
        note: str = "",
    ) -> Notice:
        """退单或停机通知：释放尚未加工的保留量。"""
        if any(notice.id == notice_id for notice in self.notices):
            raise BusinessError("duplicate_notice", f"通知 {notice_id} 已存在")
        if kind not in {"cancellation", "shutdown"}:
            raise BusinessError("invalid_kind", "通知类型只能是 cancellation 或 shutdown")
        if kg <= 0:
            raise BusinessError("invalid_kg", "释放量必须大于零")
        if confirmation_id is not None:
            if confirmation_id not in self.confirmations:
                raise BusinessError("unknown_confirmation", f"未知确认 {confirmation_id}")
            if self.confirmations[confirmation_id].site != site:
                raise BusinessError("wrong_site", "通知厂点与确认厂点不一致")
        releasable = 0
        for confirmation in self.confirmations.values():
            if confirmation_id is not None and confirmation.id != confirmation_id:
                continue
            if confirmation.site != site or confirmation.month != month:
                continue
            releasable += self._held(confirmation, at)
        if kg > releasable:
            raise BusinessError(
                "over_release",
                f"只有 {releasable} 千克尚未加工可释放，申请 {kg} 千克",
                available_kg=releasable,
            )
        notice = Notice(
            id=notice_id,
            kind=kind,
            site=site,
            month=month,
            kg=kg,
            at=at,
            confirmation_id=confirmation_id,
            note=note,
        )
        self.notices.append(notice)
        self._invalidate()
        return notice

    def cancel_right(self, right_id: str, at: datetime, note: str = "") -> RightCancellation:
        """撤回价格权：只影响此刻之后的实绩，不追溯已发生的加工。"""
        if right_id not in self.contract.rights:
            raise BusinessError("unknown_right", f"未知价格权 {right_id}")
        if self._cancelled_at(right_id) is not None:
            raise BusinessError("already_cancelled", f"价格权 {right_id} 已撤回")
        cancellation = RightCancellation(right=right_id, at=at, note=note)
        self.cancellations.append(cancellation)
        self._invalidate()
        return cancellation

    def report_work(self, record: ProcessingRecord) -> WorkLine:
        """工厂报入或重报一条加工回执；重报以 id 覆盖，不重复耗用余额。"""
        if record.kg < 0:
            raise BusinessError("invalid_kg", "加工量不能为负")
        if record.site not in self.contract.sites:
            raise BusinessError("unknown_site", f"未知厂点 {record.site}")
        if record.rework_of is not None:
            original = self.work.get(record.rework_of)
            if original is None:
                raise BusinessError("unknown_original", f"返工指向不存在的原记录 {record.rework_of}")
            if original.rework_of is not None:
                raise BusinessError("rework_of_rework", "返工不能指向另一条返工记录")
            if record.cause is None:
                raise BusinessError("missing_cause", "返工必须说明原因")

        previous = self.work.get(record.id)
        self.work[record.id] = record
        self._invalidate()
        try:
            if record.rework_of is None:
                self._check_work_authorization(record)
        except Exception:
            if previous is None:
                del self.work[record.id]
            else:
                self.work[record.id] = previous
            self._invalidate()
            raise
        return self.price_work(record.id, self.knowledge_at)

    def _check_work_authorization(self, record: ProcessingRecord) -> None:
        if record.right is not None:
            right = self._right(record.right)
            if record.month != right.month:
                raise BusinessError(
                    "wrong_month",
                    f"实绩 {record.id} 的加工月份 {record.month} 与价格权 {right.id} 的 {right.month} 不一致",
                )
            if not self.authorized(right.id, record.site, record.worked_at):
                raise BusinessError(
                    "unauthorized_site",
                    f"厂点 {record.site} 在 {record.worked_at.isoformat()} 无权使用价格权 {right.id}",
                )
        right_id = self._effective_right(record.id)
        if right_id is None:
            return
        right = self._right(right_id)
        capacity = self._capacity(right.id, record.site, record.worked_at)
        consumed = self._work_consumption(right.id, record.site, at=record.worked_at, exclude=record.id)
        if consumed + record.kg > capacity:
            raise BusinessError(
                "over_authorized",
                f"价格权 {right.id} 在厂点 {record.site} 的授权量为 {capacity} 千克，"
                f"已用 {consumed} 千克，本条 {record.kg} 千克超出",
                capacity_kg=capacity,
                used_kg=consumed,
            )

    # ------------------------------------------------------------------ 定价

    def _basis_for(self, record: ProcessingRecord, as_of: datetime) -> tuple[IndexBasis, str]:
        """地区取实际加工厂点所在地区，月份取实际加工日期所在账期。"""
        region = self.contract.site_region(record.site)
        basis = self.book.resolve(
            region, record.month, self.contract.index_component, as_of, self.contract
        )
        return basis, region

    def _quote_for(self, record: ProcessingRecord) -> Optional[ApprovedQuote]:
        """未锁基础价时适用的签认非锁价报价。

        必须在加工时点之前已经签认，且报价本身未指定价格权或指定了
        本条实绩实际使用的价格权。
        """
        right_id = self._effective_right(record.id)
        quotes = [
            quote
            for quote in self.contract.quotes
            if quote.site == record.site
            and quote.month == record.month
            and quote.approved_at <= record.worked_at
            and (quote.right is None or quote.right == right_id)
        ]
        if not quotes:
            return None
        return max(quotes, key=lambda q: (q.approved_at, q.id))

    def _pending_line(
        self,
        record: ProcessingRecord,
        *,
        right: Optional[str],
        region: str,
        basis: Optional[IndexBasis],
        base_amount: Optional[Decimal],
        reason: str,
        waiting_for: tuple[tuple[str, str, str], ...] = (),
    ) -> WorkLine:
        return WorkLine(
            record_id=record.id,
            site=record.site,
            month=record.month,
            kg=record.kg,
            right=right,
            confirmation=self._record_confirmation(record.id),
            confirmations_used=self._record_confirmations(record.id),
            region=region,
            status="pending",
            base_amount=base_amount,
            index_amount=None,
            total_amount=None,
            basis_status=basis.status if basis else PENDING,
            basis_region=basis.region_used if basis else None,
            basis_record=basis.record_id if basis else None,
            waiting_for=waiting_for or (basis.waiting_for if basis else ()),
            reason=reason,
            counted_kg=record.kg,
        )

    def _price_components(self, record: ProcessingRecord, as_of: datetime) -> WorkLine:
        basis, region = self._basis_for(record, as_of)
        right_id = self._effective_right(record.id)

        if right_id is None:
            if self.contract.locked_base_per_kg is not None:
                # 合同有锁定基础价时，未使用锁价权即无从计价，需销售确认价格权。
                return self._pending_line(
                    record,
                    right=None,
                    region=region,
                    basis=basis,
                    base_amount=None,
                    reason="实绩未归入任何受权价格权，需确认所用锁价权",
                )
            quote = self._quote_for(record)
            if quote is None:
                return self._pending_line(
                    record,
                    right=None,
                    region=region,
                    basis=basis,
                    base_amount=None,
                    reason="既未使用锁价，也没有签认的非锁价报价",
                )
            # 签认的非锁价报价是一口价，不再叠加指数。
            amount = money(Decimal(record.kg) * quote.price_per_kg)
            return WorkLine(
                record_id=record.id,
                site=record.site,
                month=record.month,
                kg=record.kg,
                right=None,
                confirmation=self._record_confirmation(record.id),
                confirmations_used=self._record_confirmations(record.id),
                region=region,
                status="priced",
                base_amount=amount,
                index_amount=ZERO,
                total_amount=amount,
                basis_status="quoted",
                basis_region=region,
                basis_record=quote.id,
                waiting_for=(),
                reason="按签认的非锁价报价",
                counted_kg=record.kg,
            )

        base_per_kg = self.contract.locked_base_per_kg
        if base_per_kg is None:
            return self._pending_line(
                record,
                right=right_id,
                region=region,
                basis=basis,
                base_amount=None,
                reason="锁价实绩缺少锁定的基础价",
            )

        base_amount = money(Decimal(record.kg) * base_per_kg)
        if not basis.determined:
            return self._pending_line(
                record,
                right=right_id,
                region=region,
                basis=basis,
                base_amount=base_amount,
                reason=basis.reason,
            )

        index_amount = money(Decimal(record.kg) * self.contract.index_factor * basis.value)
        return WorkLine(
            record_id=record.id,
            site=record.site,
            month=record.month,
            kg=record.kg,
            right=right_id,
            confirmation=self._record_confirmation(record.id),
            confirmations_used=self._record_confirmations(record.id),
            region=region,
            status="priced",
            base_amount=base_amount,
            index_amount=index_amount,
            total_amount=base_amount + index_amount,
            basis_status=basis.status,
            basis_region=basis.region_used,
            basis_record=basis.record_id,
            waiting_for=basis.waiting_for,
            reason=basis.reason,
            counted_kg=record.kg,
        )

    def _rework_line(self, record: ProcessingRecord, as_of: datetime) -> WorkLine:
        original = self.work[record.rework_of]
        chargeable = record.cause in self.contract.rework_chargeable
        base_line = self.price_work(original.id, as_of)
        if not chargeable:
            return WorkLine(
                record_id=record.id,
                site=record.site,
                month=record.month,
                kg=record.kg,
                right=None,
                confirmation=None,
                region=self.contract.site_region(record.site),
                status="excluded",
                base_amount=ZERO,
                index_amount=ZERO,
                total_amount=ZERO,
                basis_status=None,
                basis_region=None,
                basis_record=None,
                waiting_for=(),
                reason=f"合同未将 {record.cause} 列为另收费返工，不重复计价、不重复耗用余额",
                rework_of=record.rework_of,
                chargeable=False,
                counted_kg=0,
            )
        if base_line.total_amount is None:
            return WorkLine(
                record_id=record.id,
                site=record.site,
                month=record.month,
                kg=record.kg,
                right=None,
                confirmation=None,
                region=base_line.region,
                status="pending",
                base_amount=None,
                index_amount=None,
                total_amount=None,
                basis_status=base_line.basis_status,
                basis_region=base_line.basis_region,
                basis_record=base_line.basis_record,
                waiting_for=base_line.waiting_for,
                reason="另收费返工所依原记录尚未定价",
                rework_of=record.rework_of,
                chargeable=True,
                counted_kg=0,
            )
        # 另收费返工按原记录的单价单独计费，但不再次耗用锁价余额或保底量。
        unit = base_line.total_amount / original.kg if original.kg else ZERO
        amount = money(unit * record.kg)
        return WorkLine(
            record_id=record.id,
            site=record.site,
            month=record.month,
            kg=record.kg,
            right=None,
            confirmation=None,
            region=base_line.region,
            status="priced",
            base_amount=amount,
            index_amount=ZERO,
            total_amount=amount,
            basis_status=base_line.basis_status,
            basis_region=base_line.basis_region,
            basis_record=base_line.basis_record,
            waiting_for=base_line.waiting_for,
            reason=f"合同将 {record.cause} 列为另收费返工，按原记录单价计费",
            rework_of=record.rework_of,
            chargeable=True,
            counted_kg=0,
        )

    def price_work(self, record_id: str, as_of: Optional[datetime] = None) -> WorkLine:
        """按指定业务时点给一条实绩定价。"""
        moment = self._as_of(as_of)
        if record_id not in self.work:
            raise BusinessError("unknown_work", f"未知实绩 {record_id}")
        record = self.work[record_id]
        if record.rework_of is not None:
            return self._rework_line(record, moment)
        if record.sent_at > moment:
            return self._pending_line(
                record,
                right=record.right,
                region=self.contract.site_region(record.site),
                basis=None,
                base_amount=None,
                reason=f"实绩 {record.sent_at.isoformat()} 才送达，{moment.isoformat()} 尚未收到",
            )
        return self._price_components(record, moment)

    # ------------------------------------------------------------------ 月结

    def close(
        self,
        closing_id: str,
        month: str,
        work_ids: Iterable[str],
        signed_at: datetime,
        confirmed_by: tuple[str, ...] = ("factory_finance", "customer_finance"),
    ) -> ClosingView:
        """按业务时点把一段加工明细封成账；只有财务双方确认才是承诺。"""
        work_ids = list(dict.fromkeys(work_ids))
        if any(closing.id == closing_id for closing in self.closings.values()):
            raise BusinessError("duplicate_closing", f"签认记录 {closing_id} 已存在")
        committing = len(set(confirmed_by)) >= 2
        if committing:
            for existing in self.closings.values():
                if existing.month == month and existing.is_commitment:
                    raise BusinessError(
                        "month_already_committed",
                        f"{month} 已有对账承诺 {existing.id}；后续差异应走差额调整",
                    )
        for work_id in work_ids:
            if work_id not in self.work:
                raise BusinessError("unknown_work", f"未知实绩 {work_id}")
            record = self.work[work_id]
            if record.month != month:
                raise BusinessError(
                    "wrong_month", f"实绩 {work_id} 的加工月份是 {record.month}，不能计入 {month}"
                )
            if record.sent_at > signed_at:
                raise BusinessError(
                    "not_reported", f"实绩 {work_id} 在 {signed_at.isoformat()} 尚未送达，不能封账"
                )
            effective = self._effective_right(record.id)
            if effective is not None and record.rework_of is None:
                for cancellation in self.cancellations:
                    if cancellation.right == effective and record.worked_at >= cancellation.at:
                        raise BusinessError(
                            "right_cancelled",
                            f"实绩 {work_id} 加工时价格权 {effective} 已撤回，不能按锁价封账",
                        )
        lines = [self.price_work(work_id, signed_at) for work_id in work_ids]
        closing = Closing(
            id=closing_id,
            month=month,
            signed_at=signed_at,
            work=tuple(work_ids),
            used_indices=tuple(sorted({line.basis_record for line in lines if line.basis_record})),
            booked_floor_shortage_kg=self._floor(signed_at, month).shortage_kg,
            confirmed_by=tuple(confirmed_by),
        )
        self.closings[closing.id] = closing
        if closing.is_commitment:
            closing = replace(closing, sealed=self._sealed_snapshot(closing))
            self.closings[closing.id] = closing
        return self._closing_view(closing, signed_at)

    def confirm_closing(
        self,
        closing_id: str,
        party: str,
        at: datetime,
    ) -> ClosingView:
        """财务另一方补签；双方到齐后成为对账承诺，落定当时那一版。"""
        closing = self._closing(closing_id)
        if party in closing.confirmed_by:
            raise BusinessError("already_confirmed", f"{party} 已确认 {closing_id}")
        confirmed = tuple(dict.fromkeys((*closing.confirmed_by, party)))
        if len(set(confirmed)) >= 2 and not closing.is_commitment:
            for existing in self.closings.values():
                if existing.id != closing_id and existing.month == closing.month and existing.is_commitment:
                    raise BusinessError(
                        "month_already_committed",
                        f"{closing.month} 已有对账承诺 {existing.id}",
                    )
        updated = Closing(
            id=closing.id,
            month=closing.month,
            signed_at=closing.signed_at,
            work=closing.work,
            used_indices=closing.used_indices,
            booked_floor_shortage_kg=closing.booked_floor_shortage_kg,
            confirmed_by=confirmed,
            sealed=closing.sealed,
        )
        self.closings[closing_id] = updated
        if updated.is_commitment and updated.sealed is None:
            # 双方确认的那一刻落定金额，此后指数更正只形成差额。
            updated = replace(updated, sealed=self._sealed_snapshot(updated))
            self.closings[closing_id] = updated
        return self._closing_view(updated, updated.signed_at)

    def _sealed_snapshot(self, closing: Closing) -> SealedSnapshot:
        """封账时落定的金额：有快照用快照，否则按封账时点重算。

        重算只是兼容没有快照的旧记录；一旦有快照，之后的指数更正和
        工厂重报都不再改变原账。
        """
        if closing.sealed is not None:
            return closing.sealed
        lines = [self.price_work(work_id, closing.signed_at) for work_id in closing.work]
        base = sum((line.base_amount or ZERO) for line in lines)
        index = sum((line.index_amount or ZERO) for line in lines)
        pending = tuple(line.record_id for line in lines if line.total_amount is None)
        floor_shortage = self._floor(closing.signed_at, closing.month).shortage_kg
        if closing.booked_floor_shortage_kg:
            floor_shortage = min(floor_shortage, closing.booked_floor_shortage_kg)
        return SealedSnapshot(
            base_amount=base,
            index_amount=index,
            floor_amount=floor_shortage * self.contract.floor_charge_per_kg,
            floor_shortage_kg=floor_shortage,
            pending_work=pending,
            index_records=tuple(sorted({line.basis_record for line in lines if line.basis_record})),
            lines=tuple(
                SealedLine(
                    record_id=line.record_id,
                    kg=line.kg,
                    right=line.right,
                    base_amount=line.base_amount,
                    index_amount=line.index_amount,
                    basis_record=line.basis_record,
                    basis_status=line.basis_status,
                    status=line.status,
                )
                for line in lines
            ),
        )

    def _sealed_line_view(self, sealed: SealedLine, as_of: datetime) -> WorkLine:
        """把封存的明细还原成可比较的定价行。"""
        record = self.work.get(sealed.record_id)
        return WorkLine(
            record_id=sealed.record_id,
            site=record.site if record else "",
            month=record.month if record else "",
            kg=sealed.kg,
            right=sealed.right,
            confirmation=None,
            region=self.contract.site_region(record.site) if record else "",
            status=sealed.status,
            base_amount=sealed.base_amount,
            index_amount=sealed.index_amount,
            total_amount=sealed.total_amount,
            basis_status=sealed.basis_status,
            basis_region=None,
            basis_record=sealed.basis_record,
            waiting_for=(),
            reason="封账时落定的版本",
            counted_kg=sealed.kg,
        )

    def _closing_view(self, closing: Closing, as_of: datetime) -> ClosingView:
        lines = [self.price_work(work_id, as_of) for work_id in closing.work]
        base = sum((line.base_amount or ZERO) for line in lines)
        index = sum((line.index_amount or ZERO) for line in lines)
        pending = [line.record_id for line in lines if line.total_amount is None]
        work_amount = sum((line.total_amount or ZERO) for line in lines)
        floor = self._floor(as_of, closing.month)
        shortage = floor.shortage_kg
        if closing.booked_floor_shortage_kg:
            # 已签的缺量金额只按原账冲回，不因后续变化再新增占用。
            shortage = min(shortage, closing.booked_floor_shortage_kg)
        floor_amount = shortage * self.contract.floor_charge_per_kg
        total = None if pending else work_amount + floor_amount
        return ClosingView(
            closing=closing,
            work=lines,
            base_amount=base,
            index_amount=index,
            work_amount=work_amount,
            pending_work=pending,
            floor_shortage_kg=shortage,
            floor_amount=floor_amount,
            total_amount=total,
            resolved=not pending,
            reason="" if not pending else "部分实绩仍在等指数或报价依据",
        )

    def _closing(self, closing_id: str) -> Closing:
        try:
            return self.closings[closing_id]
        except KeyError as exc:
            raise BusinessError("unknown_closing", f"未知签认记录 {closing_id}") from exc

    def sealed_view(self, closing_id: str) -> ClosingView:
        """按封账当时那一版重看；之后的指数更正或重报不改写这一版。"""
        closing = self._closing(closing_id)
        sealed = self._sealed_snapshot(closing)
        lines = [
            self._sealed_line_view(sealed_line, closing.signed_at)
            for sealed_line in sealed.lines
        ] or [self.price_work(work_id, closing.signed_at) for work_id in closing.work]
        base = sealed.base_amount
        index = sealed.index_amount
        floor_amount = sealed.floor_amount
        work_amount = sealed.work_amount
        pending = list(sealed.pending_work)
        total = sealed.total_amount
        return ClosingView(
            closing=closing,
            work=lines,
            base_amount=base,
            index_amount=index,
            work_amount=work_amount,
            pending_work=pending,
            floor_shortage_kg=sealed.floor_shortage_kg,
            floor_amount=floor_amount,
            total_amount=total,
            resolved=not pending,
            reason="" if not pending else "原账仍有待定金额，待依据齐备后按差额补记",
        )

    def current_view(self, closing_id: str, as_of: Optional[datetime] = None) -> ClosingView:
        """按今天掌握的情况重看同一账。"""
        return self._closing_view(self._closing(closing_id), self._as_of(as_of))

    def adjustments(self, closing_id: str, as_of: Optional[datetime] = None) -> list[Adjustment]:
        """列出与原账有对应关系的差额：指数补正、跨期追加实绩、保底冲回。"""
        closing = self._closing(closing_id)
        moment = self._as_of(as_of)
        sealed_at = closing.signed_at
        rows: list[Adjustment] = []

        # 1. 已封账实绩因指数补正产生的差额。
        for work_id in closing.work:
            sealed_line = self.price_work(work_id, sealed_at)
            current_line = self.price_work(work_id, moment)
            if sealed_line.total_amount is None and current_line.total_amount is None:
                continue
            if sealed_line.total_amount is None or current_line.total_amount is None:
                rows.append(
                    Adjustment(
                        closing_id=closing.id,
                        kind="index_revision",
                        reference=work_id,
                        month=closing.month,
                        amount=None,
                        kg=self.work[work_id].kg,
                        determined=False,
                        reason="原账或现值为待定金额，差额尚不能确定",
                        details={
                            "sealed_amount": _str(money(sealed_line.total_amount)),
                            "current_amount": _str(money(current_line.total_amount)),
                        },
                    )
                )
                continue
            delta = current_line.total_amount - sealed_line.total_amount
            if delta == 0:
                continue
            kind = (
                "index_revision"
                if sealed_line.basis_record != current_line.basis_record
                else "price_authority"
            )
            rows.append(
                Adjustment(
                    closing_id=closing.id,
                    kind=kind,
                    reference=work_id,
                    month=closing.month,
                    amount=delta,
                    kg=self.work[work_id].kg,
                    determined=True,
                    reason=(
                        f"指数由 {sealed_line.basis_record or '待定'} 变为 "
                        f"{current_line.basis_record or '待定'}"
                    ),
                    details={
                        "sealed_amount": _str(money(sealed_line.total_amount)),
                        "current_amount": _str(money(current_line.total_amount)),
                    },
                )
            )

        # 2. 封账之后才送达、但加工日期属于本账期的实绩：形成新欠量。
        for record in sorted(self.work.values(), key=lambda r: (r.worked_at, r.sent_at, r.id)):
            if record.month != closing.month or record.id in closing.work:
                continue
            if record.sent_at <= sealed_at or record.sent_at > moment:
                continue
            line = self.price_work(record.id, moment)
            rows.append(
                Adjustment(
                    closing_id=closing.id,
                    kind="late_work",
                    reference=record.id,
                    month=closing.month,
                    amount=line.total_amount,
                    kg=record.kg,
                    determined=line.total_amount is not None,
                    reason=(
                        f"{record.sent_at.isoformat()} 才送达，加工日期属于 {closing.month}"
                        if line.total_amount is not None
                        else line.reason
                    ),
                    details={
                        "site": record.site,
                        "worked_at": record.worked_at.isoformat(),
                        "sent_at": record.sent_at.isoformat(),
                        "index_status": line.basis_status,
                    },
                )
            )

        # 3. 保底：只把原账已签的缺量按新实绩冲回，不再新增占用。
        if closing.booked_floor_shortage_kg:
            current_shortage = self._floor(moment, closing.month).shortage_kg
            reduced = max(0, closing.booked_floor_shortage_kg - current_shortage)
            if reduced:
                rows.append(
                    Adjustment(
                        closing_id=closing.id,
                        kind="floor_recompute",
                        reference=closing.id,
                        month=closing.month,
                        amount=-reduced * self.contract.floor_charge_per_kg,
                        kg=reduced,
                        determined=True,
                        reason=(
                            f"新实绩使保底缺量由 {closing.booked_floor_shortage_kg} 千克降至 "
                            f"{current_shortage} 千克，按原账冲回"
                        ),
                        details={
                            "booked_shortage_kg": closing.booked_floor_shortage_kg,
                            "current_shortage_kg": current_shortage,
                        },
                    )
                )
        return rows

    def variance(self, closing_id: str, as_of: Optional[datetime] = None) -> dict[str, Any]:
        """财务查询：按已封账那一版与今天掌握的情况，差额由什么变化引起。"""
        closing = self._closing(closing_id)
        moment = self._as_of(as_of)
        sealed = self.sealed_view(closing_id)
        current = self.current_view(closing_id, moment)
        adjustments = self.adjustments(closing_id, moment)
        by_kind: dict[str, Decimal] = {}
        undetermined: list[str] = []
        late_work_total = ZERO
        for adjustment in adjustments:
            if adjustment.kind == "late_work":
                if adjustment.amount is not None:
                    late_work_total += adjustment.amount
                continue
            if adjustment.amount is None:
                undetermined.append(adjustment.reference)
                continue
            by_kind[adjustment.kind] = by_kind.get(adjustment.kind, ZERO) + adjustment.amount
        if sealed.total_amount is None or current.total_amount is None:
            net = None
            with_late = None
            unattributed = None
        else:
            net = current.total_amount - sealed.total_amount
            with_late = net + late_work_total
            # 分项之和应与净差额一致；不一致说明原账快照与重算口径有出入。
            unattributed = net - sum(by_kind.values(), ZERO)
        return {
            "closing": closing.id,
            "month": closing.month,
            "sealed_at": closing.signed_at.isoformat(),
            "as_of": moment.isoformat(),
            "sealed_total": _str(money(sealed.total_amount)),
            "current_total": _str(money(current.total_amount)),
            "net_difference": _str(money(net)),
            "late_work_total": _str(money(late_work_total)),
            "net_with_late_work": _str(money(with_late)),
            "unattributed": _str(money(unattributed)),
            "by_kind": {kind: _str(money(amount)) for kind, amount in sorted(by_kind.items())},
            "undetermined": undetermined,
            "adjustments": [adjustment.to_dict() for adjustment in adjustments],
        }

    # ------------------------------------------------------------------ 待办

    def pending(self, as_of: Optional[datetime] = None) -> dict[str, Any]:
        """哪些记录还在等其他凭据，以及在哪个结算期可以往下办。"""
        moment = self._as_of(as_of)
        rows: list[dict[str, Any]] = []
        awaiting: list[dict[str, Any]] = []
        for record_id in sorted(self.work):
            line = self.price_work(record_id, moment)
            if line.status == "pending":
                rows.append(
                    {
                        "record": record_id,
                        "site": self.work[record_id].site,
                        "month": line.month,
                        "settlement_period": line.month,
                        "waiting_for": ["/".join(key) for key in line.waiting_for],
                        "reason": line.reason,
                        "determined_base_amount": _str(money(line.base_amount)),
                    }
                )
            elif line.waiting_for:
                awaiting.append(
                    {
                        "record": record_id,
                        "month": line.month,
                        "settlement_period": line.month,
                        "waiting_for": ["/".join(key) for key in line.waiting_for],
                        "provisional_amount": _str(money(line.total_amount)),
                        "index_record": line.basis_record,
                        "reason": line.reason,
                    }
                )
        return {
            "as_of": moment.isoformat(),
            "pending": rows,
            "count": len(rows),
            "awaiting_final": awaiting,
        }

    def settlement_summary(self, month: str, as_of: Optional[datetime] = None) -> dict[str, Any]:
        """某账期当前可确定的价款、待定金额和保底情况。"""
        moment = self._as_of(as_of)
        lines = [
            self.price_work(record.id, moment)
            for record in sorted(self.work.values(), key=lambda r: (r.worked_at, r.sent_at, r.id))
            if record.month == month
        ]
        determined = sum((line.total_amount or ZERO) for line in lines)
        pending = [line.record_id for line in lines if line.total_amount is None]
        base_only = sum((line.base_amount or ZERO) for line in lines if line.total_amount is None)
        floor = self._floor(moment, month)
        return {
            "month": month,
            "as_of": moment.isoformat(),
            "work": [line.to_dict() for line in lines],
            "determined_work_amount": _str(money(determined)),
            "pending_work": pending,
            "floor_shortage_kg": floor.shortage_kg,
            "floor_amount": _str(money(floor.amount)),
            "total_determined": _str(money(determined + floor.amount)) if not pending else None,
            "total_with_pending_base": _str(money(determined + floor.amount + base_only)),
        }
