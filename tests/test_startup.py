import subprocess
import sys
import unittest
from pathlib import Path
from textwrap import dedent


class TestStartup(unittest.TestCase):
    def test_registered_tools_are_available_without_loading_runtime_clients(self):
        # A fresh interpreter avoids imports cached by the Council and RSI tests.
        check = dedent("""
            import sys
            from unittest.mock import Mock, patch
            from core.agent import Agent
            agent = Agent()
            agent.register_default_skills()
            assert 'knowledge_manage' in [t['function']['name'] for t in agent.registry.get_openai_tools()]
            assert 'openai' not in sys.modules
            assert 'chromadb' not in sys.modules

            sdk, knowledge = Mock(), Mock()
            sdk.OpenAI.return_value.chat.completions.create.return_value.choices = [Mock()]
            knowledge.KnowledgeManager.return_value.list_all.return_value = []
            with patch.dict(sys.modules, {'openai': sdk, 'knowledge.knowledge_manager': knowledge}):
                for _ in range(2):
                    agent.llm.chat([])
                    agent.registry.execute('knowledge_manage', {'action': 'list'})
                sdk.OpenAI.assert_called_once()
                knowledge.KnowledgeManager.assert_called_once()
                assert knowledge.KnowledgeManager.return_value.list_all.call_count == 2
        """)
        subprocess.run([sys.executable, "-c", check], cwd=Path(__file__).resolve().parents[1],
                       check=True, timeout=20)
