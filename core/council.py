"""Independent multi-seat council deliberation."""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Callable, Iterable, Optional

from openai import OpenAI
from core.config import config


@dataclass(frozen=True)
class Evidence:
    evidence_id: str
    source: str
    retrieved_at: str
    excerpt: str
    relevance: str = "high"
    access: str = "public"

    def to_dict(self) -> dict:
        return {
            "evidence_id": self.evidence_id,
            "source": self.source,
            "retrieved_at": self.retrieved_at,
            "excerpt": self.excerpt,
            "relevance": self.relevance,
            "access": self.access,
        }


@dataclass
class CouncilResponse:
    trace_id: str
    mode: str
    answer: str
    confidence: str
    disagreements: list[str] = field(default_factory=list)
    evidence: list[dict] = field(default_factory=list)
    seat_status: list[dict] = field(default_factory=list)
    audit: dict = field(default_factory=dict)
    clarification_questions: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "trace_id": self.trace_id,
            "mode": self.mode,
            "answer": self.answer,
            "confidence": self.confidence,
            "disagreements": self.disagreements,
            "evidence": self.evidence,
            "seat_status": self.seat_status,
            "audit": self.audit,
            "clarification_questions": self.clarification_questions,
        }


class SeatRunner:
    """Creates one client per seat call, preventing shared context and identity."""

    def __call__(self, seat: dict, messages: list[dict], timeout: float) -> str:
        api_key = self._resolve_api_key(seat)
        client = OpenAI(
            api_key=api_key,
            base_url=seat.get("base_url") or config.get("llm.base_url", "") or None,
        )
        response = client.chat.completions.create(
            model=seat["model"],
            messages=messages,
            temperature=float(seat.get("temperature", config.get("llm.temperature", 0.2))),
            max_tokens=int(seat.get("max_tokens", config.get("llm.max_tokens", 2048))),
            timeout=timeout,
        )
        return response.choices[0].message.content or ""

    @staticmethod
    def _resolve_api_key(seat: dict) -> str:
        env_name = seat.get("api_key_env")
        if env_name:
            value = os.getenv(env_name)
            if value:
                return value
        return seat.get("api_key") or config.get("llm.api_key", "")


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _config_hash() -> str:
    payload = json.dumps(config.data.get("council", {}), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _extract_json(text: str) -> dict:
    if not isinstance(text, str):
        raise ValueError("response is not text")
    text = text.strip()
    candidates = []
    if text.startswith("{") and text.endswith("}"):
        candidates.append(text)
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if match:
        candidates.append(match.group(1))
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        candidates.append(text[start:end + 1])
    for candidate in dict.fromkeys(candidates):
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("response did not contain a JSON object")


_RISK_LEVELS = {"low", "medium", "high", "critical", "unknown"}
_UNKNOWN_TERMS = {
    "unknown",
    "cannot determine",
    "can't determine",
    "cannot be determined",
    "unable to determine",
    "indeterminate",
    "未知",
    "无法确定",
    "不能确定",
    "难以确定",
}


def _normalize_unknown(value) -> str:
    text = str(value).strip()
    return "unknown" if text.casefold().replace("。", "") in _UNKNOWN_TERMS else text


def _text_items(value):
    if isinstance(value, str) and value.strip():
        yield value.strip()
    elif isinstance(value, list):
        for item in value:
            yield from _text_items(item)


def _writer_followup(written: dict) -> tuple[list[str], list[str]]:
    if not isinstance(written, dict):
        raise ValueError("Writer response is not a JSON object")
    questions = list(_text_items(written.get("clarification_questions")))
    disagreements = []
    entries = written.get("disagreements", [])
    for entry in entries if isinstance(entries, list) else [entries]:
        if isinstance(entry, dict):
            # Older writers group missing facts by seat instead of asking questions.
            if not written.get("clarification_questions"):
                for text in _text_items(entry.get("unknowns")):
                    for fact in re.split("[；;]", text):
                        if fact.strip() and _normalize_unknown(fact) != "unknown":
                            questions.append("请补充：" + fact.strip())
            issues = list(_text_items(entry.get("disagreement")))
            if not issues and not entry.get("unknowns"):
                issues = ["席位报告了结构化分歧，详情见审计记录。"]
            disagreements.extend(issues)
        else:
            disagreements.extend(_text_items(entry))
    return list(dict.fromkeys(disagreements)), list(dict.fromkeys(questions))[:3]


def _field_values(value) -> tuple[list[str], list[dict]]:
    """Return canonical scalar candidates and original structured details."""
    entries = value if isinstance(value, list) else [value]
    values = []
    details = []
    for entry in entries:
        if isinstance(entry, dict):
            scalar = _normalize_unknown(entry.get("value", "unknown"))
            detail = dict(entry)
            detail["value"] = scalar
            details.append(detail)
        else:
            scalar = _normalize_unknown(entry)
        if scalar:
            values.append(scalar)
    return list(dict.fromkeys(values)), details


def _normalize_seat_output(output: dict) -> dict:
    if not isinstance(output, dict):
        raise ValueError("seat response is not a JSON object")
    normalized = dict(output)

    answer_values, answer_details = _field_values(normalized.get("answer", "unknown"))
    normalized["answer"] = answer_values[0] if len(answer_values) == 1 else "unknown"
    if answer_details or len(answer_values) > 1:
        normalized["answer_details"] = answer_details or [
            {"value": value, "reason": "multiple substantive values"} for value in answer_values
        ]

    risk_values, risk_details = _field_values(normalized.get("risk_level", "unknown"))
    canonical_risks = [
        value.casefold() for value in risk_values if value.casefold() in _RISK_LEVELS
    ]
    normalized["risk_level"] = canonical_risks[0] if len(canonical_risks) == 1 else "unknown"
    normalized["risk_reason"] = str(normalized.get("risk_reason", "")).strip()
    if risk_details:
        normalized["risk_level_details"] = risk_details
        if not normalized["risk_reason"]:
            reasons = [
                str(item.get("reason", "")).strip()
                for item in risk_details
                if str(item.get("reason", "")).strip()
            ]
            normalized["risk_reason"] = "; ".join(dict.fromkeys(reasons))
    elif len(canonical_risks) > 1:
        normalized["risk_level_details"] = [
            {"value": value, "reason": "conflicting values"} for value in canonical_risks
        ]
        normalized["risk_reason"] = "Risk labels conflict and cannot be merged safely."

    unknowns = normalized.get("unknowns", [])
    if not isinstance(unknowns, list):
        unknowns = [unknowns]
    deduplicated = []
    seen = set()
    for value in unknowns:
        item = _normalize_unknown(value)
        key = item.casefold()
        if item and key not in seen:
            seen.add(key)
            deduplicated.append(item)
    normalized["unknowns"] = deduplicated

    claims = normalized.get("claims", [])
    if not isinstance(claims, list):
        claims = [claims]
    normalized_claims = []
    for claim in claims:
        if isinstance(claim, dict):
            normalized_claims.append(claim)
        elif isinstance(claim, str) and claim.strip():
            normalized_claims.append({
                "claim": claim.strip(),
                "evidence_ids": [],
                "confidence": "unknown",
            })
    normalized["claims"] = normalized_claims
    return normalized


def _risk_inconsistencies(outputs: list[dict]) -> list[str]:
    risks = {
        output.get("risk_level")
        for output in outputs
        if output.get("risk_level") in {"low", "medium", "high", "critical"}
    }
    missing_reasons = [
        output.get("seat_id", "unknown seat")
        for output in outputs
        if output.get("risk_level") in {"high", "critical"} and not output.get("risk_reason")
    ]
    issues = []
    if len(risks) > 1:
        issues.append(
            "risk_level labels differ across seats: "
            + ", ".join(sorted(risks))
            + "; compare each risk_reason before treating them as disagreement"
        )
    if missing_reasons:
        issues.append(
            "high/critical risk_level lacks differentiated risk_reason: "
            + ", ".join(missing_reasons)
        )
    return issues


class CouncilOrchestrator:
    """Fan-out independent seats, blind-review candidates, and synthesize separately."""

    def __init__(self, runner: Callable[[dict, list[dict], float], str] = None):
        self.runner = runner or SeatRunner()

    def deliberate(
        self,
        question: str,
        evidence: Optional[Iterable[Evidence]] = None,
        mode: Optional[str] = None,
    ) -> CouncilResponse:
        council = config.get("council", {}) or {}
        if not council.get("enabled", False):
            raise RuntimeError("Council deliberation is disabled in configuration")

        trace_id = str(uuid.uuid4())
        mode = mode or council.get("mode", "three_model")
        evidence_items = [item.to_dict() for item in (evidence or [])]
        seats = list(council.get("seats", []))
        timeout = float(council.get("timeout_seconds", 60))
        max_rounds = int(council.get("max_rounds", 2))
        require_citations = bool(council.get("require_citations", True))

        if not seats:
            raise RuntimeError("Council has no configured seats")

        evidence_text = json.dumps(evidence_items, ensure_ascii=False)
        role_prompts = {
            "evidence": "你负责事实、证据质量、引用完整性和可验证性。",
            "contrarian": "你负责反方论证、反例、假设和最坏边界。",
            "practical": "你负责可执行性、成本、风险和落地约束。",
        }

        seat_status = []
        seat_outputs = []
        with ThreadPoolExecutor(max_workers=max(1, len(seats))) as executor:
            futures = {}
            for seat in seats:
                role = seat.get("role", "evidence")
                system = (
                    f"你是席位 {seat['id']}：{seat.get('name', role)}。\n"
                    f"{role_prompts.get(role, '你负责独立审查。')}\n"
                    "这是独立首轮审议，不得读取任何其他席位结论。\n"
                    "只使用证据包中的 evidence_id；不得编造来源；无法验证时写 unknowns。\n"
                    "risk_level 只能是 low、medium、high、critical、unknown；"
                    "high 表示高影响且需要优先处置，critical 仅表示不可逆、灾难性或立即阻断的影响，"
                    "并必须用 risk_reason 解释与 high 的区别。\n"
                    "所有‘无法确定/不能判断/cannot determine’统一写成 unknown，禁止作为同义重复项。\n"
                    "answer 必须是 JSON 字符串；risk_level 必须是单个 JSON 字符串；"
                    "禁止返回 seat_id/value/reason 列表。\n"
                    "严格只返回一个 JSON 对象，不要 Markdown，不要额外解释。"
                )
                prompt = {
                    "role": "user",
                    "content": (
                        f"原始问题：\n{question}\n\n"
                        f"证据包：\n{evidence_text}\n\n"
                        "输出字段：answer, claims[{claim,evidence_ids,confidence}], "
                        "assumptions, counterpoints, unknowns, risk_level, risk_reason, failure_flags。"
                    ),
                }
                messages = [
                    {"role": "system", "content": system},
                    prompt,
                ]
                futures[executor.submit(
                    self.runner,
                    seat,
                    messages,
                    timeout,
                )] = (seat, messages)

            for future, (seat, messages) in futures.items():
                try:
                    text = future.result(timeout=timeout)
                    parsed = _normalize_seat_output(_extract_json(text))
                    parsed["seat_id"] = seat["id"]
                    parsed["model"] = seat["model"]
                    parsed["role"] = seat["role"]
                    parsed["_prompt_hash"] = hashlib.sha256(
                        json.dumps(messages, ensure_ascii=False).encode("utf-8")
                    ).hexdigest()
                    seat_outputs.append(parsed)
                    seat_status.append({
                        "seat_id": seat["id"],
                        "status": "ok",
                        "model": seat["model"],
                        "role": seat["role"],
                    })
                except FuturesTimeoutError:
                    seat_status.append({
                        "seat_id": seat["id"],
                        "status": "timeout",
                        "model": seat["model"],
                        "role": seat["role"],
                    })
                except Exception as exc:
                    seat_status.append({
                        "seat_id": seat["id"],
                        "status": "error",
                        "model": seat["model"],
                        "role": seat["role"],
                        "error": str(exc),
                    })

        if not seat_outputs:
            return CouncilResponse(
                trace_id=trace_id,
                mode=mode,
                answer="审议未产生可用结论：所有席位均失败或超时。",
                confidence="unknown",
                disagreements=[],
                evidence=evidence_items,
                seat_status=seat_status,
                audit={
                    "created_at": _utc_now(),
                    "config_hash": _config_hash(),
                    "rounds": 0,
                    "status": "failed",
                },
            )

        anonymous = {}
        candidate_map = {}
        for index, output in enumerate(seat_outputs):
            label = f"Candidate {chr(ord('A') + index)}"
            anonymous[label] = {
                "answer": output.get("answer", ""),
                "claims": output.get("claims", []),
                "assumptions": output.get("assumptions", []),
                "counterpoints": output.get("counterpoints", []),
                "unknowns": output.get("unknowns", []),
                "risk_level": output.get("risk_level", "unknown"),
                "risk_reason": output.get("risk_reason", ""),
            }
            candidate_map[label] = output["seat_id"]

        review_roles = list(council.get("reviewer_roles", [
            "accuracy",
            "missing_evidence",
            "counterexample",
        ]))
        review_outputs = []
        with ThreadPoolExecutor(max_workers=max(1, len(seats))) as executor:
            future_reviews = {}
            for index, seat in enumerate(seats):
                role = review_roles[index % len(review_roles)] if review_roles else "accuracy"
                messages = [
                    {
                        "role": "system",
                        "content": (
                            f"你是匿名盲评席位，评价角色：{role}。\n"
                            "不得推断候选来自哪个模型，不得增加证据包之外的事实。\n"
                            "严格只返回一个 JSON 对象，不要 Markdown。"
                        ),
                    },
                    {
                        "role": "user",
                        "content": (
                            f"原始问题：\n{question}\n\n"
                            f"证据包：\n{evidence_text}\n\n"
                            f"匿名候选：\n{json.dumps(anonymous, ensure_ascii=False)}\n\n"
                            "输出 accuracy_issues, evidence_gaps, counterexamples, "
                            "unsupported_claims, confidence, require_revision。"
                        ),
                    },
                ]
                future_reviews[executor.submit(self.runner, seat, messages, timeout)] = (seat, role)

            for future, (seat, role) in future_reviews.items():
                try:
                    review_outputs.append({
                        "review_role": role,
                        "result": _extract_json(future.result(timeout=timeout)),
                    })
                    seat_status.append({
                        "seat_id": f"{seat['id']}:review",
                        "status": "ok",
                        "role": role,
                    })
                except Exception as exc:
                    seat_status.append({
                        "seat_id": f"{seat['id']}:review",
                        "status": "error",
                        "role": role,
                        "error": str(exc),
                    })

        revision_required = any(
            isinstance(review.get("result"), dict)
            and review["result"].get("require_revision") is True
            for review in review_outputs
        )
        revision_count = 0
        if revision_required and max_rounds > 1:
            revision_count = 1
            revision_summaries = json.dumps(review_outputs, ensure_ascii=False)
            with ThreadPoolExecutor(max_workers=max(1, len(seats))) as executor:
                future_revisions = {}
                for index, output in enumerate(seat_outputs):
                    seat = seats[index] if index < len(seats) else {}
                    revision_messages = [
                        {
                            "role": "system",
                            "content": (
                                "你是独立席位修订轮，只能根据自己的首轮结论、盲评摘要和证据包修订。\n"
                                "不得读取其他席位修订内容，不得新增证据包之外的来源。\n"
                                "risk_level 仅使用 low/medium/high/critical/unknown；"
                                "critical 必须通过 risk_reason 说明与 high 的实质区别。\n"
                                "answer 和 risk_level 必须是标量字符串，不能是逐席位列表。\n"
                                "严格只返回一个 JSON 对象，不要 Markdown。"
                            ),
                        },
                        {
                            "role": "user",
                            "content": (
                                f"原始问题：\n{question}\n\n"
                                f"证据包：\n{evidence_text}\n\n"
                                f"你的首轮结论：\n{json.dumps(output, ensure_ascii=False)}\n\n"
                                f"盲评摘要：\n{revision_summaries}\n\n"
                                "修订并返回原字段：answer, claims, assumptions, "
                                "counterpoints, unknowns, risk_level, risk_reason, failure_flags。"
                            ),
                        },
                    ]
                    future_revisions[executor.submit(
                        self.runner,
                        seat,
                        revision_messages,
                        timeout,
                    )] = (index, seat, output)

                for future, (index, seat, original) in future_revisions.items():
                    try:
                        revised = _normalize_seat_output(_extract_json(future.result(timeout=timeout)))
                        revised["seat_id"] = seat["id"]
                        revised["model"] = seat["model"]
                        revised["role"] = seat["role"]
                        revised["_prompt_hash"] = hashlib.sha256(
                            json.dumps(original, ensure_ascii=False).encode("utf-8")
                        ).hexdigest()
                        seat_outputs[index] = revised
                        seat_status.append({
                            "seat_id": f"{seat['id']}:revision",
                            "status": "ok",
                            "role": seat["role"],
                        })
                    except Exception as exc:
                        seat_status.append({
                            "seat_id": f"{seat['id']}:revision",
                            "status": "error",
                            "role": seat["role"],
                            "error": str(exc),
                        })

        writer = dict(council.get("writer", {}) or {})
        if not writer:
            return CouncilResponse(
                trace_id=trace_id,
                mode=mode,
                answer="审议结论已生成，但未配置独立 Writer。",
                confidence="low",
                evidence=evidence_items,
                seat_status=seat_status,
                audit={
                    "rounds": 1 + revision_count,
                    "reviews": review_outputs,
                    "status": "writer_missing",
                },
            )

        writer.setdefault("name", "独立综合 Writer")
        writer.setdefault("role", "writer")
        writer.setdefault("model", config.get("llm.model", ""))
        writer.setdefault("base_url", config.get("llm.base_url", ""))
        writer.setdefault("temperature", 0.1)

        writer_messages = [
            {
                "role": "system",
                "content": (
                    "你是独立最终综合 Writer，不参与首轮或盲评，不得根据票数直接取多数。\n"
                    "只使用证据包和匿名盲评中的可验证内容；不得新增证据。\n"
                    "区分事实、推断、建议和未知项，并保留真实分歧。\n"
                    "unknown、cannot determine、cannot be determined、无法确定具有相同语义，"
                    "只能表达为 unknown。\n"
                    "critical 与 high 不是同义词：只有存在不可逆、灾难性或立即阻断影响时才使用 critical，"
                    "否则统一为 high；如果风险级别不一致却没有充分 risk_reason，必须记录分歧。\n"
                    "answer 必须是 JSON 字符串，risk_level 若涉及时必须是单个 JSON 字符串；"
                    "不得输出 seat_id/value/reason 列表。\n"
                    "严格只返回一个 JSON 对象，不要 Markdown。"
                ),
            },
            {
                "role": "user",
                "content": (
                    f"原始问题：\n{question}\n\n"
                    f"证据包：\n{evidence_text}\n\n"
                    f"结构化首轮结论：\n{json.dumps(seat_outputs, ensure_ascii=False)}\n\n"
                    f"盲评摘要：\n{json.dumps(review_outputs, ensure_ascii=False)}\n\n"
                    "disagreements 仅列真正的意见冲突（字符串数组），不要列缺失信息。"
                    "clarification_questions 仅列用户能回答且会改变结论的关键问题，"
                    "用用户的语言，每题只问一件事，最多三题。不要重复询问证据包中已回答的问题；"
                    "已有信息足以给出结论，或继续追问不会改变结论时，返回 []。\n"
                    "输出 answer, confidence(high|medium|low|unknown), disagreements, clarification_questions, "
                    "evidence_used(evidence_id列表), unsupported_claims。"
                ),
            },
        ]
        clarification_questions = []
        written = {}
        try:
            written = _extract_json(self.runner(writer, writer_messages, timeout))
            answer_values, _ = _field_values(written.get("answer", "unknown"))
            answer = answer_values[0] if len(answer_values) == 1 else "unknown"
            confidence = str(written.get("confidence", "low"))
            disagreements, clarification_questions = _writer_followup(written)
        except Exception as exc:
            answer = "最终 Writer 综合失败；已保留结构化首轮结论和盲评结果。"
            confidence = "low"
            disagreements = [f"writer_error: {exc}"]

        if require_citations:
            supported_ids = {item["evidence_id"] for item in evidence_items}
            for output in seat_outputs:
                for claim in output.get("claims", []):
                    if not isinstance(claim, dict):
                        continue
                    claim["evidence_ids"] = [
                        evidence_id for evidence_id in claim.get("evidence_ids", [])
                        if evidence_id in supported_ids
                    ]

        disagreements.extend(_risk_inconsistencies(seat_outputs))
        disagreements = list(dict.fromkeys(str(item) for item in disagreements if str(item).strip()))

        return CouncilResponse(
            trace_id=trace_id,
            mode=mode,
            answer=answer,
            confidence=confidence if confidence in {"high", "medium", "low", "unknown"} else "low",
            disagreements=disagreements,
            clarification_questions=clarification_questions,
            evidence=evidence_items,
            seat_status=seat_status,
            audit={
                "created_at": _utc_now(),
                "config_hash": _config_hash(),
                "rounds": 1 + revision_count,
                "candidate_map": candidate_map,
                "seat_outputs": seat_outputs,
                "reviews": review_outputs,
                "writer_disagreements": written.get("disagreements", []),
                "status": "completed",
            },
        )
