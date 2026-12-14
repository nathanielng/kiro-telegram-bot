"""/model and /usage: catalogue lookups, switching, cost maths, usage counters. No AWS calls."""
import os
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT / "src")]
os.environ.update({"AWS_DEFAULT_REGION": "ap-southeast-1", "AWS_ACCESS_KEY_ID": "x", "AWS_SECRET_ACCESS_KEY": "x",
                   "SSM_PREFIX": "/test", "TABLE_NAME": "t", "TELEGRAM_CHAT_ID": "42"})

import lambda_function as lf  # noqa: E402
import models  # noqa: E402
import store  # noqa: E402

MINIMAX, KIMI = models.MODELS["minimax"]["id"], models.MODELS["kimi"]["id"]


class CatalogueTests(unittest.TestCase):
    def test_find_by_alias_or_id_case_insensitive(self):
        self.assertEqual(models.find("Kimi")[0], "kimi")
        self.assertEqual(models.find(KIMI.upper())[0], "kimi")
        self.assertEqual(models.find("gpt"), (None, None))

    def test_cost(self):
        self.assertAlmostEqual(models.cost(MINIMAX, 1_000_000, 1_000_000), 1.50)
        self.assertAlmostEqual(models.cost(MINIMAX, 500, 800), 0.00111)
        self.assertIsNone(models.cost("some.unknown-model", 10, 10))

    def test_every_entry_is_complete(self):
        for alias, m in models.MODELS.items():
            self.assertTrue({"id", "name", "in", "out", "source"} <= set(m), alias)
            self.assertGreater(m["out"], 0)


class ModelCommandTests(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(lf.store, "param", return_value=MINIMAX)
        self.param = p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(lf.store, "set_param")
        self.set_param = p.start()
        self.addCleanup(p.stop)

    def test_list_marks_the_current_model(self):
        text = lf.model_command("")
        self.assertIn(f"Current model: {MINIMAX}", text)
        self.assertIn("MiniMax M2.5 (current)", text)
        self.assertIn("kimi: Kimi K3,", text)
        self.set_param.assert_not_called()

    def test_switch_writes_ssm_and_reports_id_and_price(self):
        text = lf.model_command("kimi")
        self.set_param.assert_called_once_with("MODEL_ID", KIMI)
        self.assertIn(f"Model ID: {KIMI}", text)
        self.assertIn("$3.00 per 1M input tokens, $15.00 per 1M output tokens", text)
        self.assertIn("Price source:", text)  # not from the AWS Price List API, so it says where it came from

    def test_switch_to_a_price_list_model_has_no_source_note(self):
        self.param.return_value = KIMI
        self.assertNotIn("Price source", lf.model_command("minimax"))

    def test_anthropic_models_warn_about_marketplace_charges(self):
        for alias in ("sonnet", "haiku"):
            with self.subTest(alias):
                text = lf.model_command(alias)
                self.assertIn(f"Model ID: {models.MODELS[alias]['id']}", text)
                self.assertIn("Warning: Billed through AWS Marketplace", text)
        self.assertIn("[AWS Marketplace charges]", lf.model_command(""))
        self.assertNotIn("Warning", lf.model_command("glm"))

    def test_help_lists_every_model_and_the_marketplace_ones(self):
        self.assertIn("/model [kimi|glm|minimax|sonnet|haiku]", lf.HELP)
        self.assertIn("(sonnet and haiku: AWS Marketplace charges)", lf.HELP)

    def test_same_model_and_unknown_model_do_not_write(self):
        self.assertIn("Already using", lf.model_command("minimax"))
        self.assertIn("Unknown model", lf.model_command("gpt-9"))
        self.set_param.assert_not_called()

    def test_model_id_is_reread_after_60_seconds(self):
        lf.model_command("")
        self.assertEqual(self.param.call_args.kwargs.get("max_age"), 60)


class FakeTable:
    def __init__(self):
        self.updates, self.items = [], []

    def update_item(self, **kw):
        self.updates.append(kw)

    def query(self, **kw):
        return {"Items": self.items}


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.table = FakeTable()
        p = mock.patch.object(store, "_table", self.table)
        p.start()
        self.addCleanup(p.stop)

    def test_add_usage_is_one_atomic_add_per_month_and_model(self):
        with mock.patch.object(store.time, "gmtime", return_value=store.time.strptime("2026-12-14", "%Y-%m-%d")):
            store.add_usage("42", MINIMAX, tokens_in=500, tokens_out=800, usd=0.00111)
        u = self.table.updates[0]
        self.assertEqual(u["Key"], {"chat": "_usage#42", "id": f"2026-12#{MINIMAX}"})
        self.assertTrue(u["UpdateExpression"].startswith("ADD "))
        self.assertEqual(u["ExpressionAttributeValues"],
                         {":calls": 1, ":inputTokens": 500, ":outputTokens": 800, ":usd": Decimal("0.00111")})

    def test_unknown_price_and_zero_counts_are_left_out(self):
        store.add_usage("42", "kiro-cli", seconds=61.6)
        self.assertEqual(self.table.updates[0]["ExpressionAttributeValues"], {":calls": 1, ":seconds": 62})

    def test_chat_reply_records_tokens_and_cost(self):
        r = {"output": {"message": {"content": [{"text": "hi"}]}}, "stopReason": "end_turn",
             "usage": {"inputTokens": 500, "outputTokens": 800}}
        with mock.patch.object(lf.store, "param", return_value=MINIMAX), \
                mock.patch.object(lf.bedrock, "converse", return_value=r), \
                mock.patch.object(lf.store, "add_usage") as add:
            lf.chat_reply("42", "hello")
        add.assert_called_once()
        kw = add.call_args.kwargs
        self.assertEqual((kw["tokens_in"], kw["tokens_out"]), (500, 800))
        self.assertAlmostEqual(kw["usd"], 0.00111)

    def test_a_metering_failure_does_not_stop_the_reply(self):
        r = {"output": {"message": {"content": [{"text": "still here"}]}}, "usage": {"inputTokens": 1}}
        with mock.patch.object(lf.store, "param", return_value=MINIMAX), \
                mock.patch.object(lf.bedrock, "converse", return_value=r), \
                mock.patch.object(lf.store, "add_usage", side_effect=RuntimeError("ddb down")):
            self.assertEqual(lf.chat_reply("42", "hello"), "still here")

    def test_usage_report(self):
        rows = {"2026-12": {MINIMAX: {"calls": Decimal(3), "inputTokens": Decimal(1500), "outputTokens": Decimal(2400),
                                      "usd": Decimal("0.00333")},
                            "kiro-cli": {"calls": Decimal(2), "seconds": Decimal(130)}},
                "2026-11": {}}
        with mock.patch.object(lf, "month_offset", side_effect=["2026-12", "2026-11"]), \
                mock.patch.object(lf.store, "usage", side_effect=lambda chat, m: rows[m]):
            text = lf.usage_command("42")
        self.assertIn("This month (2026-12):", text)
        self.assertIn("MiniMax M2.5: 3 replies, 1,500 in / 2,400 out tokens, $0.0033", text)
        self.assertIn("/code (Kiro): 2 jobs, 2 min", text)
        self.assertIn("Chat total: $0.0033", text)
        self.assertIn("Last month (2026-11):\n  nothing yet", text)

    def test_month_offset_wraps_the_year(self):
        with mock.patch.object(lf.time, "gmtime", return_value=lf.time.strptime("2027-01-05", "%Y-%m-%d")):
            self.assertEqual((lf.month_offset(0), lf.month_offset(1)), ("2027-01", "2026-12"))


class ParamCacheTests(unittest.TestCase):
    def test_max_age_rereads_and_set_param_updates_the_cache(self):
        ssm = mock.Mock()
        ssm.get_parameter.side_effect = [{"Parameter": {"Value": "a"}}, {"Parameter": {"Value": "b"}}]
        with mock.patch.object(store, "_ssm", ssm), mock.patch.dict(store._cache, clear=True), \
                mock.patch.object(store.time, "time", side_effect=[0, 10, 100, 100]):
            self.assertEqual(store.param("X", max_age=60), "a")   # read at t=0
            self.assertEqual(store.param("X", max_age=60), "a")   # t=10: cached
            self.assertEqual(store.param("X", max_age=60), "b")   # t=100: re-read
        ssm2 = mock.Mock()
        with mock.patch.object(store, "_ssm", ssm2), mock.patch.dict(store._cache, clear=True):
            store.set_param("MODEL_ID", "new")
            self.assertEqual(store.param("MODEL_ID"), "new")
            ssm2.get_parameter.assert_not_called()


if __name__ == "__main__":
    unittest.main()
