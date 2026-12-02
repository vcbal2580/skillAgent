import json
import re
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from core.agent import Agent
from skills.weather_skill import _get_json


class TestTimingDiagnostics(unittest.TestCase):
    def test_chat_logs_correlated_llm_and_skill_timings(self):
        agent = Agent()
        skill = Mock()
        skill.name = "get_weather"
        skill.get_tool_definition.return_value = {
            "type": "function",
            "function": {"name": "get_weather"},
        }
        skill.execute.return_value = "weather result"
        agent.registry.register(skill)

        tool_call = SimpleNamespace(
            id="call-1",
            function=SimpleNamespace(
                name="get_weather",
                arguments=json.dumps({"city": "Shenzhen"}),
            ),
        )
        agent.llm.chat = Mock(side_effect=[
            SimpleNamespace(content=None, tool_calls=[tool_call]),
            SimpleNamespace(content="final weather answer", tool_calls=None),
        ])

        with self.assertLogs("skillagent", level="INFO") as captured:
            result = agent.chat("今天天气怎么样")

        self.assertEqual(result, "final weather answer")
        output = "\n".join(captured.output)
        self.assertIn("event=chat.start", output)
        self.assertIn("event=agent.tool_call.complete", output)
        self.assertIn("event=skill.execute.complete", output)
        self.assertIn("event=chat.complete", output)
        traces = set(re.findall(r"trace=([a-z0-9]+)", output))
        self.assertEqual(len(traces), 1)
        self.assertNotIn("今天天气怎么样", output)

    def test_weather_http_log_omits_query_parameters(self):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.read.return_value = b'{"ok": true}'

        with (
            patch("skills.weather_skill.urllib.request.urlopen", return_value=response),
            self.assertLogs("skillagent", level="INFO") as captured,
        ):
            result = _get_json("https://api.example.test/forecast?latitude=22.5&city=secret")

        self.assertEqual(result, {"ok": True})
        output = "\n".join(captured.output)
        self.assertIn("endpoint=api.example.test/forecast", output)
        self.assertNotIn("latitude=22.5", output)
        self.assertNotIn("city=secret", output)


if __name__ == "__main__":
    unittest.main()
