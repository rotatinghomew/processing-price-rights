"""核对业务方交换材料的格式和来源引用。"""
from pathlib import Path
import json
import unittest


ROOT = Path(__file__).resolve().parents[1]


def source(name):
    return json.loads((ROOT / "inputs" / (name + ".json")).read_text(encoding="utf-8"))


class Exchanges(unittest.TestCase):
    def test_锁价实绩和曾经封账使用的指数组(self):
        pricing, work, index, account = (
            source("pricing"), source("processing"), source("indexes"), source("accounts")["closing"]
        )
        self.assertTrue(set(account["work"]) < {row["id"] for row in work})
        self.assertEqual(pricing["approved_transfer"]["right"], work[1]["right"])
        self.assertLess(work[1]["worked_at"], account["signed_at"])
        self.assertGreater(work[1]["sent_at"], account["signed_at"])
        self.assertEqual(index[1]["replaces"], account["used_indices"][0])
        self.assertEqual(index[0]["month"], index[2]["month"])
        self.assertNotEqual(index[0]["region"], index[2]["region"])
