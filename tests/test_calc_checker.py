import asyncio
import unittest
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import calc_checker
from calc_checker import find_calculation_errors as find


class FindCalculationErrorsTests(unittest.TestCase):
    def assertClean(self, text):
        self.assertEqual(find(text), [], text)

    def assertFlags(self, text, computed):
        errs = find(text)
        self.assertEqual(len(errs), 1, text)
        self.assertEqual(errs[0]["computed"], computed)

    def test_correct_steps_pass(self):
        for text in [
            "LRV = AH × (SR − AR) = 4,800 hrs × (₹60 − ₹65) = 4,800 × (−₹5) = ₹24,000 (Adverse)",
            "Presumptive income = ₹1,20,00,000 × 6% = ₹7,20,000",
            "Gross profit ratio = 3,00,000 / 12,00,000 × 100 = 25%",
            "GP ratio = 3,00,000 ÷ 12,00,000 = 25%",
            "Depreciation = 10% of ₹5,00,000 = ₹50,000",
            "Tax = 12 lakh × 10% = 1.2 lakh",
            "| Interest | 50,000 × 12% = 6,000 | ok |",
            "Ratio = 1.33 × 4,500 = 6,000",
            "WN 1: 4,800 × 60 = 2,88,000",
            "Cost = 1,200 x 15 = 18,000",
            "Discount factor = 1 / 1.1 = 0.909",
            "Interest = 1,23,457 × 7% = 8,642",
            "**Total** = **2,000 + 3,000** = **₹5,000**",
        ]:
            self.assertClean(text)

    def test_unparseable_text_is_skipped(self):
        for text in [
            "For AY 2026-27 = the relevant year",
            "Section 80C = deduction of ₹1,50,000",
            "EOQ = √(2 × 12,000 × 500 ÷ 30) = 632 units",
            "Current ratio = 2 : 1",
            "Contribution = Sales − Variable cost",
            "Approx. value ≈ 3 × 7 = 22",
        ]:
            self.assertClean(text)

    def test_wrong_steps_are_flagged(self):
        self.assertFlags("= 4,800 hrs × (₹60 - ₹65) = ₹25,000 (A)", "24,000")
        self.assertFlags("Presumptive income = ₹1,20,00,000 × 6% = ₹7,02,000", "7,20,000")
        self.assertFlags("| Interest | 50,000 × 12% = 7,000 | ok |", "6,000")
        self.assertFlags("Total = 2,000 + 3,000 = 6,000", "5,000")
        self.assertFlags("Net profit ratio = 60,000 / 4,00,000 × 100 = 12%", "15%")


class StructuredWorkingTests(unittest.TestCase):
    def test_variances_combine_with_signs(self):
        errs = find("Check: LRV + LEV = ₹24,000 (A) + ₹12,000 (F) = ₹36,000 (Adverse)")
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0]["computed"], "12,000 (A)")
        self.assertEqual(find("= ₹24,000 (A) + ₹12,000 (F) = ₹12,000 (Adverse)"), [])

    def test_multiline_chain_and_square_root(self):
        ok = ("**Computation:**\n= Square Root of [(2 × 12,000 units × ₹500) ÷ ₹30]\n"
              "= Square Root of [1,20,00,000 ÷ 30]\n= Square Root of 4,00,000\n= **632.46 units (approx.) or 633 units**")
        self.assertEqual(find(ok), [])
        self.assertEqual(len(find("= Square Root of 4,00,000\n= 650 units")), 1)
        self.assertEqual(len(find("1. Rate:\n    = ₹ 6,00,000 ÷ 20,000 hours\n    = **₹ 35 per hour**")), 1)

    def test_table_rows(self):
        self.assertEqual(find("| ₹ 4,00,001 to ₹ 8,00,000 @ 5% | 20,000 | |"), [])
        self.assertEqual(find("| ₹ 4,00,001 to ₹ 8,00,000 @ 5% | 25,000 | |")[0]["computed"], "20,000")
        self.assertEqual(find("| ₹ 12,00,001 to ₹ 14,00,000 @ 15% (₹ 2,00,000 × 15%) | 30,000 | |"), [])
        self.assertEqual(find("| Overheads Absorbed (Actual Hours 22,000 × ₹ 30) | 6,06,000 |")[0]["computed"], "6,60,000")
        self.assertEqual(find("| **After-tax cost** | **₹10 × (1 - 0.30)** | **₹7.00** |"), [])
        self.assertEqual(len(find("| **After-tax cost** | **₹10 × (1 - 0.30)** | **₹7.50** |")), 1)

    def test_ambiguous_table_rows_are_skipped(self):
        self.assertEqual(find("| Interest on ₹5,00,000 @ 10% for 6 months | 25,000 |"), [])
        self.assertEqual(find("| Up to ₹ 4,00,000 | Nil | |"), [])
        self.assertEqual(find("| Particulars | Amount (₹) |\n| :--- | ---: |"), [])


class VerifyAndCorrectTests(unittest.TestCase):
    WRONG = "Working:\nPresumptive income = ₹1,20,00,000 × 6% = ₹7,02,000\nHence income is ₹7,02,000."
    RIGHT = "Working:\nPresumptive income = ₹1,20,00,000 × 6% = ₹7,20,000\nHence income is ₹7,20,000."

    def run_async(self, coro):
        return asyncio.run(coro)

    def test_correct_answer_skips_model_call(self):
        fix = AsyncMock()
        res = self.run_async(calc_checker.verify_and_correct(self.RIGHT, fix))
        fix.assert_not_called()
        self.assertEqual(res["reply"], self.RIGHT)

    def test_wrong_answer_is_repaired(self):
        fix = AsyncMock(return_value=self.RIGHT)
        res = self.run_async(calc_checker.verify_and_correct(self.WRONG, fix))
        self.assertTrue(res["corrected"])
        self.assertEqual(res["reply"], self.RIGHT)
        self.assertIn("7,02,000", fix.call_args.args[1])

    def test_failed_repair_is_flagged(self):
        fix = AsyncMock(side_effect=RuntimeError("model down"))
        res = self.run_async(calc_checker.verify_and_correct(self.WRONG, fix))
        self.assertFalse(res["corrected"])
        self.assertIn("Calculation check", res["reply"])
        self.assertIn("7,20,000", res["reply"])

    def test_repair_that_is_no_better_is_rejected(self):
        fix = AsyncMock(return_value=self.WRONG)
        res = self.run_async(calc_checker.verify_and_correct(self.WRONG, fix))
        self.assertFalse(res["corrected"])
        self.assertTrue(res["reply"].startswith(self.WRONG))

    def test_disabled_by_env(self):
        fix = AsyncMock()
        with patch.dict("os.environ", {"CALC_CHECK_ENABLED": "false"}):
            res = self.run_async(calc_checker.verify_and_correct(self.WRONG, fix))
        fix.assert_not_called()
        self.assertEqual(res["reply"], self.WRONG)


class ChatEndpointCalcCheckTests(unittest.TestCase):
    def test_non_streaming_answer_is_corrected(self):
        import app as app_module

        client = TestClient(app_module.app)
        with patch.object(app_module.ai, "get_response", new_callable=AsyncMock,
                          return_value={"reply": VerifyAndCorrectTests.WRONG, "source": "material",
                                        "top_score": 0.9, "model_used": "m"}), \
             patch.object(app_module.ai, "_call_llm", new_callable=AsyncMock,
                          return_value=VerifyAndCorrectTests.RIGHT) as fix_call, \
             patch("app.db.log_chat_interaction"):
            res = client.post("/api/chat", data={
                "message": "Compute presumptive income under section 44AD for turnover of 1.2 crore",
                "course": "CA", "level": "Inter", "stream": "false",
            })
        self.assertEqual(res.status_code, 200)
        reply = res.json()["reply"]
        fix_call.assert_awaited_once()
        self.assertIn("7,20,000", reply)
        self.assertNotIn("7,02,000", reply)


if __name__ == "__main__":
    unittest.main()
