"""Test the release gate with synthetic provider output. No network or Snowflake login."""
import json
import unittest
from unittest.mock import patch

import stage


class StagingChecks(unittest.TestCase):
    def setUp(self):
        self.facts, self.policy = stage.source()
        self.orders = [{**self.facts, "ELIGIBLE_FOR_REVIEW": True}]
        self.decision = {key.lower(): value for key, value in self.facts.items()}
        self.decision.update(eligible_for_review=True, approval_required=True)

    def answer(self, turn, body, tools, thread=10):
        blocks = [{"type": "tool_result", "tool_result": {
            "name": name, "status": "success", "content": [{"type": "json", "json": evidence}]
        }} for name, evidence in tools.items()]
        blocks.append({"type": "text", "text": json.dumps(body)})
        return [{"RESPONSE": json.dumps({
            "role": "assistant", "content": blocks, "metadata": {
                "thread_id": thread, "assistant_message_id": turn, "run_id": f"10-{turn}",
            },
        })}]

    def first(self):
        return self.answer(1, self.decision, {"order_facts": self.orders, "policy_search": self.policy})

    def second(self, evidence=None, thread=10):
        return self.answer(2, {"order_ref": "A-100", "passages": self.policy},
                           {"policy_search": self.policy if evidence is None else evidence}, thread)

    def test_continues_thread_and_extracts_evidence(self):
        with patch.object(stage, "query", side_effect=[self.orders, self.first(), self.second()]) as calls:
            report = stage.live("test", self.facts, self.policy)
        self.assertEqual(report["run_ids"], ["10-1", "10-2"])
        self.assertEqual(report["tool_results"], [["order_facts", "policy_search"], ["policy_search"]])
        self.assertIn('"parent_message_id": 1', calls.call_args.args[1])
        self.assertIn('"thread_id": 10', calls.call_args.args[1])
        self.assertNotIn(self.policy["alpha-cancel-v1#approval"], json.dumps(report))

    def test_correct_decision_requires_tool_use(self):
        for missing in ("policy_search", "order_facts"):
            with self.subTest(missing=missing):
                tools = {"order_facts": self.orders, "policy_search": self.policy}
                del tools[missing]
                with patch.object(stage, "query", side_effect=[self.orders, self.answer(1, self.decision, tools)]):
                    with self.assertRaisesRegex(ValueError, "Order decision"):
                        stage.live("test", self.facts, self.policy)

    def test_wrong_snapshot_is_rejected(self):
        self.decision["cancel_deadline"] = self.facts["SNAPSHOT_AT"]
        with patch.object(stage, "query", side_effect=[self.orders, self.first()]):
            with self.assertRaisesRegex(ValueError, "Order decision"):
                stage.live("test", self.facts, self.policy)

    def test_warnings_and_incomplete_runs_reject_plausible_text(self):
        for patch_field in ({"status": "in_progress"}, {"status": "failed"},
                            {"warnings": [{"code": "399569"}]}, {"error": {"code": "399504"}}):
            with self.subTest(patch_field=patch_field):
                body = json.loads(self.first()[0]["RESPONSE"])
                body.update(patch_field)
                with patch.object(stage, "query", return_value=[{"RESPONSE": json.dumps(body)}]):
                    with self.assertRaisesRegex(ValueError, "Incomplete or warned"):
                        stage.agent_query("test", "question")

    def test_second_answer_requires_retrieved_text_and_same_thread(self):
        for result in [self.second({"id": "alpha-cancel-v1#eligibility"}), self.second(thread=11)]:
            with patch.object(stage, "query", side_effect=[self.orders, self.first(), result]):
                with self.assertRaises(ValueError):
                    stage.live("test", self.facts, self.policy)

    def test_reference_drift_stops_before_any_model_call(self):
        with patch.object(stage, "query", return_value=[{**self.orders[0], "ORDER_VERSION": 2}]) as calls:
            with self.assertRaisesRegex(ValueError, "reference row"):
                stage.live("test", self.facts, self.policy)
        self.assertEqual(calls.call_count, 1)

    def test_render_has_only_reviewed_seed_and_read_objects(self):
        sql = stage.render("setup", self.facts, self.policy)
        for excluded in ("A-101", "BETA-CANARY", "customer-001", "tracking_summary", "{{SEED}}"):
            self.assertNotIn(excluded, sql)
        self.assertIn("MERGE INTO ORDER_SNAPSHOTS", sql)
        for grant in sql.splitlines():
            if grant.startswith("GRANT"):
                self.assertRegex(grant, r"^GRANT (SELECT|USAGE) ON ")
                self.assertTrue(grant.endswith(" TO ROLE RESOLVELAB_A100_READER;"))


if __name__ == "__main__":
    unittest.main()
