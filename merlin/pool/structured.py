"""Structured JSON output helper with single automated repair retry (POOL-08)."""

from __future__ import annotations

import json
import re
from typing import Any, TypeVar

from pydantic import BaseModel, ValidationError

from merlin.pool.models import ChatMessage, ChatRequest, ChatResponse, MalformedOutputError
from merlin.pool.router import ModelRouter

T = TypeVar("T", bound=BaseModel)

_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$", re.DOTALL | re.IGNORECASE)


def extract_json_text(raw: str) -> str:
    """Strip optional markdown code fences while leaving bare text untouched."""
    match = _FENCE_RE.match(raw)
    return match.group(1).strip() if match else raw.strip()


def _parse_json_object(raw: str) -> dict[str, Any]:
    cleaned = extract_json_text(raw)
    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError(f"Expected JSON object, got {type(parsed).__name__}")
    return parsed


def _build_repair_request(
    original: ChatRequest,
    bad_output: str,
    reason: str,
) -> ChatRequest:
    snippet = bad_output[:1500]
    repair_prompt = (
        "Your previous response was invalid JSON or failed schema validation.\n"
        f"Error: {reason}\n"
        "Return ONLY a single valid JSON object fixing this error. No commentary or fences."
    )
    messages = (
        *original.messages,
        ChatMessage(role="assistant", content=snippet if snippet else "(empty)"),
        ChatMessage(role="user", content=repair_prompt),
    )
    return original.model_copy(
        update={
            "messages": messages,
            "request_id": f"{original.request_id}:repair",
            "json_mode": True,
        }
    )


async def chat_json(
    router: ModelRouter,
    request: ChatRequest,
) -> tuple[dict[str, Any], ChatResponse]:
    """Request a JSON object with 1 automated repair retry on malformed output."""
    json_req = request.model_copy(update={"json_mode": True}) if not request.json_mode else request
    first_resp = await router.chat(json_req)
    try:
        return _parse_json_object(first_resp.content), first_resp
    except (json.JSONDecodeError, ValueError) as exc:
        repair_req = _build_repair_request(json_req, first_resp.content, str(exc))

    second_resp = await router.chat(repair_req)
    try:
        return _parse_json_object(second_resp.content), second_resp
    except (json.JSONDecodeError, ValueError) as exc:
        raise MalformedOutputError(
            f"JSON output remained invalid after 1 repair retry: {exc}"
        ) from exc


async def chat_structured(
    router: ModelRouter,
    request: ChatRequest,
    schema: type[T],
) -> tuple[T, ChatResponse]:
    """Request and validate a Pydantic model with 1 automated repair retry."""
    json_req = request.model_copy(update={"json_mode": True}) if not request.json_mode else request
    first_resp = await router.chat(json_req)
    try:
        parsed = _parse_json_object(first_resp.content)
        return schema.model_validate(parsed), first_resp
    except (json.JSONDecodeError, ValueError, ValidationError) as exc:
        repair_req = _build_repair_request(json_req, first_resp.content, str(exc))

    second_resp = await router.chat(repair_req)
    try:
        parsed = _parse_json_object(second_resp.content)
        return schema.model_validate(parsed), second_resp
    except (json.JSONDecodeError, ValueError, ValidationError) as exc:
        raise MalformedOutputError(
            f"Structured output failed {schema.__name__} validation after 1 repair retry: {exc}"
        ) from exc