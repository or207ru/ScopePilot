# ScopePilot

A small English demo of a real-time copilot for a billing support agent. A customer (Daniel Cohen, account 100245) calls about an unexpected ₪149 November bill. While the scripted call plays, the backend detects the intent, pulls company records and the approved procedure through its own read-only APIs, asks for the itemized invoice, explains the ₪29 difference from the records, and drafts a CRM note that the agent edits and saves.

## Requirements

- Python 3.11+
- A modern browser (Chrome, Edge, Safari, Firefox)

## Run

```bash
git clone https://github.com/or207ru/ScopePilot.git
cd ScopePilot
python3.11 -m venv .venv          # or any newer version; Windows: py -3.11 -m venv .venv
source .venv/bin/activate         # Windows: .venv\Scripts\activate
pip install -r requirements.txt
cp .env.example .env              # optional, first setup only: overwrites an existing .env (see Modes)
python -m uvicorn app.main:app --port 8000
```

Open http://localhost:8000 and click **Start call**. The call takes about one minute. When it ends, the note draft appears on the right; edit it and click **Save**. Saved notes go to `notes/<call_id>.json`. **Restart** starts a fresh call.

To look at the individual stages while the demo runs:

- **Pause** freezes the call so you can inspect what is on screen; **Resume** continues from the same point. A step already in progress may still finish and update the screen.
- **Stop** ends the demo early and leaves the current state on screen. A stopped call cannot be resumed and gets no note draft; **Start call** begins a new one.

## Screen layout

- **Left side: demo only.** Shows what the system is doing behind the scenes: **Call playback** (start, restart, pause and stop controls, and the live transcript, standing in for a real phone call) and **Activity** (current mode and a log of the backend's steps).
- **Right side: the actual feature.** The **Agent workspace** is what the support agent would use: detected intent, customer details, procedure checklist, customer claims next to company records, the analysis, and the editable call note.

On windows 900px wide or narrower, the panels stack vertically, with the Agent workspace at the bottom.

## Modes

| Mode | When | What the model step does |
|---|---|---|
| Mock | `ANTHROPIC_API_KEY` empty or missing | Replays `data/llm_responses.json` one turn at a time |
| Live | `ANTHROPIC_API_KEY` set in `.env` | Sends each completed turn (plus recent context) to Claude (`ANTHROPIC_MODEL`, default `claude-sonnet-5-5`) |

Both modes go through the same backend logic, business APIs and event stream. The current mode is shown in the Activity panel. A Live error is shown in red; there is no silent fallback to Mock.

### How to tell whether the model was really called

The same run command works for both modes: the app uses Live if it finds a key and Mock if it does not.

**In the Activity panel.** Every answer adds a `MODEL` line. In Live mode, the model name, time and token count come from the API response itself:

| Mode | Example line |
|---|---|
| Live | `claude-sonnet-5-5 answered: turn 3 (1.2s, 850 tokens)` |
| Mock | `Scripted answer: turn 3 (no API call)` |

The **Live** badge alone is not enough: it only means a key was found, not that the key works.

**In the terminal.** Each real call that gets a response prints a line like this. `200 OK` means the model answered; in Mock mode the line never appears.

```
HTTP Request: POST https://api.anthropic.com/v1/messages "HTTP/1.1 200 OK"
```

| API key | What you see |
|---|---|
| Missing or empty | **Mock** badge, no model call, no error |
| Invalid | **Live** badge and a red `HTTP 401` error |
| Valid, but no credit | **Live** badge and a red error, usually `HTTP 400` |
| Valid, with credit | **Live** badge, `MODEL` lines with a token count, `200 OK` in the terminal |

Restart the server after changing `.env`.

## Project layout

```
app/main.py           FastAPI app, static files
app/calls.py          Call state, ordered turn processing, SSE snapshots, note storage
app/business.py       Read-only business API (customer, subscriptions, invoices, procedure)
app/model_adapter.py  Mock and Live (Anthropic) adapters
static/               Browser UI (playback, activity, agent workspace)
data/                 Supplied fictional records and audio
CONTRACTS.md          Shared API, SSE and snapshot contracts
REPORT.md             Short project report
```

## Useful API calls

```bash
curl localhost:8000/api/customers/100245/invoices
curl localhost:8000/api/customers/100245/invoices/2026-11
curl localhost:8000/api/procedures/unexpected_charge
```
