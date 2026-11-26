"""交易服务的业务规则测试：锁价余额、跨厂转让、保底、指数缺失与月结差额。"""
from __future__ import annotations

import copy
import json
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

from settlement import (
    BusinessError,
    Confirmation,
    InputError,
    ProcessingRecord,
    SettlementService,
    parse_contract,
    parse_indexes,
    parse_processing,
)


ROOT = Path(__file__).resolve().parents[1]


def at(value: str) -> datetime:
    return datetime.fromisoformat(value)


def load(name: str):
    return json.loads((ROOT / "inputs" / (name + ".json")).read_text(encoding="utf-8"))


def build(*, pricing=None, processing=None, indexes=None, accounts=None) -> SettlementService:
    return SettlementService(
        parse_contract(pricing if pricing is not None else load("pricing")),
        parse_processing(processing if processing is not None else load("processing")),
        parse_indexes(indexes if indexes is not None else load("indexes")),
        [] if accounts is None else accounts,
    )


def service_with_closings(**overrides) -> SettlementService:
    contract = parse_contract(load("pricing"))
    work = parse_processing(load("processing"))
    indexes = parse_indexes(load("indexes"))
    from settlement import parse_accounts

    closings = parse_accounts(load("accounts"))
    return SettlementService(contract, work, indexes, closings)


class SampleData(unittest.TestCase):
    """样例数据本身的行为。"""

    def setUp(self):
        self.svc = service_with_closings()

    def test_地区按实际厂点_月份按实际加工日期(self):
        line = self.svc.price_work("PB21")
        self.assertEqual(line.site, "X2")          # 加工在 N 区厂点
        self.assertEqual(line.region, "N")
        self.assertEqual(line.month, "2026-11")    # 不是报送时的 2026-12
        self.assertEqual(line.basis_record, "GI-3")

    def test_未另收费返工不重复计价也不耗用余额(self):
        line = self.svc.price_work("PB23")
        self.assertEqual(line.status, "excluded")
        self.assertEqual(line.total_amount, Decimal("0.00"))
        self.assertFalse(line.chargeable)
        # 不因此再占锁价余额：X1 的 L1 用量仍只是 PB20 + PB22。
        lockable = self.svc.lockable("X1", right_id="L1")
        self.assertEqual(lockable["rights"][0]["worked_kg"], 499)

    def test_封账版不随后来的指数更正改写(self):
        sealed = self.svc.sealed_view("A202611-X")
        current = self.svc.current_view("A202611-X")
        self.assertEqual(sealed.work[0].basis_record, "GI-1")  # 当时只有暂值
        self.assertEqual(current.work[0].basis_record, "GI-2")  # 今天已有正式值
        self.assertNotEqual(sealed.total_amount, current.total_amount)

    def test_差额按原账关系分项(self):
        variance = self.svc.variance("A202611-X")
        self.assertEqual(variance["by_kind"]["index_revision"], "-8.65")
        self.assertEqual(variance["by_kind"]["floor_recompute"], "-3.77")
        late = {row["reference"]: row["amount"] for row in variance["adjustments"] if row["kind"] == "late_work"}
        self.assertEqual(late, {"PB21": "165.62", "PB22": "25.38"})
        self.assertEqual(variance["net_with_late_work"], "178.58")


    def test_封账后工厂重报不改写原账(self):
        work = load("processing")
        for row in work:
            if row["id"] == "PB20":
                row["kg"] = 400
                row["sent_at"] = "2026-12-05T08:00:00+08:00"
        svc = build(processing=work, accounts=__import__("settlement").parse_accounts(load("accounts")))
        sealed = svc.sealed_view("A202611-X")
        self.assertEqual(sealed.work[0].kg, 470)
        self.assertEqual(sealed.total_amount, Decimal("423.89"))
        self.assertEqual(svc.current_view("A202611-X").work[0].kg, 400)

    def test_财务按封账版或今天分别对账(self):
        svc = service_with_closings()
        variance = svc.variance("A202611-X")
        self.assertEqual(variance["sealed_total"], "423.89")
        self.assertEqual(variance["current_total"], "411.47")
        self.assertEqual(variance["unattributed"], "0.00")

    def test_销售可查可锁与保底欠量(self):
        x1 = self.svc.lockable("X1")
        self.assertEqual(x1["lockable_kg"], 221)
        floor = self.svc.floor_outstanding("2026-11")
        self.assertEqual(floor["owner"], "site")
        self.assertEqual(floor["sites"]["X1"]["shortage_kg"], 1)
        self.assertEqual(floor["sites"]["X2"]["shortage_kg"], 0)


class Confirmations(unittest.TestCase):
    def setUp(self):
        self.svc = build()

    def test_两张确认同时申请同一余额_第二张超额被拒(self):
        self.svc.confirm("C1", "L1", "X1", "2026-11", 200, at("2026-11-19T08:00:00+08:00"))
        with self.assertRaises(BusinessError) as raised:
            self.svc.confirm("C2", "L1", "X1", "2026-11", 300, at("2026-11-19T08:30:00+08:00"))
        self.assertEqual(raised.exception.code, "over_balance")

    def test_已确认未报完的量持续保留(self):
        self.svc.confirm("C1", "L1", "X1", "2026-11", 200, at("2026-11-19T08:00:00+08:00"))
        row = self.svc.lockable("X1", right_id="L1", at=at("2026-11-19T08:30:00+08:00"))["rights"][0]
        self.assertEqual(row["held_kg"], 200)
        self.assertEqual(row["lockable_kg"], 50)  # 720 - 470 - 200

    def test_报价期限已过不能再锁(self):
        with self.assertRaises(BusinessError) as raised:
            self.svc.confirm("C1", "L1", "X1", "2026-11", 10, at("2026-11-20T08:00:00+08:00"))
        self.assertEqual(raised.exception.code, "quote_expired")

    def test_未受权厂点不能确认(self):
        with self.assertRaises(BusinessError) as raised:
            self.svc.confirm("C1", "L1", "X2", "2026-11", 10, at("2026-11-17T08:00:00+08:00"))
        self.assertEqual(raised.exception.code, "unauthorized_site")

    def test_确认量被实绩耗用后余额随之释放(self):
        self.svc.confirm("C1", "L1", "X1", "2026-11", 40, at("2026-11-19T08:00:00+08:00"))
        # PB22 加工于 11-30，落在确认之后，耗用 29 千克。
        reservation = {row.confirmation.id: row for row in self.svc.reservations()}["C1"]
        self.assertEqual(reservation.reported_kg, 29)
        self.assertEqual(reservation.held_kg, 11)


class Transfers(unittest.TestCase):
    def setUp(self):
        self.svc = build()

    def test_转让后在受让厂点可用(self):
        self.svc.transfer("T2", "L1", "X1", "X2", 100, at("2026-11-19T08:00:00+08:00"))
        row = self.svc.lockable("X2", right_id="L1", at=at("2026-11-19T09:00:00+08:00"))["rights"][0]
        self.assertEqual(row["capacity_kg"], 280)  # 180 + 100

    def test_不能转出已经用掉的量(self):
        with self.assertRaises(BusinessError) as raised:
            self.svc.transfer("T2", "L1", "X1", "X2", 300, at("2026-11-19T08:00:00+08:00"))
        self.assertEqual(raised.exception.code, "over_balance")

    def test_保底跟随厂点_转让不转移保底(self):
        self.svc.transfer("T2", "L1", "X1", "X2", 100, at("2026-11-19T08:00:00+08:00"))
        floor = self.svc.floor_outstanding("2026-11")
        self.assertEqual(floor["sites"]["X1"]["floor_kg"], 500)
        self.assertEqual(floor["sites"]["X2"]["floor_kg"], 0)

    def test_保底跟随法人_按合同整体计算(self):
        pricing = copy.deepcopy(load("pricing"))
        pricing["floor_owner"] = "legal"
        svc = build(pricing=pricing)
        floor = svc.floor_outstanding("2026-11")
        self.assertEqual(floor["owner"], "legal")
        self.assertEqual(floor["floor_kg"], 500)
        self.assertEqual(floor["worked_kg"], 674)
        self.assertEqual(floor["shortage_kg"], 0)

    def test_转让后受让厂点确认可用受让额(self):
        self.svc.transfer("T2", "L1", "X1", "X2", 100, at("2026-11-19T08:00:00+08:00"))
        self.svc.confirm("C9", "L1", "X2", "2026-11", 100, at("2026-11-19T08:30:00+08:00"))
        self.assertEqual(self.svc.lockable("X2", right_id="L1")["lockable_kg"], 105)


class Notices(unittest.TestCase):
    def setUp(self):
        self.svc = build()
        self.svc.confirm("C1", "L1", "X1", "2026-11", 100, at("2026-11-19T08:00:00+08:00"))

    def test_停机通知释放未加工量(self):
        self.svc.release("N1", "shutdown", "X1", "2026-11", 40, at("2026-11-20T08:00:00+08:00"))
        reservation = {row.confirmation.id: row for row in self.svc.reservations()}["C1"]
        self.assertEqual(reservation.released_kg, 40)
        # 释放时尚未加工的 PB22（11-30 加工）之后仍可耗用剩余保留量。
        self.assertEqual(reservation.held_kg, 31)

    def test_已经加工的部分不能被释放(self):
        # 确认 100 千克，PB22 已加工 29 千克，只剩 71 可释放。
        with self.assertRaises(BusinessError) as raised:
            self.svc.release("N1", "shutdown", "X1", "2026-11", 80, at("2026-12-01T08:00:00+08:00"))
        self.assertEqual(raised.exception.code, "over_release")
        self.assertEqual(raised.exception.details["available_kg"], 71)

    def test_退单释放后销售可重新锁定(self):
        before = self.svc.lockable("X1", right_id="L1", at=at("2026-11-19T09:00:00+08:00"))["lockable_kg"]
        self.svc.release("N1", "cancellation", "X1", "2026-11", 100, at("2026-11-19T09:30:00+08:00"))
        after = self.svc.lockable("X1", right_id="L1", at=at("2026-11-19T10:00:00+08:00"))["lockable_kg"]
        self.assertEqual(after - before, 100)


class RightCancellation(unittest.TestCase):
    def setUp(self):
        self.svc = build()

    def test_撤权不改变已经发生的实绩(self):
        before = self.svc.price_work("PB20")
        self.svc.cancel_right("L1", at("2026-12-01T00:00:00+08:00"))
        after = self.svc.price_work("PB20")
        self.assertEqual(after.right, "L1")
        self.assertEqual(before.total_amount, after.total_amount)
        self.assertEqual(before.basis_record, after.basis_record)

    def test_撤权后新报实绩不能再用该价格权(self):
        self.svc.cancel_right("L1", at("2026-11-29T00:00:00+08:00"))
        record = ProcessingRecord(
            id="PB99",
            site="X1",
            kg=10,
            right="L1",
            worked_at=at("2026-11-30T08:00:00+08:00"),
            sent_at=at("2026-12-01T08:00:00+08:00"),
        )
        with self.assertRaises(BusinessError) as raised:
            self.svc.report_work(record)
        self.assertEqual(raised.exception.code, "unauthorized_site")

    def test_撤权不能抹掉确认占用记录(self):
        self.svc.confirm("C1", "L1", "X1", "2026-11", 40, at("2026-11-19T08:00:00+08:00"))
        self.svc.cancel_right("L2", at("2026-11-19T08:30:00+08:00"))
        reservation = {row.confirmation.id: row for row in self.svc.reservations()}["C1"]
        self.assertEqual(reservation.confirmation.kg, 40)


class IndexResolution(unittest.TestCase):
    def setUp(self):
        self.svc = build()

    def test_暂值在发布前不可用(self):
        line = self.svc.price_work("PB20", as_of=at("2026-11-28T00:00:00+08:00"))
        self.assertEqual(line.status, "pending")
        self.assertIsNotNone(line.base_amount)  # 基础价仍可确定
        self.assertIn("E/2026-11/energy", ["/".join(key) for key in line.waiting_for])

    def test_暂值按合同暂计且仍等正式值(self):
        line = self.svc.price_work("PB20", as_of=at("2026-11-30T00:00:00+08:00"))
        self.assertEqual(line.status, "priced")
        self.assertEqual(line.basis_status, "provisional")
        self.assertTrue(line.waiting_for)
        pending = self.svc.pending(as_of=at("2026-11-30T00:00:00+08:00"))
        self.assertEqual(pending["awaiting_final"][0]["record"], "PB20")

    def test_正式值发布后采用正式值(self):
        line = self.svc.price_work("PB20", as_of=at("2026-12-03T16:00:00+08:00"))
        self.assertEqual(line.basis_record, "GI-2")
        self.assertEqual(line.basis_status, "final")
        self.assertEqual(line.waiting_for, ())

    def test_更正只覆盖部分月份地区和组成项(self):
        # GI-2 只更正 E/2026-11/energy，N 区与其它月份不受影响。
        e_nov = self.svc.book.value_at(("E", "2026-11", "energy"), at("2026-12-03T16:00:00+08:00"))
        n_nov = self.svc.book.value_at(("N", "2026-11", "energy"), at("2026-12-03T16:30:00+08:00"))
        self.assertEqual(e_nov.id, "GI-2")
        self.assertEqual(n_nov.id, "GI-3")
        self.assertIsNone(
            self.svc.book.value_at(("E", "2026-12", "energy"), at("2026-12-03T16:00:00+08:00"))
        )

    def test_指定指数缺失且无替代_保留待定金额但可查其它价款(self):
        indexes = [row for row in load("indexes") if row["region"] != "N"]
        pricing = copy.deepcopy(load("pricing"))
        pricing["fallback"] = {}
        svc = build(pricing=pricing, indexes=indexes)
        line = svc.price_work("PB21")
        self.assertEqual(line.status, "pending")
        self.assertEqual(line.total_amount, None)
        summary = svc.settlement_summary("2026-11")
        self.assertIn("PB21", summary["pending_work"])
        # 其它实绩与基础价仍可确定。
        self.assertIsNotNone(summary["determined_work_amount"])
        self.assertEqual(summary["total_determined"], None)
        self.assertIsNotNone(summary["total_with_pending_base"])

    def test_替代地区暂计后仍等原指数(self):
        indexes = [row for row in load("indexes") if row["region"] != "N"]
        svc = build(indexes=indexes)
        line = svc.price_work("PB21", as_of=at("2026-12-03T16:30:00+08:00"))
        # N 区缺指数，按合同用 E 区且仅暂计。
        self.assertEqual(line.basis_status, "substitute_provisional")
        self.assertEqual(line.basis_region, "E")
        self.assertIsNotNone(line.total_amount)
        self.assertTrue(line.waiting_for)

    def test_替代地区无暂计约定时仍按合同取值(self):
        pricing = copy.deepcopy(load("pricing"))
        pricing["fallback"]["N"]["provisional"] = False
        indexes = [row for row in load("indexes") if row["region"] != "N"]
        svc = build(pricing=pricing, indexes=indexes)
        line = svc.price_work("PB21", as_of=at("2026-12-03T16:30:00+08:00"))
        self.assertEqual(line.basis_status, "substitute")
        self.assertEqual(line.waiting_for, ())

    def test_不允许暂计的合同保留待定(self):
        pricing = copy.deepcopy(load("pricing"))
        pricing["allow_provisional"] = False
        svc = build(pricing=pricing)
        line = svc.price_work("PB20", as_of=at("2026-11-30T00:00:00+08:00"))
        self.assertEqual(line.status, "pending")
        self.assertIsNone(line.total_amount)


class WorkReport(unittest.TestCase):
    def setUp(self):
        self.svc = build()

    def test_重报同一记录不重复耗用(self):
        record = ProcessingRecord(
            id="PB20",
            site="X1",
            kg=470,
            right="L1",
            worked_at=at("2026-11-18T07:00:00+08:00"),
            sent_at=at("2026-11-18T09:00:00+08:00"),
            revision_no=1,
        )
        self.svc.report_work(record)
        row = self.svc.lockable("X1", right_id="L1")["rights"][0]
        self.assertEqual(row["worked_kg"], 499)  # PB20 470 + PB22 29，未翻倍

    def test_超出受权量的实绩被拒(self):
        record = ProcessingRecord(
            id="PB90",
            site="X2",
            kg=100,
            right="L1",
            worked_at=at("2026-11-28T08:00:00+08:00"),
            sent_at=at("2026-11-28T09:00:00+08:00"),
        )
        with self.assertRaises(BusinessError) as raised:
            self.svc.report_work(record)
        self.assertEqual(raised.exception.code, "over_authorized")
        self.assertNotIn("PB90", self.svc.work)

    def test_另收费返工按原单价计费但不耗余额(self):
        pricing = copy.deepcopy(load("pricing"))
        pricing["rework_chargeable"] = ["supplier_fault"]
        svc = build(pricing=pricing)
        line = svc.price_work("PB23")
        self.assertEqual(line.status, "priced")
        self.assertTrue(line.chargeable)
        self.assertGreater(line.total_amount, 0)
        self.assertEqual(line.counted_kg, 0)

    def test_月结只接受双方确认的区间(self):
        view = self.svc.close(
            "A202611-2",
            "2026-11",
            ["PB21"],
            at("2026-12-03T16:30:00+08:00"),
            confirmed_by=("factory_finance",),
        )
        self.assertFalse(view.closing.is_commitment)
        self.svc.confirm_closing("A202611-2", "customer_finance", at("2026-12-03T17:00:00+08:00"))
        self.assertTrue(self.svc.closings["A202611-2"].is_commitment)

    def test_不能对同一账期重复承诺(self):
        svc = service_with_closings()
        with self.assertRaises(BusinessError) as raised:
            svc.close(
                "A202612-X",
                "2026-11",
                ["PB22"],
                at("2026-12-03T16:30:00+08:00"),
                confirmed_by=("factory_finance", "customer_finance"),
            )
        self.assertEqual(raised.exception.code, "month_already_committed")

    def test_未送达的实绩不能封账(self):
        with self.assertRaises(BusinessError) as raised:
            self.svc.close(
                "A202611-9",
                "2026-11",
                ["PB21"],
                at("2026-12-03T08:00:00+08:00"),  # PB21 12-03 08:47 才送达
                confirmed_by=("factory_finance",),
            )
        self.assertEqual(raised.exception.code, "not_reported")


class Parsing(unittest.TestCase):
    def test_指数跨组更正被拒(self):
        rows = load("indexes")
        rows.append(
            {
                "id": "GI-9",
                "region": "N",
                "month": "2026-11",
                "component": "energy",
                "value": "1.00",
                "release": "2026-12-04T00:00:00+08:00",
                "replaces": "GI-1",
                "final": True,
            }
        )
        with self.assertRaises(InputError):
            parse_indexes(rows)

    def test_工厂重报以最后送达的一版为准(self):
        rows = load("processing")
        rows.append({**rows[0], "kg": 480, "sent_at": "2026-11-18T10:00:00+08:00"})
        records = {record.id: record for record in parse_processing(rows)}
        self.assertEqual(records["PB20"].kg, 480)

    def test_指数方重报相同记录不重复(self):
        rows = load("indexes")
        rows.append(dict(rows[2]))
        records = parse_indexes(rows)
        self.assertEqual(len(records), 3)

    def test_转让不能由非受权厂点发起(self):
        pricing = copy.deepcopy(load("pricing"))
        pricing["approved_transfer"]["from"] = "X2"
        with self.assertRaises(InputError):
            parse_contract(pricing)

    def test_未提供的时间字段不被推断(self):
        rows = [
            {
                "id": "PBX",
                "site": "X1",
                "kg": 1,
                "worked_at": "2026-11-18T07:00:00+08:00",
                "sent_at": "2026-11-18T07:00:00+08:00",
            }
        ]
        record = parse_processing(rows)[0]
        self.assertIsNone(record.right)
        self.assertIsNone(record.cause)


if __name__ == "__main__":
    unittest.main()
