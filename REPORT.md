# ScopePilot | Short report

## The agent's problem
During a billing call the agent must listen, find the customer's records, open the right procedure, compare invoices and then write a CRM note. For an "unexpected charge" call this means several systems and manual arithmetic while the customer waits. ScopePilot follows the call turn by turn and puts the procedure, the relevant records and a record-backed explanation in front of the agent, then drafts the note for the agent to edit and save.

## What was built
- **FastAPI backend** with in-memory call state, one SSE stream per call, ordered per-call turn queue (duplicates ignored), and local note storage (`notes/<call_id>.json`).
- **Read-only business API** over the supplied fictional records (customer, subscriptions, invoice totals, itemized invoice, procedure + document). The backend calls these routes over HTTP (httpx with ASGI transport) rather than reading files directly.
- **Model adapter** with two implementations behind one interface: Mock replays `data/llm_responses.json` per turn; Live sends the completed turn, the last 6 turns and the known facts to Claude and gets a structured result (intent, newly reported facts, optional `get_invoice_details(month)` request).
- **Browser UI**: scripted call playback (upper left), activity log with Live/Mock badge (lower left), agent workspace (right): intent, customer card with copy buttons, procedure checklist with next missing step and procedure link, customer claims marked "Needs verification" next to company records, invoice totals vs itemized details, the computed difference and its sources, and the editable note.

## AI tools and prompt iterations
- Built with Claude Code. Shared contracts (`CONTRACTS.md`) were written first, then three agents worked in parallel on backend, model adapter and UI, followed by integration and acceptance checks.
- Live prompt: billing-support copilot, allowed intents only (greeting → `unknown`), call date given so "November" resolves to `2026-11`, return only newly reported facts, request invoice details once when the month first becomes known. First design used forced tool use; switched to structured JSON output because forced tool choice is not supported on the chosen model. Output is validated and normalized (month format, numeric amounts, out-of-scope intent → `unknown`).

## Key decisions
- The server owns identity: the call is bound to account 100245 on creation; the browser never sends a customer id.
- The explanation is computed from records (missing credit line in the selected month vs the previous month, matched to the promotion end date), not hard-coded.
- The model never sees future turns, the scripted answers or the known explanation.
- Live errors are shown in red; no silent fallback to Mock.
- The note is saved only when the agent clicks Save; success is shown only after the server stores it.

## Actual vs simulated
| Real | Simulated |
|---|---|
| FastAPI backend, HTTP routes, SSE stream, browser UI | Telephony / VoIP: pre-recorded WAV clips are played |
| Business API calls and tool validation | Speech recognition and speaker labels: scripted transcript |
| Live Claude calls (when a key is set) | Mock model output when no key |
| Note saved to a local file through an API | CRM (local JSON file) |

## Test results
- **Mock mode, full browser run (headless Chrome)**: opening turn stays `unknown`; intent `unexpected_charge` after turn 2; customer, subscriptions, totals and procedure fetched once; month 2026-11, ₪149 and ₪120 after turn 4 with one `get_invoice_details(2026-11)` call; difference ₪29 explained by the Internet Security credit ending 2026-10-31; draft appears after the last turn; an edited note was saved and the file content matched the edit exactly.
- **Restart**: clears all panels and starts a fresh call with a new id; no stale data.
- **Backend script test**: duplicate turns rejected, second call starts clean, business routes return 400/404 as expected.
- **Live mode**: verified only that a bad key produces a visible error (HTTP 401) with no fallback. **The live path with a valid key was not tested** (no key available).

## Real-time integration (production direction)
Replace playback with a telephony media stream (e.g. SIP/PBX fork) into streaming ASR with diarization; post each finalized utterance to the same `/turns` endpoint. Replace the JSON-backed business routes with adapters to billing and CRM systems, and the note save with a CRM API write.

## Scaling
Move call state from memory to Redis (or similar) so any instance can serve a call's SSE stream; use a pub/sub channel per call. Model calls are per turn and independent across calls, so they scale horizontally; add per-tenant rate limits and timeouts.

## Risks
- Model mis-extraction of amounts or months: mitigated by "Needs verification" labels and record-based analysis, but the agent still verifies.
- Latency of model calls during fast conversations.
- Exposure of personal data to a third-party model: needs data-processing agreements, redaction and logging policy.
- Over-trust in drafted notes: the agent must review before saving.

## Next improvements
- Test and tune the Live path with a real key; add an evaluation set of calls with expected facts and tool arguments.
- More intents and procedures; disputed / unexplained differences → billing review flow.
- Authentication, audit trail and real CRM integration.

## Measuring impact (proposal, not measured)
Run a pilot comparing assisted calls with comparable unassisted calls on average handle time, repeat contacts within 7–30 days for the same issue, and note quality. No business impact has been measured in this prototype.
