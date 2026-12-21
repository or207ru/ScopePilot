# ScopePilot shared contracts

Fixed before parallel work. All components must follow these exactly.

## Layout

```
app/main.py           FastAPI app: static files, business routes, call routes, SSE   (owner C)
app/business.py       Read-only business API router backed by data/*.json          (owner C)
app/calls.py          Call state, turn queue, snapshot building, note storage        (owner C)
app/model_adapter.py  MockAdapter + LiveAdapter, get_adapter()                      (owner D)
static/index.html, static/app.js, static/styles.css   Browser UI                    (owners B+E)
data/                 Supplied fictional records + audio (read-only)
notes/                Saved notes: notes/<call_id>.json
```

Run: `uvicorn app.main:app --port 8000` then open http://localhost:8000/.
Audio served at `/data/audio/NN.wav` (static mount of `data/` at `/data`).

## Identity and scope

- One call = one `call_id` (uuid4 hex). Server binds `customer_id` (from data/conversation.json) to the call. The browser never sends a customer id.
- Agent scope (allowed intents): `["unexpected_charge"]` from conversation.json. Anything else is `"unknown"`.
- Mode: `"live"` if env `ANTHROPIC_API_KEY` is set (non-empty), else `"mock"`. Never switch silently.

## HTTP API (browser → server)

| Method | Path | Body | Response |
|---|---|---|---|
| POST | `/api/calls` | none | `{call_id, mode, conversation}` where `conversation = {agent, call_date, gap_between_speakers_seconds, turns:[{turn_id, speaker, text, audio_url, duration_seconds}]}` |
| GET | `/api/calls/{call_id}/events` | – | SSE stream. Only event name: `snapshot`, data = full Snapshot JSON. First event sent immediately on connect. |
| POST | `/api/calls/{call_id}/turns` | `{turn_id}` | `{accepted: bool}` (false if duplicate/unknown). Server uses its own scripted transcript for that turn id. Turns processed strictly in order on a per-call asyncio queue. |
| POST | `/api/calls/{call_id}/end` | none | `{ok: true}`. Server waits for queued turns + pending tool results, then drafts the note and pushes snapshot with `draft`. |
| POST | `/api/calls/{call_id}/note` | `{text}` | `{saved: true, call_id, path, saved_at}`. Writes `notes/<call_id>.json` = `{call_id, saved_at, text}`. Only called by the agent clicking Save. |
| GET | `/api/calls/{call_id}/note` | – | saved note JSON or 404 (for verification). |

Browser (B) flow: POST /api/calls → open EventSource → play clips in order; between clips insert `gap_between_speakers_seconds` only when speaker changes; at each clip end reveal `speaker`, elapsed time `mm:ss`, text and POST its turn once; after the last turn POST /end. "Restart" closes EventSource, stops audio, clears UI and starts a new call.

## Business API (read-only, server calls these over HTTP itself via httpx)

| Path | Source | Response |
|---|---|---|
| GET `/api/customers/{cid}` | customer.json | as file |
| GET `/api/customers/{cid}/subscriptions` | subscriptions.json | as file |
| GET `/api/customers/{cid}/invoices` | invoices.json | `{customer_id, currency, invoices:[{month,total}]}` (totals only, no items) |
| GET `/api/customers/{cid}/invoices/{month}` | invoices.json | `{customer_id, currency, month, total, items:[...]}`; 400 if month not `YYYY-MM`, 404 if missing |
| GET `/api/procedures/{intent}` | unexpected_charge.json | `{intent, checklist:[str], document_url:"/api/procedures/unexpected_charge/document"}` |
| GET `/api/procedures/{intent}/document` | unexpected_charge_procedure.md | `text/markdown` |

Unknown customer id → 404.

## Model adapter (D) — `app/model_adapter.py`

```python
class TurnResult(TypedDict):
    intent: str                  # "unknown" or an allowed intent
    customer_updates: dict       # newly reported facts only: month ("YYYY-MM"), charged (number), usual (number), acknowledged_explanation (bool)
    tool_request: dict | None    # {"name": "get_invoice_details", "arguments": {"month": "YYYY-MM"}} or None

class BaseAdapter:
    mode: str  # "mock" | "live"
    async def interpret(self, *, allowed_intents: list[str], call_date: str,
                        recent_turns: list[dict],   # prior turns [{turn_id, speaker, text}], max last 6
                        new_turn: dict,             # {turn_id, speaker, text}
                        known_facts: dict) -> TurnResult
    async def draft_summary(self, *, transcript: list[dict], facts: dict, records: dict) -> str

def get_adapter() -> BaseAdapter   # live if ANTHROPIC_API_KEY set, else mock
```

- Mock: returns data/llm_responses.json entry for `new_turn["turn_id"]`; summary = its `summary`.
- Live: Anthropic Messages API (model from env `ANTHROPIC_MODEL`), only past+current turn (never future turns, never the scripted answers or the known explanation). Raises `ModelError(str)` on failure (no fallback).
- Only tool: `get_invoice_details(month)`.

## Snapshot (server → browser via SSE, event `snapshot`)

```json
{
  "call_id": "…", "mode": "mock|live",
  "status": "active|drafting|ready|saved",
  "processed_turns": 4,
  "intent": "unknown|unexpected_charge",
  "customer": {"customer_id":"100245","name":"Daniel Cohen","account_status":"active","currency":"ILS"} ,
  "subscriptions": [ ... as API ... ],
  "invoice_totals": [{"month":"2026-09","total":120}, ...],
  "invoice_details": {"month":"2026-11","total":149,"items":[...]} ,
  "procedure": {"checklist":[{"text":"…","done":false}], "document_url":"/api/procedures/unexpected_charge/document"},
  "next_missing": "Ask which month the charge is for" ,
  "claims": {"month":{"value":"2026-11","status":"Needs verification"}, "charged":{...}, "usual":{...}},
  "acknowledged_explanation": false,
  "analysis": {
     "month":"2026-11","current_total":149,"previous_month":"2026-10","previous_total":120,
     "difference":29,
     "explanation":"Internet Security promotional credit (-₪29) ended 2026-10-31; November has no credit line.",
     "sources":["Invoice, November 2026 (itemized)","Invoice, October 2026 (itemized)","Subscriptions and promotions record"]
  },
  "draft": null,
  "saved": null,
  "error": null,
  "log": [{"ts":"12:00:01","kind":"mode|model|intent|facts|api|tool|draft|save|error","message":"…"}]
}
```

Any not-yet-known field is `null` (claims: `{}`). Analysis is computed from returned records (diff of items vs previous month + promotion end date), never hard-coded.

Checklist `done` rules (server): 1 = month+charged known; 2 = usual known; 3 = totals+details fetched; 4 = subscriptions fetched and analysis present; 5 = acknowledged_explanation true.
`next_missing`: first of "Ask which month the charge is for", "Ask the billed amount", "Ask the usual amount", "Review invoice details", "Explain the difference to the customer", then null.

Log must never contain secrets or model reasoning.
