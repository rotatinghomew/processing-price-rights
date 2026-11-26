"""指数取值：暂值、跨月/跨地区更正、指定指数缺失与替代地区。

取数只使用在业务时点上已经发布的版本，不拿后来的更正回头改写已经封账的账。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from .errors import InputError
from .model import Contract, IndexRecord

FOREVER = datetime.max.replace(tzinfo=timezone.utc)

# 状态含义：
#   final                  原地区原月份的正式值
#   provisional            原地区暂值，按合同暂计，仍等正式值
#   substitute             采用合同指定的替代地区，替代值视为最终依据
#   substitute_provisional 采用替代地区暂计，仍等原地区原指数
#   pending                缺少可用依据，金额待定
FINAL = "final"
PROVISIONAL = "provisional"
SUBSTITUTE = "substitute"
SUBSTITUTE_PROVISIONAL = "substitute_provisional"
PENDING = "pending"


@dataclass(frozen=True)
class IndexBasis:
    status: str
    value: Optional[Decimal]
    region_used: Optional[str]
    record_id: Optional[str]
    waiting_for: tuple[tuple[str, str, str], ...] = ()
    reason: str = ""
    final: bool = False

    @property
    def determined(self) -> bool:
        return self.value is not None

    @property
    def provisional(self) -> bool:
        return self.status in {PROVISIONAL, SUBSTITUTE_PROVISIONAL}

    @property
    def substituted(self) -> bool:
        return self.status in {SUBSTITUTE, SUBSTITUTE_PROVISIONAL}


class IndexBook:
    def __init__(self, records: list[IndexRecord]):
        self.records = list(records)
        self.by_id = {record.id: record for record in records}
        # 每个指数组按发布时间排列，便于按业务时点回放。
        self.by_key: dict[tuple[str, str, str], list[IndexRecord]] = {}
        for record in records:
            self.by_key.setdefault(record.key, []).append(record)
        for group in self.by_key.values():
            group.sort(key=lambda r: (r.release, r.version))

    def records_for(self, key: tuple[str, str, str]) -> list[IndexRecord]:
        return list(self.by_key.get(key, ()))

    def latest(self, key: tuple[str, str, str]) -> Optional[IndexRecord]:
        """该组当前仍有效的版本（不看业务时点）。"""
        for record in reversed(self.by_key.get(key, ())):
            if record.superseded_by is None:
                return record
        return None

    def value_at(self, key: tuple[str, str, str], as_of: datetime) -> Optional[IndexRecord]:
        """返回 as_of 时点可用的最新版本。

        更正只在发布之后才生效：更正的发布时间晚于 as_of 时，原值仍然有效。
        这样封账时使用的暂值不会因为之后才发布的正式值被追溯替换。
        """
        usable: list[IndexRecord] = []
        for record in self.by_key.get(key, ()):
            if record.release > as_of:
                continue
            if record.value is None:
                continue
            if record.withdrawn_at is not None and record.withdrawn_at <= as_of:
                continue
            if record.superseded_by is not None:
                successor = self.by_id.get(record.superseded_by)
                if successor is not None and successor.release <= as_of:
                    continue
            usable.append(record)
        if not usable:
            return None
        return max(usable, key=lambda r: (r.release, r.version))

    def resolve(
        self,
        region: str,
        month: str,
        component: str,
        as_of: datetime,
        contract: Contract,
    ) -> IndexBasis:
        key = (region, month, component)
        original = self.value_at(key, as_of)
        if original is not None:
            if original.final:
                return IndexBasis(
                    status=FINAL,
                    value=original.value,
                    region_used=region,
                    record_id=original.id,
                    reason="",
                    final=True,
                )
            if contract.allow_provisional:
                return IndexBasis(
                    status=PROVISIONAL,
                    value=original.value,
                    region_used=region,
                    record_id=original.id,
                    waiting_for=(key,),
                    reason="原指数为暂值，按合同暂计",
                )
            return IndexBasis(
                status=PENDING,
                value=None,
                region_used=region,
                record_id=original.id,
                waiting_for=(key,),
                reason="原指数只有暂值，合同不允许暂计",
            )

        # 原指数在 as_of 时尚未发布或不适用，看合同是否指定替代地区。
        fallback = contract.fallbacks.get(region)
        if fallback is None or fallback.region is None:
            return IndexBasis(
                status=PENDING,
                value=None,
                region_used=None,
                record_id=None,
                waiting_for=(key,),
                reason="指定指数缺失且合同未约定替代地区" if fallback is not None else "指定指数缺失且无替代约定",
            )

        alt_key = (fallback.region, month, component)
        alt = self.value_at(alt_key, as_of)
        if alt is None:
            return IndexBasis(
                status=PENDING,
                value=None,
                region_used=None,
                record_id=None,
                waiting_for=(key, alt_key),
                reason=f"指定指数缺失，替代地区 {fallback.region} 亦无可用值",
            )

        wait = (key,)
        if alt.final and not fallback.provisional:
            return IndexBasis(
                status=SUBSTITUTE,
                value=alt.value,
                region_used=fallback.region,
                record_id=alt.id,
                waiting_for=(),
                reason="指定指数缺失，采用合同替代地区并作为最终依据",
                final=True,
            )
        if alt.final and fallback.provisional:
            return IndexBasis(
                status=SUBSTITUTE_PROVISIONAL,
                value=alt.value,
                region_used=fallback.region,
                record_id=alt.id,
                waiting_for=wait,
                reason="指定指数缺失，替代地区仅暂计，仍等原指数",
            )
        # 替代地区自身也还是暂值。
        if contract.allow_provisional or fallback.provisional:
            return IndexBasis(
                status=SUBSTITUTE_PROVISIONAL,
                value=alt.value,
                region_used=fallback.region,
                record_id=alt.id,
                waiting_for=(key, alt_key),
                reason="指定指数缺失，替代地区也只有暂值，按合同暂计",
            )
        return IndexBasis(
            status=PENDING,
            value=None,
            region_used=None,
            record_id=alt.id,
            waiting_for=(key, alt_key),
            reason="指定指数缺失，替代地区只有暂值且合同不允许暂计",
        )

    def revision_of(self, index_id: str) -> list[IndexRecord]:
        """沿 replaces 链列出该编号的全部后续更正（按发布时间）。"""
        if index_id not in self.by_id:
            raise InputError(f"未知指数 {index_id}")
        chain: list[IndexRecord] = []
        current = self.by_id[index_id]
        seen = {current.id}
        while current.superseded_by is not None:
            nxt = self.by_id.get(current.superseded_by)
            if nxt is None or nxt.id in seen:
                break
            chain.append(nxt)
            seen.add(nxt.id)
            current = nxt
        return chain
