"""命令行报表：只读地展示交换材料在当前截面下的定价、余额与差额。

    python3 -m settlement.cli inputs
    python3 -m settlement.cli inputs --as-of 2026-12-02T10:00:00+08:00 --closing A202611-X
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime

from .engine import SettlementService


def _print_section(title: str, payload) -> None:
    print(f"\n== {title} ==")
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="settlement", description=__doc__)
    parser.add_argument("directory", help="包含 pricing/processing/indexes/accounts 的目录")
    parser.add_argument("--as-of", help="业务时点（带偏移量的 ISO 8601）")
    parser.add_argument("--closing", help="查看某张签认记录的封账版与差额")
    parser.add_argument("--month", help="查看某账期的定价与待定金额")
    args = parser.parse_args(argv)

    as_of = datetime.fromisoformat(args.as_of) if args.as_of else None
    service = SettlementService.from_directory(args.directory)

    _print_section("待办与等待依据", service.pending(as_of))
    for month in {record.month for record in service.work.values()}:
        if args.month and month != args.month:
            continue
        _print_section(f"账期 {month}", service.settlement_summary(month, as_of))
    for site in service.contract.sites:
        _print_section(f"厂点 {site} 可锁余额", service.lockable(site, at=as_of))
    for closing_id in ([args.closing] if args.closing else service.closings):
        _print_section(f"封账版 {closing_id}", service.sealed_view(closing_id).to_dict())
        _print_section(f"差额 {closing_id}", service.variance(closing_id, as_of))
    return 0


if __name__ == "__main__":
    sys.exit(main())
