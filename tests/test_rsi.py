import io
import json
import tempfile
import threading
import unittest
from contextlib import closing, redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

import yaml
from openai import OpenAI

from core import prompt_loader, rsi, rsi_cli
from core.config import config
from skills.registry import SkillRegistry
from skills.weather_skill import WeatherSkill


class TestPromptReleases(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.path = root / "rsi.db"
        self.config_path = root / "config.yaml"
        self.suite = root / "cases.json"
        self.suite.write_text(json.dumps([
            {"prompt": "rain?", "expected": "get_weather"},
            {"prompt": "hi", "expected": None},
        ]), encoding="utf-8")
        self.config_path.write_text(yaml.safe_dump({
            "language": "zh", "rsi": {"enabled": True, "db_path": str(self.path)},
            "knowledge": {"persist_directory": str(root)}, "storage": {"db_path": str(root / "chat.db")},
            "llm": {"model": "fixture", "api_key": "test"},
        }), encoding="utf-8")
        self.addCleanup(setattr, config, "_data", config.data)
        self.addCleanup(prompt_loader.setup, prompt_loader.active_language())
        self.cli("init")
        self.registry = SkillRegistry()
        self.registry.register(WeatherSkill())
        self.original = self.registry.get_openai_tools()[0]["function"]

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actual = rsi_cli.main(["--config", str(self.config_path), *map(str, args)])
        self.assertEqual(actual, code, err.getvalue())
        return json.loads(out.getvalue()) if actual != 1 else err.getvalue()

    def draft(self, text):
        return self.cli("propose", "get_weather", "--description", text)["id"]

    def evaluate(self, cid, *, fail=False, code=0):
        # Exercise the real SDK against a loopback-only model fixture.
        def responder(body):
            self.assertEqual(len(body["messages"]), 2)
            self.assertGreater(len(body["tools"]), 1)
            weather = next(t["function"] for t in body["tools"] if t["function"]["name"] == "get_weather")
            hit = body["messages"][-1]["content"] == "rain?" and weather["description"] == "candidate"
            msg = {"role": "assistant", "content": "hello"}
            if hit and not fail:
                msg["tool_calls"] = [{"id": "test", "type": "function",
                                      "function": {"name": "get_weather", "arguments": "{}"}}]
            return {"id": "1", "model": "fixture", "created": 0,
                "object": "chat.completion", "choices": [{"index": 0, "message": msg,
                "finish_reason": "tool_calls" if "tool_calls" in msg else "stop"}]}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                reply = responder(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(reply).encode())

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(server.shutdown)
        client = OpenAI(api_key="test", base_url=f"http://127.0.0.1:{server.server_port}/v1", max_retries=0)
        with patch.object(rsi_cli, "model_client", return_value=client), \
             patch.object(WeatherSkill, "execute", side_effect=AssertionError("real tool called")):
            return self.cli("evaluate", cid, self.suite, code=code)

    def test_operator_lifecycle_and_language_isolation(self):
        cid = self.draft("candidate")
        self.cli("approve", cid, code=1)
        report = self.evaluate(cid)
        self.assertEqual((report["baseline_correct"], report["candidate_correct"], report["total"]), (1, 2, 2))
        self.cli("activate", cid, code=1)
        self.cli("approve", cid)
        self.assertEqual(self.registry.get_openai_tools()[0]["function"], self.original)
        self.cli("activate", cid)
        self.assertEqual(self.registry.get_openai_tools()[0]["function"], {**self.original, "description": "candidate"})
        prompt_loader.setup("en")
        self.assertNotEqual(self.registry.get_openai_tools()[0]["function"]["description"], "candidate")
        self.cli("rollback", cid)
        self.assertEqual(self.registry.get_openai_tools()[0]["function"], self.original)
        self.assertEqual([e["action"] for e in self.cli("show", cid)["events"]],
                         ["proposed", "evaluated", "approved", "activated", "rolled_back"])

    def test_failed_or_interrupted_evaluation_cannot_approve(self):
        cid = self.draft("candidate")
        with patch.object(rsi_cli, "route_with", side_effect=ValueError("incomplete response")):
            self.cli("evaluate", cid, self.suite, code=1)
        self.assertEqual(self.cli("show", cid)["state"], "draft")
        self.assertFalse(self.evaluate(cid, fail=True, code=2)["passed"])
        self.cli("approve", cid, code=1)

    def test_stale_sibling_and_previous_release_restoration(self):
        first = self.draft("candidate")
        sibling = self.draft("candidate")
        for cid in (first, sibling):
            self.evaluate(cid)
            self.cli("approve", cid)
        self.cli("activate", first)
        self.cli("activate", sibling, code=1)
        second = self.draft("improved again")
        with patch.object(rsi_cli, "route_with", side_effect=[[], ["get_weather"], [], []]):
            self.cli("evaluate", second, self.suite)
        self.cli("approve", second)
        self.cli("activate", second)
        self.cli("rollback", first, code=1)
        self.cli("rollback", second)
        self.assertEqual(self.cli("show", first)["state"], "active")
        self.assertEqual(self.registry.get_openai_tools()[0]["function"]["description"], "candidate")

    def test_suite_and_regression_gates(self):
        cid = self.draft("candidate")
        with closing(rsi.connect(self.path)) as db:
            tools = self.registry.get_openai_tools()
            case = {"prompt": "p", "expected": "get_weather"}
            route = Mock()
            for cases in ([case, case], [case, {**case, "prompt": "q"}],
                          [case, {"prompt": "q", "expected": "nonexistent"}]):
                with self.assertRaises(ValueError):
                    rsi.evaluate(db, cid, "zh", tools, {"model": "m"}, cases, route)
            route.assert_not_called()
            cases = [case, {**case, "prompt": "q"}, {"prompt": "hi", "expected": None}]
            route.side_effect = [[], ["get_weather"], [], ["get_weather"], [], ["get_weather"]]
            report = rsi.evaluate(db, cid, "zh", tools, {"model": "m"}, cases, route)
            self.assertGreater(report["candidate_correct"], report["baseline_correct"])
            self.assertFalse(report["passed"])

    def test_disabled_runtime_does_not_need_database(self):
        config.data["rsi"]["enabled"] = False
        self.path.unlink()
        self.assertEqual(self.registry.get_openai_tools()[0]["function"], self.original)
        self.assertFalse(self.path.exists())

    def test_profile_drift_blocks_activation(self):
        cid = self.draft("candidate")
        self.evaluate(cid)
        self.cli("approve", cid)
        changed = {**rsi_cli.profile(), "model": "another-model"}
        with patch.object(rsi_cli, "profile", return_value=changed):
            self.assertIn("snapshot changed", self.cli("activate", cid, code=1))
        self.assertEqual(self.registry.get_openai_tools()[0]["function"], self.original)

    def test_incomplete_response_is_not_scored_as_no_tool(self):
        client = Mock()
        create = client.chat.completions.create
        create.return_value.choices = [Mock(finish_reason="length")]
        with self.assertRaisesRegex(ValueError, "Incomplete"):
            rsi_cli.route_with(client, rsi_cli.profile(), "hello", [])
