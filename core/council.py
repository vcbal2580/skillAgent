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
    text = text.strip()
    if text.startswith("{") and text.endswith("}"):
        return json.loads(text)
    match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    if match:
        return json.loads(match.group(1))
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        return json.loads(text[start:end + 1])
    raise ValueError("response did not contain a JSON object")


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
                    "严格只返回一个 JSON 对象，不要 Markdown，不要额外解释。"
                )
                prompt = {
                    "role": "user",
                    "content": (
                        f"原始问题：\n{question}\n\n"
                        f"证据包：\n{evidence_text}\n\n"
                        "输出字段：answer, claims[{claim,evidence_ids,confidence}], "
                        "assumptions, counterpoints, unknowns, risk_level, failure_flags。"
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
                    parsed = _extract_json(text)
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
                                "counterpoints, unknowns, risk_level, failure_flags。"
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
                        revised = _extract_json(future.result(timeout=timeout))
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
                    "输出 answer, confidence(high|medium|low|unknown), disagreements, "
                    "evidence_used(evidence_id列表), unsupported_claims。"
                ),
            },
        ]
        try:
            written = _extract_json(self.runner(writer, writer_messages, timeout))
            answer = str(written.get("answer", "")).strip()
            confidence = str(written.get("confidence", "low"))
            disagreements = written.get("disagreements", [])
            if not isinstance(disagreements, list):
                disagreements = [str(disagreements)]
        except Exception as exc:
            answer = "最终 Writer 综合失败；已保留结构化首轮结论和盲评结果。"
            confidence = "low"
            disagreements = [f"writer_error: {exc}"]

        if require_citations:
            supported_ids = {item["evidence_id"] for item in evidence_items}
            for output in seat_outputs:
                for claim in output.get("claims", []):
                    claim["evidence_ids"] = [
                        evidence_id for evidence_id in claim.get("evidence_ids", [])
                        if evidence_id in supported_ids
                    ]

        return CouncilResponse(
            trace_id=trace_id,
            mode=mode,
            answer=answer,
            confidence=confidence if confidence in {"high", "medium", "low", "unknown"} else "low",
            disagreements=disagreements,
            evidence=evidence_items,
            seat_status=seat_status,
            audit={
                "created_at": _utc_now(),
                "config_hash": _config_hash(),
                "rounds": 1 + revision_count,
                "candidate_map": candidate_map,
                "seat_outputs": seat_outputs,
                "reviews": review_outputs,
                "status": "completed",
            },
        )
