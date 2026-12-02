"""
Skill registry - manages skill registration and dispatch.
"""

from core.config import config
from core.diagnostics import get_logger, timing_event
from skills.base import BaseSkill


logger = get_logger("skills")


def builtin_skills() -> tuple[type[BaseSkill], ...]:
    from skills.web_search import WebSearchSkill
    from skills.knowledge_skill import KnowledgeSkill
    from skills.datetime_skill import DateTimeSkill
    from skills.weather_skill import WeatherSkill
    from skills.divination_skill import DivinationSkill
    from skills.tarot_career_skill import TarotCareerSkill
    from skills.lucky_today_skill import LuckyTodaySkill
    from skills.almanac_skill import AlmanacSkill
    from skills.document_skill import DocumentSkill
    from skills.wecom_notify_skill import WeComNotifySkill
    from skills.git_summary_skill import GitSummarySkill
    from skills.news_workflow_skill import NewsWorkflowSkill
    return (WebSearchSkill, KnowledgeSkill, DateTimeSkill, WeatherSkill, DivinationSkill,
            TarotCareerSkill, LuckyTodaySkill, AlmanacSkill, DocumentSkill,
            WeComNotifySkill, GitSummarySkill, NewsWorkflowSkill)


class SkillRegistry:
    """Central registry for all agent skills."""

    def __init__(self):
        self._skills: dict[str, BaseSkill] = {}

    def register(self, skill: BaseSkill):
        """Register a skill instance."""
        if not skill.name:
            raise ValueError(f"Skill {type(skill).__name__} must have a name")
        self._skills[skill.name] = skill

    def unregister(self, name: str):
        """Remove a skill by name."""
        self._skills.pop(name, None)

    def get(self, name: str) -> BaseSkill | None:
        """Get a skill by name."""
        return self._skills.get(name)

    def execute(self, name: str, kwargs: dict) -> str:
        """Execute a skill by name with arguments."""
        skill = self._skills.get(name)
        if not skill:
            return f"Error: Unknown skill '{name}'"
        try:
            with timing_event(logger, "skill.execute", skill=name, arguments=len(kwargs)):
                return skill.execute(**kwargs)
        except Exception as e:
            return f"Error executing {name}: {str(e)}"

    def get_openai_tools(self) -> list[dict]:
        """Get all skills as OpenAI tool definitions."""
        tools = [skill.get_tool_definition() for skill in self._skills.values()]
        if config.get("rsi.enabled", False) is True:
            from core.prompt_loader import active_language
            from core.rsi import active_descriptions, with_descriptions, database_path
            tools = with_descriptions(tools, active_descriptions(database_path(), active_language()))
        return tools

    def list_skills(self) -> list[str]:
        """List all registered skill names."""
        return list(self._skills.keys())
