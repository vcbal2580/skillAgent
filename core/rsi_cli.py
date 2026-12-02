"""Local operator CLI: python -m core.rsi_cli --help."""

import argparse
import json
import os
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

from openai import OpenAI, OpenAIError

from core import prompt_loader, rsi
from core.config import config
from skills.base import tool_definition
from skills.registry import builtin_skills


ROUTING_PROMPT = "Select the appropriate tool for this request, or answer without tools."


def profile():
    return {
        "model": config.get("llm.model", "gpt-4o-mini"),
        "endpoint": config.get("llm.base_url") or os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1",
        "temperature": 0, "max_tokens": 256, "instruction": ROUTING_PROMPT,
    }


def model_client(settings):
    return OpenAI(api_key=config.get("llm.api_key") or os.getenv("OPENAI_API_KEY"),
                  base_url=settings["endpoint"], max_retries=0, timeout=30)


def route_with(client, settings, prompt, tools):
    response = client.chat.completions.create(
        model=settings["model"], temperature=settings["temperature"], max_tokens=settings["max_tokens"],
        tools=tools, tool_choice="auto", messages=[
            {"role": "system", "content": settings["instruction"]},
            {"role": "user", "content": prompt},
        ])
    if not response.choices or response.choices[0].finish_reason not in ("stop", "tool_calls"):
        raise ValueError("Incomplete model response; evaluation not recorded")
    choice = response.choices[0]
    if getattr(choice.message, "refusal", None):
        raise ValueError("Model refused a routing case; evaluation not recorded")
    if not choice.message.tool_calls and (choice.finish_reason == "tool_calls" or not choice.message.content):
        raise ValueError("Empty model response; evaluation not recorded")
    return [call.function.name for call in (choice.message.tool_calls or [])]


def run(args):
    config.load(args.config)
    if config.get("rsi.enabled", False) is not True:
        raise ValueError("Set rsi.enabled: true in your local config first")
    lang = config.get("language", "en")
    prompt_loader.setup(lang)
    path = rsi.database_path()
    if args.command == "init":
        rsi.initialize(path)
        return {"database": str(path)}

    with closing(rsi.connect(path)) as db:
        if args.command == "list":
            return [dict(row) for row in db.execute(
                "SELECT id, language, skill, state FROM candidates ORDER BY rowid DESC")]
        if args.command == "show":
            row = dict(rsi.candidate(db, args.id))
            if row["report"]:
                row["report"] = json.loads(row["report"])
            row["events"] = [dict(e) for e in db.execute(
                "SELECT action, at FROM events WHERE candidate=? ORDER BY seq", (args.id,))]
            return row
        if args.command == "approve":
            rsi.approve(db, args.id)
            return {"id": args.id, "state": "approved"}
        if args.command == "rollback":
            rsi.rollback(db, args.id)
            return {"id": args.id, "state": "rolled_back"}

        # Build the same localized definitions as the runtime without constructing
        # an Agent, skill instance, conversation, or knowledge store.
        tools = [tool_definition(s.name, s.description, s.parameters) for s in builtin_skills()]
        settings = profile()
        if args.command == "propose":
            description = args.description
            if args.goal is not None:
                if not 1 <= len(args.goal.strip()) <= 2000:
                    raise ValueError("Goal must contain 1..2000 characters")
                target = next((t for t in tools if t["function"]["name"] == args.skill), None)
                if target is None:
                    raise ValueError("Unknown skill")
                current = rsi.active_descriptions(path, lang).get(args.skill, target["function"]["description"])
                with model_client(settings) as client:
                    reply = client.chat.completions.create(
                        model=settings["model"], temperature=0, max_tokens=512, messages=[
                            {"role": "system", "content": "Rewrite only this skill description in the specified "
                             "language. Output plain description text, preserving the skill's capabilities."},
                            {"role": "user", "content": json.dumps({"language": lang, "skill": args.skill,
                             "current": current, "goal": args.goal}, ensure_ascii=False)},
                        ])
                if (not reply.choices or reply.choices[0].finish_reason != "stop"
                        or getattr(reply.choices[0].message, "refusal", None)):
                    raise ValueError("Incomplete proposal")
                description = reply.choices[0].message.content or ""
            cid = rsi.propose(db, lang, args.skill, description, tools)
            return {"id": cid, "state": "draft", "description": description}
        if args.command == "evaluate":
            cases = json.loads(args.suite.read_text(encoding="utf-8-sig"))
            with model_client(settings) as client:
                return rsi.evaluate(db, args.id, lang, tools, settings, cases,
                                    lambda prompt, definitions: route_with(client, settings, prompt, definitions))
        rsi.activate(db, args.id, lang, tools, settings)
        return {"id": args.id, "state": "active"}


def main(argv=None):
    parser = argparse.ArgumentParser(description="Review and release local skill descriptions")
    parser.add_argument("--config", help="Path to SkillAgent YAML config")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("init")
    sub.add_parser("list")
    p = sub.add_parser("propose")
    p.add_argument("skill")
    source = p.add_mutually_exclusive_group(required=True)
    source.add_argument("--description", help="Exact replacement description")
    source.add_argument("--goal", help="Ask the configured model for a draft from a synthetic improvement goal")
    for action in ("show", "evaluate", "approve", "activate", "rollback"):
        p = sub.add_parser(action)
        p.add_argument("id", help="Exact candidate ID")
        if action == "evaluate":
            p.add_argument("suite", type=Path, help="Local JSON file of synthetic routing cases")
    args = parser.parse_args(argv)
    try:
        result = run(args)
    except (ValueError, sqlite3.Error, OSError, OpenAIError) as exc:
        print(f"RSI {args.command} failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return 2 if args.command == "evaluate" and not result["passed"] else 0


if __name__ == "__main__":
    sys.exit(main())
