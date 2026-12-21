"""Model adapter (owner D): MockAdapter (scripted) and LiveAdapter (Anthropic API).

See CONTRACTS.md, section "Model adapter".
"""
from __future__ import annotations

import asyncio
import copy
import json
import os
import re
import time
from pathlib import Path
from typing import Optional, TypedDict

REPO_ROOT = Path(__file__).resolve().parent.parent
LLM_RESPONSES_PATH = REPO_ROOT / "data" / "llm_responses.json"

DEFAULT_MODEL = "claude-sonnet-5-5"
TOOL_NAME = "get_invoice_details"
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")


class TurnResult(TypedDict):
    intent: str
    customer_updates: dict
    tool_request: Optional[dict]


class ModelError(Exception):
    """Raised when the live model call fails or returns unusable output."""


class BaseAdapter:
    mode: str = "base"
    model_label: str = ""
    last_call: Optional[dict] = None  # model, seconds and tokens of the last real API response

    async def interpret(self, *, allowed_intents: list[str], call_date: str,
                        recent_turns: list[dict], new_turn: dict,
                        known_facts: dict) -> TurnResult:
        raise NotImplementedError

    async def draft_summary(self, *, transcript: list[dict], facts: dict,
                            records: dict) -> str:
        raise NotImplementedError


# --------------------------------------------------------------------------- mock

class MockAdapter(BaseAdapter):
    mode = "mock"
    model_label = "scripted"

    def __init__(self, path: Path = LLM_RESPONSES_PATH):
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        self._by_turn = {int(t["turn_id"]): t for t in data.get("turns", [])}
        self._summary = data.get("summary", "")

    async def interpret(self, *, allowed_intents, call_date, recent_turns,
                        new_turn, known_facts) -> TurnResult:
        await asyncio.sleep(0.3)
        entry = self._by_turn.get(int(new_turn["turn_id"]))
        if entry is None:
            return TurnResult(intent="unknown", customer_updates={}, tool_request=None)
        entry = copy.deepcopy(entry)
        return TurnResult(intent=entry.get("intent", "unknown"),
                          customer_updates=entry.get("customer_updates") or {},
                          tool_request=entry.get("tool_request"))

    async def draft_summary(self, *, transcript, facts, records) -> str:
        await asyncio.sleep(0.3)
        return self._summary


# --------------------------------------------------------------------------- live

_INTERPRET_SCHEMA = {
    "type": "object",
    "properties": {
        "intent": {"type": "string"},
        "customer_updates": {
            "type": "object",
            "properties": {
                "month": {"type": ["string", "null"]},
                "charged": {"type": ["number", "null"]},
                "usual": {"type": ["number", "null"]},
                "acknowledged_explanation": {"type": ["boolean", "null"]},
            },
            "required": ["month", "charged", "usual", "acknowledged_explanation"],
            "additionalProperties": False,
        },
        "request_invoice_month": {"type": ["string", "null"]},
    },
    "required": ["intent", "customer_updates", "request_invoice_month"],
    "additionalProperties": False,
}


def _fmt_turns(turns: list[dict]) -> str:
    if not turns:
        return "(none)"
    return "\n".join(f"[{t.get('turn_id')}] {t.get('speaker')}: {t.get('text')}" for t in turns)


def _system_prompt(allowed_intents: list[str], call_date: str) -> str:
    intents = ", ".join(allowed_intents) or "(none)"
    return (
        "You are a real-time copilot for a billing-support agent at a telecom company. "
        "You read a live call transcript one turn at a time and report structured observations. "
        f"The call takes place on {call_date}.\n\n"
        f"Allowed intents: {intents}. Set `intent` to the single allowed intent the conversation "
        "so far is about, or \"unknown\" if none applies yet (a greeting or small talk stays "
        "\"unknown\"; any topic outside the allowed list is \"unknown\").\n\n"
        "`customer_updates`: only facts the CUSTOMER newly states in the NEW turn and that are not "
        "already in known facts; set every other field to null.\n"
        "- month: the disputed billing month as YYYY-MM. Resolve month names relative to the call "
        "date to the most recent such month not after the call date (e.g. \"November\" on a "
        "December call is that year's November).\n"
        "- charged: the amount the customer says they were billed (number).\n"
        "- usual: the amount the customer says they normally pay (number).\n"
        "- acknowledged_explanation: true only if the customer explicitly indicates they "
        "understand/accept an explanation the agent gave.\n\n"
        "`request_invoice_month`: set to the disputed month (YYYY-MM) only when that month becomes "
        "known in this turn and is not already in known facts; otherwise null. This fetches the "
        "invoice details via get_invoice_details(month).\n\n"
        "Never invent facts. Return only the JSON object."
    )


class LiveAdapter(BaseAdapter):
    mode = "live"

    def __init__(self, api_key: Optional[str] = None, model: Optional[str] = None):
        import anthropic  # imported lazily so mock mode works without the package

        self._anthropic = anthropic
        self.model = (model or os.environ.get("ANTHROPIC_MODEL", "").strip() or DEFAULT_MODEL)
        self.model_label = self.model
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key or os.environ.get("ANTHROPIC_API_KEY", "").strip(),
            timeout=30.0,
        )

    async def _call(self, **kwargs):
        self.last_call = None
        started = time.monotonic()
        try:
            resp = await self._client.messages.create(model=self.model, **kwargs)
        except self._anthropic.APIStatusError as e:
            raise ModelError(f"Model API error (HTTP {e.status_code})") from None
        except self._anthropic.APIConnectionError:
            raise ModelError("Model API connection error") from None
        except self._anthropic.APIError:
            raise ModelError("Model API error") from None
        self.last_call = {
            "model": resp.model,
            "seconds": time.monotonic() - started,
            "tokens": resp.usage.input_tokens + resp.usage.output_tokens,
        }
        if resp.stop_reason == "refusal":
            raise ModelError("Model declined the request")
        if resp.stop_reason == "max_tokens":
            raise ModelError("Model output was truncated")
        text = "".join(b.text for b in resp.content if getattr(b, "type", None) == "text").strip()
        if not text:
            raise ModelError("Model returned no text")
        return text

    async def interpret(self, *, allowed_intents, call_date, recent_turns,
                        new_turn, known_facts) -> TurnResult:
        user = (
            f"Known facts so far (JSON): {json.dumps(known_facts or {}, ensure_ascii=False)}\n\n"
            f"Recent turns:\n{_fmt_turns(list(recent_turns or [])[-6:])}\n\n"
            f"NEW turn:\n{_fmt_turns([new_turn])}"
        )
        text = await self._call(
            max_tokens=2000,
            system=_system_prompt(allowed_intents, call_date),
            messages=[{"role": "user", "content": user}],
            output_config={"effort": "low",
                           "format": {"type": "json_schema", "schema": _INTERPRET_SCHEMA}},
        )
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, TypeError):
            raise ModelError("Model returned invalid JSON") from None
        return self._normalize(data, allowed_intents, known_facts or {})

    @staticmethod
    def _normalize(data: dict, allowed_intents: list[str], known: dict) -> TurnResult:
        if not isinstance(data, dict):
            raise ModelError("Model returned unexpected output")
        intent = data.get("intent")
        if intent not in allowed_intents:
            intent = "unknown"

        raw = data.get("customer_updates") or {}
        updates: dict = {}
        month = raw.get("month")
        if isinstance(month, str) and MONTH_RE.match(month.strip()):
            updates["month"] = month.strip()
        for key in ("charged", "usual"):
            v = raw.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0:
                updates[key] = int(v) if float(v).is_integer() else float(v)
        if raw.get("acknowledged_explanation") is True:
            updates["acknowledged_explanation"] = True
        # keep only facts that are new
        updates = {k: v for k, v in updates.items() if known.get(k) != v}

        tool_request = None
        req = data.get("request_invoice_month")
        req_month = req.strip() if isinstance(req, str) else None
        if req_month and MONTH_RE.match(req_month) and not known.get("month"):
            tool_request = {"name": TOOL_NAME, "arguments": {"month": req_month}}
        elif "month" in updates and not known.get("month"):
            tool_request = {"name": TOOL_NAME, "arguments": {"month": updates["month"]}}
        return TurnResult(intent=intent, customer_updates=updates, tool_request=tool_request)

    async def draft_summary(self, *, transcript, facts, records) -> str:
        system = (
            "You write CRM call notes for a billing-support team. Write a short, factual English "
            "note of 3-4 sentences in plain prose (no headings, no bullet points): why the customer "
            "called, what the records showed, what the agent explained, and how the call ended. "
            "Use only information in the transcript and records. Do not promise refunds, credits "
            "or follow-ups that were not stated."
        )
        user = (
            f"Transcript:\n{_fmt_turns(transcript)}\n\n"
            f"Customer-reported facts (JSON): {json.dumps(facts or {}, ensure_ascii=False)}\n\n"
            f"Records (JSON): {json.dumps(records or {}, ensure_ascii=False, default=str)}"
        )
        return await self._call(
            max_tokens=4000,
            system=system,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": "low"},
        )


def get_adapter() -> BaseAdapter:
    if os.environ.get("ANTHROPIC_API_KEY", "").strip():
        return LiveAdapter()
    return MockAdapter()
