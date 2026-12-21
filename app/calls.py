"""Call state, ordered turn processing, snapshots over SSE and note storage."""
import asyncio
import json
import re
import uuid
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.model_adapter import ModelError, get_adapter

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
NOTES = ROOT / "notes"
MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")
BASE_URL = "http://scopepilot"
KEEPALIVE_SECONDS = 15

NEXT_STEPS = [
    "Ask which month the charge is for",
    "Ask the billed amount",
    "Ask the usual amount",
    "Review invoice details",
    "Explain the difference to the customer",
]

router = APIRouter(prefix="/api/calls")
CALLS: dict[str, "Call"] = {}


def _load_conversation() -> dict:
    return json.loads((DATA / "conversation.json").read_text(encoding="utf-8"))


def _now() -> str:
    return datetime.now().strftime("%H:%M:%S")


def _month_year(month: str) -> str:
    import datetime as _dt
    return _dt.date(int(month[:4]), int(month[5:7]), 1).strftime("%B %Y")


def _prev_month(month: str) -> str:
    y, m = int(month[:4]), int(month[5:])
    y, m = (y - 1, 12) if m == 1 else (y, m - 1)
    return f"{y:04d}-{m:02d}"


def _month_name(month: str) -> str:
    return date(int(month[:4]), int(month[5:]), 1).strftime("%B")


def _money(v) -> str:
    v = int(v) if float(v).is_integer() else v
    return f"-₪{abs(v)}" if v < 0 else f"₪{v}"


class Call:
    def __init__(self, app):
        self.app = app
        self.call_id = uuid.uuid4().hex
        self.conversation = _load_conversation()
        self.customer_id = self.conversation["customer_id"]
        self.scope = list(self.conversation["scope"])
        self.turns = {t["turn_id"]: t for t in self.conversation["turns"]}
        self.adapter = get_adapter()
        self.mode = self.adapter.mode
        self.seen_turns: set[int] = set()
        self.processed: list[dict] = []
        self.queue: asyncio.Queue = asyncio.Queue()
        self.subscribers: set[asyncio.Queue] = set()
        self.records_fetched = False
        self.details: dict[str, dict] = {}
        self.state = {
            "call_id": self.call_id, "mode": self.mode, "status": "active",
            "processed_turns": 0, "intent": "unknown", "customer": None,
            "subscriptions": None, "invoice_totals": None, "invoice_details": None,
            "procedure": None, "next_missing": None, "claims": {},
            "acknowledged_explanation": False, "analysis": None, "draft": None,
            "saved": None, "error": None, "log": [],
        }
        model = getattr(self.adapter, "model", None)
        if self.mode == "live":
            self.log("mode", f"Mode: Live ({model or 'Anthropic model'})")
        else:
            self.log("mode", "Mode: Mock (scripted model output)")
        self.worker = asyncio.create_task(self._worker())

    # ---- state helpers -------------------------------------------------
    def log(self, kind: str, message: str) -> None:
        self.state["log"].append({"ts": _now(), "kind": kind, "message": message})

    def log_model(self, what: str) -> None:
        call = self.adapter.last_call
        if call:
            self.log("model", f"{call['model']} answered: {what} ({call['seconds']:.1f}s, {call['tokens']} tokens)")
        else:
            self.log("model", f"Scripted answer: {what} (no API call)")

    def snapshot(self) -> dict:
        return json.loads(json.dumps(self.state))

    def push(self) -> None:
        snap = self.snapshot()
        for q in list(self.subscribers):
            q.put_nowait(snap)

    def _client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app), base_url=BASE_URL)

    async def _get(self, client: httpx.AsyncClient, path: str) -> dict:
        r = await client.get(path)
        r.raise_for_status()
        return r.json()

    # ---- turn processing -----------------------------------------------
    def enqueue(self, turn_id: int) -> bool:
        if turn_id in self.seen_turns or turn_id not in self.turns:
            return False
        self.seen_turns.add(turn_id)
        self.queue.put_nowait(turn_id)
        return True

    async def _worker(self) -> None:
        while True:
            turn_id = await self.queue.get()
            try:
                await self._process(turn_id)
            except ModelError as e:
                self.state["error"] = str(e)
                self.log("error", f"Model error on turn {turn_id}: {e}")
                self.push()
            except Exception as e:  # keep the worker alive
                self.state["error"] = f"{type(e).__name__}: {e}"
                self.log("error", f"Processing error on turn {turn_id}: {type(e).__name__}")
                self.push()
            finally:
                self.queue.task_done()

    async def _process(self, turn_id: int) -> None:
        t = self.turns[turn_id]
        new_turn = {"turn_id": turn_id, "speaker": t["speaker"], "text": t["text"]}
        known = {k: v["value"] for k, v in self.state["claims"].items()}
        known["acknowledged_explanation"] = self.state["acknowledged_explanation"]
        result = await self.adapter.interpret(
            allowed_intents=self.scope, call_date=self.conversation["call_date"],
            recent_turns=self.processed[-6:], new_turn=new_turn, known_facts=known,
        )
        self.log_model(f"turn {turn_id}")
        self.processed.append(new_turn)
        self.state["processed_turns"] = len(self.processed)

        intent = result.get("intent") or "unknown"
        if intent not in self.scope:
            intent = "unknown"
        if intent != self.state["intent"]:
            self.state["intent"] = intent
            self.log("intent", f"Intent: {intent} (turn {turn_id})")
        self.push()

        if intent in self.scope and not self.records_fetched:
            await self._fetch_records(intent)

        updates = result.get("customer_updates") or {}
        facts = []
        for key in ("month", "charged", "usual"):
            if key in updates and updates[key] is not None:
                self.state["claims"][key] = {"value": updates[key], "status": "Needs verification"}
                facts.append(f"{key}={updates[key]}")
        if updates.get("acknowledged_explanation"):
            self.state["acknowledged_explanation"] = True
            facts.append("customer acknowledged explanation")
        if facts:
            self.log("facts", "Customer reported: " + ", ".join(facts))

        req = result.get("tool_request")
        if req:
            await self._handle_tool(req)

        self._compute_analysis()
        self._update_checklist()
        self.push()

    async def _fetch_records(self, intent: str) -> None:
        cid = self.customer_id
        async with self._client() as c:
            path = f"/api/customers/{cid}"
            cust = await self._get(c, path)
            self.state["customer"] = {k: cust.get(k) for k in ("customer_id", "name", "account_status", "currency")}
            self.log("api", f"GET {path} → {cust.get('name')} ({cust.get('account_status')})")
            self.push()

            path = f"/api/customers/{cid}/subscriptions"
            subs = await self._get(c, path)
            self.state["subscriptions"] = subs["subscriptions"]
            self.log("api", f"GET {path} → {len(subs['subscriptions'])} subscriptions")
            self.push()

            path = f"/api/customers/{cid}/invoices"
            tot = await self._get(c, path)
            self.state["invoice_totals"] = tot["invoices"]
            self.log("api", f"GET {path} → {len(tot['invoices'])} totals")
            self.push()

            path = f"/api/procedures/{intent}"
            proc = await self._get(c, path)
            self.state["procedure"] = {
                "checklist": [{"text": s, "done": False} for s in proc["checklist"]],
                "document_url": proc["document_url"],
            }
            self.log("api", f"GET {path} → {len(proc['checklist'])} checklist steps")
        self.records_fetched = True
        self._update_checklist()
        self.push()

    async def _fetch_details(self, client: httpx.AsyncClient, month: str, kind: str) -> dict | None:
        if month in self.details:
            return self.details[month]
        path = f"/api/customers/{self.customer_id}/invoices/{month}"
        r = await client.get(path)
        if r.status_code != 200:
            self.log(kind, f"GET {path} → {r.status_code}")
            return None
        d = r.json()
        self.details[month] = d
        self.log(kind, f"GET {path} → total {_money(d['total'])}, {len(d['items'])} items")
        return d

    async def _handle_tool(self, req: dict) -> None:
        name = req.get("name")
        month = (req.get("arguments") or {}).get("month")
        if name != "get_invoice_details":
            self.log("tool", f"Rejected tool request: unknown tool {name!r}")
            return
        if not isinstance(month, str) or not MONTH_RE.match(month):
            self.log("tool", "Rejected get_invoice_details: month must be YYYY-MM")
            return
        if self.state["intent"] not in self.scope:
            self.log("tool", "Rejected get_invoice_details: intent out of scope")
            return
        if month in self.details:
            return
        async with self._client() as c:
            d = await self._fetch_details(c, month, "tool")
            if d is None:
                return
            self.state["invoice_details"] = {"month": d["month"], "total": d["total"], "items": d["items"]}
            await self._fetch_details(c, _prev_month(month), "tool")

    def _compute_analysis(self) -> None:
        cur = self.state["invoice_details"]
        subs = self.state["subscriptions"]
        if not cur or subs is None or self.state["analysis"]:
            return
        month = cur["month"]
        pm = _prev_month(month)
        prev = self.details.get(pm)
        if not prev:
            return
        key = lambda i: (i.get("service"), i.get("description"), i.get("amount"))  # noqa: E731
        cur_keys = {key(i) for i in cur["items"]}
        missing = [i for i in prev["items"] if key(i) not in cur_keys and i.get("amount", 0) < 0]
        diff = cur["total"] - prev["total"]
        parts = []
        for item in missing:
            sub = next((s for s in subs if s.get("id") == item.get("service")), None)
            promo = (sub or {}).get("promotion") or {}
            label = (sub or {}).get("name", item.get("service"))
            desc = (item.get("description") or "credit").lower()
            if promo.get("end"):
                parts.append(f"{label} {desc} ({_money(item['amount'])}) ended {promo['end']}")
            else:
                parts.append(f"{label} {desc} ({_money(item['amount'])}) no longer applied")
        if parts:
            explanation = "; ".join(parts) + f"; {_month_name(month)} has no credit line."
        else:
            explanation = "Records do not account for the difference; recommend billing review."
        self.state["analysis"] = {
            "month": month, "current_total": cur["total"], "previous_month": pm,
            "previous_total": prev["total"], "difference": diff, "explanation": explanation,
            "sources": [
                f"Invoice, {_month_year(month)} (itemized)",
                f"Invoice, {_month_year(pm)} (itemized)",
                "Subscriptions and promotions record",
            ],
        }
        self.log("api", f"Analysis: {month} vs {pm} difference {_money(diff)} — {explanation}")

    def _update_checklist(self) -> None:
        s = self.state
        claims = s["claims"]
        known = {
            "month": "month" in claims, "charged": "charged" in claims, "usual": "usual" in claims,
            "details": s["invoice_details"] is not None, "explained": s["acknowledged_explanation"],
        }
        if s["procedure"]:
            done = [
                known["month"] and known["charged"],
                known["usual"],
                s["invoice_totals"] is not None and known["details"],
                s["subscriptions"] is not None and s["analysis"] is not None,
                known["explained"],
            ]
            for item, d in zip(s["procedure"]["checklist"], done):
                item["done"] = bool(d)
        if s["intent"] not in self.scope:
            s["next_missing"] = None
            return
        checks = [known["month"], known["charged"], known["usual"],
                  known["details"] and s["analysis"] is not None, known["explained"]]
        s["next_missing"] = next((NEXT_STEPS[i] for i, ok in enumerate(checks) if not ok), None)

    # ---- end / note ----------------------------------------------------
    async def end(self) -> None:
        await self.queue.join()
        if self.state["status"] != "active":
            return
        self.state["status"] = "drafting"
        self.push()
        facts = {"claims": self.state["claims"],
                 "acknowledged_explanation": self.state["acknowledged_explanation"],
                 "analysis": self.state["analysis"]}
        records = {"customer": self.state["customer"], "subscriptions": self.state["subscriptions"],
                   "invoice_totals": self.state["invoice_totals"],
                   "invoice_details": self.state["invoice_details"]}
        try:
            draft = await self.adapter.draft_summary(transcript=list(self.processed), facts=facts, records=records)
        except ModelError as e:
            self.state["error"] = str(e)
            self.state["status"] = "active"
            self.log("error", f"Model error while drafting: {e}")
            self.push()
            return
        self.log_model("note draft")
        self.state["draft"] = draft
        self.state["status"] = "ready"
        self.log("draft", "Draft note ready for review")
        self.push()


def _get_call(call_id: str) -> Call:
    call = CALLS.get(call_id)
    if not call:
        raise HTTPException(404, "Unknown call")
    return call


class TurnIn(BaseModel):
    turn_id: int


class NoteIn(BaseModel):
    text: str


@router.post("")
async def create_call(request: Request):
    call = Call(request.app)
    CALLS[call.call_id] = call
    conv = call.conversation
    return {
        "call_id": call.call_id, "mode": call.mode,
        "conversation": {
            "agent": conv["agent"], "call_date": conv["call_date"],
            "gap_between_speakers_seconds": conv["gap_between_speakers_seconds"],
            "turns": [{"turn_id": t["turn_id"], "speaker": t["speaker"], "text": t["text"],
                       "audio_url": "/data/" + t["audio"], "duration_seconds": t["duration_seconds"]}
                      for t in conv["turns"]],
        },
    }


@router.get("/{call_id}/events")
async def events(call_id: str, request: Request):
    call = _get_call(call_id)
    q: asyncio.Queue = asyncio.Queue()
    call.subscribers.add(q)
    q.put_nowait(call.snapshot())

    async def stream():
        try:
            while True:
                if await request.is_disconnected():
                    break
                try:
                    snap = await asyncio.wait_for(q.get(), timeout=KEEPALIVE_SECONDS)
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
                    continue
                yield f"event: snapshot\ndata: {json.dumps(snap, ensure_ascii=False)}\n\n"
        finally:
            call.subscribers.discard(q)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.post("/{call_id}/turns")
async def post_turn(call_id: str, body: TurnIn):
    return {"accepted": _get_call(call_id).enqueue(body.turn_id)}


@router.post("/{call_id}/end")
async def end_call(call_id: str):
    call = _get_call(call_id)
    asyncio.create_task(call.end())
    return {"ok": True}


@router.post("/{call_id}/note")
async def save_note(call_id: str, body: NoteIn):
    call = _get_call(call_id)
    NOTES.mkdir(exist_ok=True)
    saved_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    path = NOTES / f"{call_id}.json"
    path.write_text(json.dumps({"call_id": call_id, "saved_at": saved_at, "text": body.text},
                               ensure_ascii=False, indent=2), encoding="utf-8")
    rel = f"notes/{call_id}.json"
    call.state["status"] = "saved"
    call.state["saved"] = {"at": saved_at, "path": rel}
    call.log("save", f"Note saved to {rel}")
    call.push()
    return {"saved": True, "call_id": call_id, "path": rel, "saved_at": saved_at}


@router.get("/{call_id}/note")
async def get_note(call_id: str):
    path = NOTES / f"{call_id}.json"
    if not path.exists():
        raise HTTPException(404, "No saved note")
    return json.loads(path.read_text(encoding="utf-8"))
