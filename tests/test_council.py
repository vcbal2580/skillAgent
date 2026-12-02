import copy
import json
import threading
import unittest
from unittest.mock import MagicMock, patch

from core.config import config
from core.council import CouncilOrchestrator, CouncilResponse, Evidence, _writer_followup
from main import run_council_dialog


class TestCouncil(unittest.TestCase):
    def setUp(self):
        self.original = copy.deepcopy(config.data)
        config._data = {
            "llm": {
                "api_key": "test",
                "base_url": "",
                "model": "test-model",
                "temperature": 0.2,
                "max_tokens": 1024,
            },
            "council": {
                "enabled": True,
                "mode": "three_model",
                "timeout_seconds": 2,
                "max_rounds": 2,
                "require_citations": True,
                "seats": [
                    {"id": "seat_a", "name": "证据", "model": "model-a", "role": "evidence"},
                    {"id": "seat_b", "name": "反方", "model": "model-b", "role": "contrarian"},
                    {"id": "seat_c", "name": "执行", "model": "model-c", "role": "practical"},
                ],
                "reviewer_roles": ["accuracy", "missing_evidence", "counterexample"],
                "writer": {
                    "id": "writer",
                    "name": "综合",
                    "model": "writer-model",
                    "base_url": "",
                    "api_key": "test",
                },
            },
        }

    def tearDown(self):
        config._data = self.original

    def test_first_round_isolated_and_blind_review_is_anonymous(self):
        calls = []
        lock = threading.Lock()

        def runner(seat, messages, timeout):
            with lock:
                calls.append(copy.deepcopy(messages))
            text = json.dumps(messages, ensure_ascii=False)
            if "匿名盲评席位" in text:
                return json.dumps({
                    "accuracy_issues": [],
                    "evidence_gaps": [],
                    "counterexamples": [],
                    "unsupported_claims": [],
                    "confidence": "high",
                    "require_revision": False,
                })
            if "evidence_used" in text:
                return json.dumps({
                    "answer": "采用候选结论。",
                    "confidence": "medium",
                    "disagreements": [],
                    "evidence_used": ["E-001"],
                })
            return json.dumps({
                "answer": "由独立席位得出的结论",
                "claims": [
                    {"claim": "A可验证", "evidence_ids": ["E-001"], "confidence": 0.9},
                    {"claim": "无来源主张", "evidence_ids": ["E-999"], "confidence": 0.1},
                ],
                "assumptions": [],
                "counterpoints": [],
                "unknowns": [],
                "risk_level": "medium",
                "failure_flags": [],
            })

        evidence = Evidence(
            evidence_id="E-001",
            source="test://source",
            retrieved_at="2026-11-30T00:00:00+00:00",
            excerpt="直接证据",
        )
        result = CouncilOrchestrator(runner).deliberate(
            "这个方案是否可行？",
            evidence=[evidence],
        )

        first_round = calls[:3]
        self.assertEqual(len(first_round), 3)
        for index, messages in enumerate(first_round):
            combined = json.dumps(messages, ensure_ascii=False)
            self.assertNotIn("Candidate ", combined)
            for seat_id in ("seat_a", "seat_b", "seat_c"):
                if seat_id != ("seat_a", "seat_b", "seat_c")[index]:
                    self.assertNotIn(f"席位 {seat_id}", combined)

        review = calls[3:6]
        self.assertEqual(len(review), 3)
        for messages in review:
            combined = json.dumps(messages, ensure_ascii=False)
            self.assertIn("Candidate A", combined)
            self.assertIn("Candidate B", combined)
            self.assertIn("Candidate C", combined)
            self.assertNotIn("seat_a", combined)
            self.assertNotIn("seat_b", combined)
            self.assertNotIn("seat_c", combined)

        self.assertEqual(result.confidence, "medium")
        self.assertEqual(result.answer, "采用候选结论。")
        claims = result.audit["seat_outputs"][0]["claims"]
        self.assertEqual(claims[0]["evidence_ids"], ["E-001"])
        self.assertEqual(claims[1]["evidence_ids"], [])

    def test_same_model_mode_keeps_seat_context_independent(self):
        for seat in config.data["council"]["seats"]:
            seat["model"] = "same-model"
        calls = []

        def runner(seat, messages, timeout):
            calls.append(messages)
            if "匿名盲评席位" in json.dumps(messages):
                return '{"accuracy_issues":[],"evidence_gaps":[],"counterexamples":[],"unsupported_claims":[],"confidence":"low","require_revision":false}'
            if "独立最终综合 Writer" in json.dumps(messages):
                return '{"answer":"未知","confidence":"unknown","disagreements":[]}'
            return '{"answer":"结论","claims":[],"assumptions":[],"counterpoints":[],"unknowns":["证据不足"],"risk_level":"low","failure_flags":[]}'

        result = CouncilOrchestrator(runner).deliberate("只验证角色隔离", mode="same_model")

        self.assertEqual(result.mode, "same_model")
        self.assertEqual(len(calls), 7)
        first_round = calls[:3]
        self.assertNotIn("其他席位结论", json.dumps(first_round[0]))
        for messages in first_round:
            self.assertEqual(len(messages), 2)

    def test_partial_seat_failure_does_not_stop_successful_writer(self):
        def runner(seat, messages, timeout):
            text = json.dumps(messages)
            if seat["id"] == "seat_b" and "claims" in text:
                raise RuntimeError("provider unavailable")
            if "匿名盲评席位" in text:
                return '{"accuracy_issues":[],"evidence_gaps":[],"counterexamples":[],"unsupported_claims":[],"confidence":"medium","require_revision":false}'
            if "evidence_used" in text:
                return '{"answer":"部分席位成功","confidence":"low","disagreements":["一个席位失败"]}'
            return '{"answer":"可用结论","claims":[],"assumptions":[],"counterpoints":[],"unknowns":[],"risk_level":"medium","failure_flags":[]}'

        result = CouncilOrchestrator(runner).deliberate("测试部分失败")

        statuses = {item["seat_id"]: item["status"] for item in result.seat_status}
        self.assertEqual(statuses["seat_b"], "error")
        self.assertIn("seat_a", statuses)
        self.assertEqual(result.answer, "部分席位成功")

    def test_risk_and_unknown_labels_are_normalized_before_synthesis(self):
        def runner(seat, messages, timeout):
            text = json.dumps(messages, ensure_ascii=False)
            if "匿名盲评席位" in text:
                return json.dumps({
                    "accuracy_issues": [],
                    "evidence_gaps": [],
                    "counterexamples": [],
                    "unsupported_claims": [],
                    "confidence": "medium",
                    "require_revision": False,
                })
            if "独立最终综合 Writer" in text:
                return json.dumps({
                    "answer": "结论",
                    "confidence": "medium",
                    "disagreements": [],
                })

            return json.dumps({
                "answer": "结论",
                "claims": [],
                "assumptions": [],
                "counterpoints": [],
                "unknowns": ["cannot determine", "无法确定", "公开资料不足"],
                "risk_level": "critical" if seat["id"] == "seat_a" else "high",
                "risk_reason": "" if seat["id"] == "seat_a" else "需优先处置",
                "failure_flags": [],
            })

        result = CouncilOrchestrator(runner).deliberate("测试标签一致性")

        for output in result.audit["seat_outputs"]:
            self.assertEqual(output["unknowns"], ["unknown", "公开资料不足"])
        self.assertTrue(any("risk_level labels differ" in item for item in result.disagreements))
        self.assertTrue(any("lacks differentiated risk_reason" in item for item in result.disagreements))
        self.assertIn("risk_reason", json.dumps(result.audit["seat_outputs"]))

    def test_per_seat_lists_are_collapsed_to_scalar_fields(self):
        def runner(seat, messages, timeout):
            text = json.dumps(messages, ensure_ascii=False)
            if "匿名盲评席位" in text:
                return json.dumps({
                    "accuracy_issues": [],
                    "evidence_gaps": [],
                    "counterexamples": [],
                    "unsupported_claims": [],
                    "confidence": "low",
                    "require_revision": False,
                })
            if "独立最终综合 Writer" in text:
                return json.dumps({"answer": "unknown", "confidence": "unknown", "disagreements": []})
            return json.dumps({
                "answer": [
                    {"seat_id": "seat_a", "value": "unknown", "reason": "evidence_empty"},
                    {"seat_id": "seat_b", "value": "无法确定", "reason": "no evidence"},
                    {"seat_id": "seat_c", "value": "cannot determine", "reason": "insufficient facts"},
                ],
                "claims": [],
                "assumptions": [],
                "counterpoints": [],
                "unknowns": [],
                "risk_level": [
                    {"seat_id": "seat_a", "value": "unknown", "reason": "lack of evidence"},
                    {"seat_id": "seat_b", "value": "未知", "reason": "no empirical basis"},
                ],
                "failure_flags": [],
            })

        result = CouncilOrchestrator(runner).deliberate("测试结构归一")

        for output in result.audit["seat_outputs"]:
            self.assertEqual(output["answer"], "unknown")
            self.assertEqual(output["risk_level"], "unknown")
            self.assertIsInstance(output["answer"], str)
            self.assertIsInstance(output["risk_level"], str)
            self.assertTrue(output["answer_details"])
            self.assertTrue(output["risk_level_details"])
        self.assertEqual(result.answer, "unknown")


    def test_legacy_writer_unknowns_are_prompts_not_printed_dicts(self):
        issues, questions = _writer_followup({"disagreements": [
            "方案成本存在分歧", {"risk_level": ["unknown"] * 3,
                             "unknowns": [["所在城市；住房预算"], ["所在城市"]]},
        ]})
        self.assertEqual(issues, ["方案成本存在分歧"])
        self.assertEqual(questions, ["请补充：所在城市", "请补充：住房预算"])

    def test_cli_continues_until_convergence_or_a_round_is_skipped(self):
        for last_reply in ("深圳", ""):
            console = MagicMock()
            console.input.side_effect = ["每月三千", last_reply]
            with patch("core.council.CouncilOrchestrator") as factory:
                deliberate = factory.return_value.deliberate
                deliberate.side_effect = [
                    CouncilResponse("trace", "mixed", "unknown", "unknown", clarification_questions=qs)
                    for qs in (["预算是多少？"], ["所在城市？"], [])
                ]
                run_council_dialog(console, "如何选择？", "mixed")
                self.assertEqual(console.input.call_count, 2)
                self.assertEqual(deliberate.call_count, 3 if last_reply else 2)
                for args, kwargs in deliberate.call_args_list:
                    self.assertEqual((args, kwargs["mode"]), (("如何选择？",), "mixed"))
                rounds = [call.kwargs["evidence"] for call in deliberate.call_args_list]
                self.assertEqual(rounds[0], [])
                self.assertEqual([e.excerpt for e in rounds[1]], ["预算是多少？\n每月三千"])
                if last_reply:
                    self.assertEqual(rounds[2][0], rounds[1][0])
                    self.assertEqual(rounds[2][1].excerpt, "所在城市？\n深圳")
                    self.assertNotEqual(rounds[2][0].evidence_id, rounds[2][1].evidence_id)

    def test_plain_string_model_responses_are_reported_as_errors(self):
        def runner(seat, messages, timeout):
            text = json.dumps(messages, ensure_ascii=False)
            if "匿名盲评席位" in text:
                return "not a JSON object"
            if "独立最终综合 Writer" in text:
                return '"plain string writer result"'
            return "plain string seat result"

        result = CouncilOrchestrator(runner).deliberate("测试字符串响应")

        self.assertEqual(result.answer, "审议未产生可用结论：所有席位均失败或超时。")
        self.assertEqual(result.confidence, "unknown")
        self.assertTrue(all(item["status"] == "error" for item in result.seat_status))
        self.assertIn(
            "response did not contain a JSON object",
            ";".join(item.get("error", "") for item in result.seat_status),
        )

    def test_writer_json_string_is_not_treated_as_a_dict(self):
        def runner(seat, messages, timeout):
            text = json.dumps(messages, ensure_ascii=False)
            if "匿名盲评席位" in text:
                return '{"accuracy_issues":[],"evidence_gaps":[],"counterexamples":[],"unsupported_claims":[],"confidence":"high","require_revision":false}'
            if "独立最终综合 Writer" in text:
                return '"not an object"'
            return '{"answer":"结论","claims":[],"assumptions":[],"counterpoints":[],"unknowns":[],"risk_level":"medium","risk_reason":"","failure_flags":[]}'

        result = CouncilOrchestrator(runner).deliberate("测试 Writer 字符串")

        self.assertIn("writer_error", result.disagreements[0])
        self.assertIn("response did not contain a JSON object",
                      ";".join(result.disagreements))


if __name__ == "__main__":
    unittest.main()
