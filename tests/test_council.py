import copy
import json
import threading
import unittest

from core.config import config
from core.council import CouncilOrchestrator, Evidence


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


if __name__ == "__main__":
    unittest.main()
