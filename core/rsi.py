"""Local, versioned releases of skill descriptions. No skill is executed here."""

import hashlib
import json
import sqlite3
import uuid
from contextlib import closing
from pathlib import Path

from core.config import config


def database_path() -> Path:
    return Path(config.get("rsi.db_path", "./data/rsi.db")).resolve()


def digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


def initialize(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            BEGIN IMMEDIATE;
            CREATE TABLE IF NOT EXISTS candidates (
                id TEXT PRIMARY KEY, language TEXT NOT NULL, skill TEXT NOT NULL,
                description TEXT NOT NULL, baseline TEXT NOT NULL, parent TEXT,
                state TEXT NOT NULL DEFAULT 'draft', snapshot TEXT, report TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS one_active ON candidates(language, skill)
                WHERE state='active';
            CREATE TABLE IF NOT EXISTS events (
                seq INTEGER PRIMARY KEY, candidate TEXT NOT NULL, action TEXT NOT NULL,
                at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            COMMIT;
        """)


def connect(path: Path, mode: str = "rw") -> sqlite3.Connection:
    db = sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode, uri=True)
    db.row_factory = sqlite3.Row
    return db


def _active(db, language):
    return db.execute("SELECT id, skill, description FROM candidates "
                      "WHERE language=? AND state='active'", (language,)).fetchall()


def active_descriptions(path: Path, language: str) -> dict[str, str]:
    with closing(connect(path, "ro")) as db:
        return {r["skill"]: r["description"] for r in _active(db, language)}


def with_descriptions(tools: list[dict], descriptions: dict[str, str]) -> list[dict]:
    result = []
    for tool in tools:
        func = tool["function"]
        if func["name"] in descriptions:
            tool = {**tool, "function": {**func, "description": descriptions[func["name"]]}}
        result.append(tool)
    return result


def event(db, cid, action):
    db.execute("INSERT INTO events(candidate, action) VALUES (?, ?)", (cid, action))


def candidate(db, cid, state=None):
    row = db.execute("SELECT * FROM candidates WHERE id=?", (cid,)).fetchone()
    if row is None:
        raise ValueError(f"Unknown candidate: {cid}")
    if state and row["state"] != state:
        raise ValueError(f"Expected {state}, found {row['state']}")
    return row


def _current(db, language, skill, tools):
    rows = _active(db, language)
    effective = with_descriptions(tools, {r["skill"]: r["description"] for r in rows})
    for tool in effective:
        if tool["function"]["name"] == skill:
            parent = next((r["id"] for r in rows if r["skill"] == skill), None)
            return effective, parent, tool["function"]["description"]
    raise ValueError(f"Not a registered built-in skill: {skill}")


def propose(db, language, skill, description, tools):
    description = description.strip()
    if not 1 <= len(description) <= 2000:
        raise ValueError("Description must contain 1..2000 characters")
    cid = uuid.uuid4().hex
    with db:
        db.execute("BEGIN IMMEDIATE")
        _, parent, baseline = _current(db, language, skill, tools)
        if description == baseline:
            raise ValueError("Candidate is identical to baseline")
        db.execute("INSERT INTO candidates(id,language,skill,description,baseline,parent) "
                   "VALUES (?,?,?,?,?,?)", (cid, language, skill, description, baseline, parent))
        event(db, cid, "proposed")
    return cid


def baseline_tools(db, row, tools, language):
    if row["language"] != language:
        raise ValueError("Use the configuration for the candidate language")
    effective, parent, baseline = _current(db, language, row["skill"], tools)
    if (parent, baseline) != (row["parent"], row["baseline"]):
        raise ValueError("Baseline changed; propose a new candidate")
    return effective


def validate_cases(cases, names, skill):
    if not isinstance(cases, list) or not 2 <= len(cases) <= 32:
        raise ValueError("Suite must contain 2..32 cases")
    seen = set()
    expected = []
    for case in cases:
        if not isinstance(case, dict) or set(case) != {"prompt", "expected"}:
            raise ValueError("Each case requires exactly prompt and expected")
        prompt, name = case["prompt"], case["expected"]
        if not isinstance(prompt, str) or not 1 <= len(prompt.strip()) <= 2000:
            raise ValueError("Invalid case prompt")
        if prompt.strip().casefold() in seen:
            raise ValueError("Duplicate case prompt")
        seen.add(prompt.strip().casefold())
        if name is not None and (not isinstance(name, str) or name not in names):
            raise ValueError("Expected must be a registered skill name or null")
        expected.append(name)
    if skill not in expected or all(n == skill for n in expected):
        raise ValueError("Include both target and non-target cases")


def evaluate(db, cid, language, tools, profile, cases, route):
    row = candidate(db, cid, "draft")
    base = baseline_tools(db, row, tools, language)
    variant = with_descriptions(base, {row["skill"]: row["description"]})
    validate_cases(cases, {t["function"]["name"] for t in base}, row["skill"])
    snapshot = digest([base, profile])
    results = []
    for case in cases:
        expected = [] if case["expected"] is None else [case["expected"]]
        before = route(case["prompt"], base)
        after = route(case["prompt"], variant)
        results.append({**case, "baseline_calls": before, "candidate_calls": after,
                        "before": before == expected, "after": after == expected})
    before = sum(r["before"] for r in results)
    after = sum(r["after"] for r in results)
    passed = after > before and not any(r["before"] and not r["after"] for r in results)
    report = {"suite_hash": digest(cases), "snapshot": snapshot, "model": profile["model"],
              "baseline_correct": before, "candidate_correct": after, "total": len(cases),
              "passed": passed, "cases": results}
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = candidate(db, cid, "draft")
        if digest([baseline_tools(db, row, tools, language), profile]) != snapshot:
            raise ValueError("Tool definitions changed during evaluation")
        state = "evaluated" if passed else "rejected"
        db.execute("UPDATE candidates SET state=?, report=?, snapshot=? WHERE id=?",
                   (state, json.dumps(report, ensure_ascii=False), snapshot, cid))
        event(db, cid, state)
    return report


def approve(db, cid):
    with db:
        db.execute("BEGIN IMMEDIATE")
        candidate(db, cid, "evaluated")
        db.execute("UPDATE candidates SET state='approved' WHERE id=?", (cid,))
        event(db, cid, "approved")


def activate(db, cid, language, tools, profile):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = candidate(db, cid, "approved")
        base = baseline_tools(db, row, tools, language)
        if digest([base, profile]) != row["snapshot"]:
            raise ValueError("Evaluation snapshot changed; propose a new candidate")
        if row["parent"]:
            db.execute("UPDATE candidates SET state='superseded' WHERE id=?", (row["parent"],))
            event(db, row["parent"], "superseded")
        db.execute("UPDATE candidates SET state='active' WHERE id=?", (cid,))
        event(db, cid, "activated")


def rollback(db, cid):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = candidate(db, cid, "active")
        db.execute("UPDATE candidates SET state='rolled_back' WHERE id=?", (cid,))
        event(db, cid, "rolled_back")
        if row["parent"]:
            candidate(db, row["parent"], "superseded")
            db.execute("UPDATE candidates SET state='active' WHERE id=?", (row["parent"],))
            event(db, row["parent"], "restored")
