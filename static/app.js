"use strict";

// ---------- helpers ----------
const $ = (id) => document.getElementById(id);

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [k, v] of Object.entries(attrs)) {
      if (v === null || v === undefined || v === false) continue;
      if (k === "class") node.className = v;
      else if (k === "text") node.textContent = v;
      else node.setAttribute(k, v === true ? "" : v);
    }
  }
  for (const c of children) {
    if (c === null || c === undefined || c === false) continue;
    node.append(c instanceof Node ? c : document.createTextNode(String(c)));
  }
  return node;
}

const money = (n) => {
  if (n === null || n === undefined || n === "") return "–";
  const num = Number(n);
  if (Number.isNaN(num)) return String(n);
  const sign = num < 0 ? "-" : "";
  return sign + "₪" + Math.abs(num).toLocaleString("en-US", { maximumFractionDigits: 2 });
};

const mmss = (ms) => {
  const s = Math.max(0, Math.floor(ms / 1000));
  return String(Math.floor(s / 60)).padStart(2, "0") + ":" + String(s % 60).padStart(2, "0");
};

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function postJSON(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`${url} → HTTP ${res.status}`);
  return res.json();
}

async function copyText(text, btn) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    const ta = el("textarea", { "aria-hidden": "true" });
    ta.value = text;
    document.body.append(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
  }
  if (btn) {
    const old = btn.textContent;
    btn.textContent = "Copied ✓";
    setTimeout(() => (btn.textContent = old), 1200);
  }
}

function copyButton(label, text) {
  const b = el("button", { type: "button", class: "small", "aria-label": label, text: "Copy" });
  b.addEventListener("click", () => copyText(text, b));
  return b;
}

// ---------- state ----------
const state = {
  gen: 0,            // incremented on every restart; stale async work checks it
  callId: null,
  es: null,
  audio: null,
  stopAudio: null,   // resolves the currently playing clip promise
  noteDirty: false,
  draftLoaded: false,
  lastSnapshot: null,
  paused: false,
  pausedAt: 0,
  pausedTotal: 0,    // ms spent paused, excluded from elapsed time
};

// Sleep that does not advance while the demo is paused.
async function pausableSleep(ms, gen) {
  let left = ms;
  while (left > 0) {
    if (gen !== state.gen) return;
    await sleep(100);
    if (!state.paused) left -= 100;
  }
}

async function waitWhilePaused(gen) {
  while (state.paused && gen === state.gen) await sleep(100);
}

// ---------- playback (owner B) ----------
function playClip(url, gen) {
  return new Promise((resolve) => {
    if (gen !== state.gen) return resolve(false);
    const a = new Audio(url);
    state.audio = a;
    let done = false;
    const finish = (ok) => {
      if (done) return;
      done = true;
      state.stopAudio = null;
      resolve(ok);
    };
    state.stopAudio = () => finish(false);
    a.addEventListener("ended", () => finish(true));
    a.addEventListener("error", () => {
      addLocalLog("error", `Audio failed to load: ${url}`);
      finish(true); // still reveal the turn so the call can continue
    });
    a.play().catch((e) => {
      // Pause/Stop interrupted the start of the clip: not a failure. Resume plays it again.
      if (e.name === "AbortError") return;
      addLocalLog("error", `Audio playback blocked: ${e.message}`);
      finish(true);
    });
  });
}

function stopPlayback() {
  if (state.audio) {
    state.audio.pause();
    state.audio.removeAttribute("src");
    state.audio = null;
  }
  if (state.stopAudio) state.stopAudio();
  if (state.es) {
    state.es.close();
    state.es = null;
  }
}

function speakerLabel(speaker, agentName) {
  return speaker === "agent" ? `Agent ${agentName || "Sarah"}` : "Customer";
}

function appendTranscript(turn, elapsedMs, agentName) {
  const list = $("transcript");
  const li = el(
    "li",
    { class: "turn " + (turn.speaker === "agent" ? "agent" : "customer") },
    el("div", { class: "turn-meta" },
      el("span", { class: "speaker", text: speakerLabel(turn.speaker, agentName) }),
      el("time", { class: "elapsed", text: mmss(elapsedMs) })),
    el("p", { class: "turn-text", text: turn.text })
  );
  list.append(li);
  list.scrollTop = list.scrollHeight;
}

async function runCall() {
  const gen = ++state.gen;
  setPaused(false);
  state.pausedTotal = 0;
  resetUI();
  setStatus("Starting…");
  let data;
  try {
    data = await postJSON("/api/calls");
  } catch (e) {
    showError(`Could not start call: ${e.message}`);
    setStatus("Error");
    return;
  }
  if (gen !== state.gen) return;
  state.callId = data.call_id;
  setMode(data.mode);
  const conv = data.conversation;

  // Open the event stream BEFORE playback starts.
  await openStream(data.call_id, gen);
  if (gen !== state.gen) return;

  setStatus("Playing");
  const gapMs = (Number(conv.gap_between_speakers_seconds) || 0) * 1000;
  const startedAt = performance.now();
  let prevSpeaker = null;
  for (const turn of conv.turns) {
    if (gen !== state.gen) return;
    if (prevSpeaker !== null && turn.speaker !== prevSpeaker && gapMs > 0) {
      await pausableSleep(gapMs, gen);
      if (gen !== state.gen) return;
    }
    await waitWhilePaused(gen);
    const played = await playClip(turn.audio_url, gen);
    if (!played || gen !== state.gen) return;
    appendTranscript(turn, performance.now() - startedAt - state.pausedTotal, conv.agent);
    // Fire-and-forget: never block playback on model results.
    postJSON(`/api/calls/${data.call_id}/turns`, { turn_id: turn.turn_id }).catch((e) =>
      addLocalLog("error", `Turn ${turn.turn_id} not sent: ${e.message}`)
    );
    prevSpeaker = turn.speaker;
  }
  if (gen !== state.gen) return;
  setStatus("Call ended – drafting note…");
  try {
    await postJSON(`/api/calls/${data.call_id}/end`);
  } catch (e) {
    if (gen === state.gen) showError(`End call failed: ${e.message}`);
  }
}

function openStream(callId, gen) {
  return new Promise((resolve) => {
    const es = new EventSource(`/api/calls/${callId}/events`);
    state.es = es;
    let opened = false;
    const ready = () => {
      if (!opened) {
        opened = true;
        resolve();
      }
    };
    es.addEventListener("open", ready);
    es.addEventListener("snapshot", (ev) => {
      ready();
      if (gen !== state.gen) return;
      let snap;
      try {
        snap = JSON.parse(ev.data);
      } catch {
        return;
      }
      if (snap.call_id && snap.call_id !== state.callId) return; // stale
      render(snap);
    });
    es.addEventListener("error", () => {
      ready(); // don't block playback forever
    });
    setTimeout(ready, 3000);
  });
}

// ---------- UI reset / status ----------
function setStatus(t) {
  $("call-status").textContent = t;
}

function setMode(mode) {
  const b = $("mode-badge");
  const m = mode === "live" ? "live" : mode === "mock" ? "mock" : null;
  b.className = "badge " + (m ? "mode-" + m : "mode-none");
  b.textContent = m ? (m === "live" ? "Live" : "Mock") : "Mode: –";
}

function showError(msg) {
  const b = $("error-banner");
  if (msg) {
    b.textContent = msg;
    b.hidden = false;
  } else {
    b.textContent = "";
    b.hidden = true;
  }
}

const localLog = [];
function addLocalLog(kind, message) {
  const now = new Date();
  localLog.push({ ts: now.toTimeString().slice(0, 8), kind, message, local: true });
  renderLog(state.lastSnapshot ? state.lastSnapshot.log : []);
}

function resetUI() {
  state.callId = null;
  state.noteDirty = false;
  state.draftLoaded = false;
  state.lastSnapshot = null;
  localLog.length = 0;
  $("transcript").replaceChildren();
  $("log").replaceChildren();
  showError(null);
  setMode(null);
  setStatus("Idle");
  const note = $("note");
  note.value = "";
  note.disabled = true;
  $("btn-save").disabled = true;
  $("save-status").textContent = "";
  render(emptySnapshot());
}

function emptySnapshot() {
  return {
    intent: "unknown", customer: null, subscriptions: null, invoice_totals: null,
    invoice_details: null, procedure: null, next_missing: null, claims: {},
    analysis: null, draft: null, saved: null, error: null, log: [],
  };
}

// ---------- rendering (owner E) ----------
function render(s) {
  state.lastSnapshot = s;
  if (s.mode) setMode(s.mode);
  showError(s.error || null);
  renderIntent(s.intent);
  renderCustomer(s.customer);
  renderChecklist(s.procedure, s.next_missing);
  renderClaims(s.claims || {}, s.acknowledged_explanation);
  renderRecords(s);
  renderAnalysis(s.analysis);
  renderNote(s);
  renderLog(s.log || []);
  if (s.status === "ready" && state.callId) setStatus("Call ended – review the note");
  if (s.status === "saved") setStatus("Note saved");
}

function renderIntent(intent) {
  const b = $("intent");
  const known = intent && intent !== "unknown";
  b.className = "badge " + (known ? "intent-known" : "intent-unknown");
  b.textContent = "Intent: " + (known ? intent.replace(/_/g, " ") : "unknown");
}

function renderCustomer(c) {
  const body = $("customer-body");
  if (!c) {
    body.className = "muted";
    body.textContent = "Waiting for customer record…";
    return;
  }
  body.className = "";
  const status = c.account_status || "–";
  body.replaceChildren(
    el("dl", { class: "kv" },
      el("dt", { text: "Name" }),
      el("dd", null, el("span", { text: c.name || "–" }), " ", c.name ? copyButton("Copy customer name", c.name) : null),
      el("dt", { text: "Customer ID" }),
      el("dd", null, el("code", { text: c.customer_id || "–" }), " ",
        c.customer_id ? copyButton("Copy customer ID", c.customer_id) : null),
      el("dt", { text: "Status" }),
      el("dd", null, el("span", { class: "pill status-" + status, text: status })))
  );
}

function renderChecklist(proc, nextMissing) {
  const ul = $("checklist");
  const link = $("procedure-link");
  if (!proc || !Array.isArray(proc.checklist)) {
    ul.replaceChildren(el("li", { class: "muted", text: "Not loaded yet" }));
    link.replaceChildren();
  } else {
    ul.replaceChildren(
      ...proc.checklist.map((item) =>
        el("li", { class: item.done ? "done" : "" },
          el("span", { class: "tick", "aria-hidden": "true", text: item.done ? "✓" : "○" }),
          el("span", { class: "sr-only", text: item.done ? "Done: " : "Pending: " }),
          item.text)
      )
    );
    if (proc.document_url) {
      link.replaceChildren(
        el("a", { href: proc.document_url, target: "_blank", rel: "noopener noreferrer" },
          "Open unexpected charge procedure", el("span", { class: "sr-only", text: " (opens in new tab)" }), " ↗")
      );
    }
  }
  const nm = $("next-missing");
  if (nextMissing) {
    nm.replaceChildren(el("strong", { text: "Next: " }), nextMissing);
  } else if (proc) {
    nm.replaceChildren(el("strong", { text: "All checklist items complete" }));
  } else {
    nm.replaceChildren();
  }
}

const CLAIM_LABELS = { month: "Month", charged: "Charged amount", usual: "Usual amount" };

function renderClaims(claims, ack) {
  const box = $("claims");
  const keys = Object.keys(claims || {});
  if (!keys.length) {
    box.className = "muted";
    box.textContent = "No claims yet";
    return;
  }
  box.className = "";
  const order = ["month", "charged", "usual", ...keys.filter((k) => !CLAIM_LABELS[k])];
  const rows = order
    .filter((k) => claims[k])
    .map((k) => {
      const c = claims[k];
      const val = k === "charged" || k === "usual" ? money(c.value) : String(c.value);
      return el("li", { class: "claim" },
        el("span", { class: "claim-label", text: CLAIM_LABELS[k] || k }),
        el("span", { class: "claim-value", text: val }),
        el("span", { class: "tag warn", text: c.status || "Needs verification" }));
    });
  const nodes = [el("ul", { class: "claims" }, ...rows)];
  if (ack) nodes.push(el("p", { class: "ack", text: "✓ Customer acknowledged the explanation" }));
  box.replaceChildren(...nodes);
}

function renderRecords(s) {
  const box = $("records");
  const parts = [];
  const subsById = {};

  if (Array.isArray(s.subscriptions) && s.subscriptions.length) {
    s.subscriptions.forEach((x) => (subsById[x.id] = x.name));
    parts.push(el("h4", { text: "Subscriptions" }));
    parts.push(el("table", { class: "tbl" },
      el("thead", null, el("tr", null,
        el("th", { scope: "col", text: "Service" }),
        el("th", { scope: "col", class: "num", text: "Monthly fee" }),
        el("th", { scope: "col", text: "Promotion" }))),
      el("tbody", null, ...s.subscriptions.map((x) =>
        el("tr", null,
          el("td", { text: x.name || x.id }),
          el("td", { class: "num", text: money(x.monthly_fee) }),
          el("td", { text: x.promotion
            ? `−${money(x.promotion.monthly_discount)}/mo, ends ${x.promotion.end}`
            : "—" }))))));
  }

  if (Array.isArray(s.invoice_totals) && s.invoice_totals.length) {
    parts.push(el("h4", { text: "Invoice totals (per month)" }));
    parts.push(el("table", { class: "tbl" },
      el("thead", null, el("tr", null,
        el("th", { scope: "col", text: "Month" }),
        el("th", { scope: "col", class: "num", text: "Total" }))),
      el("tbody", null, ...s.invoice_totals.map((r) =>
        el("tr", { class: s.invoice_details && s.invoice_details.month === r.month ? "hl" : "" },
          el("td", { text: r.month }),
          el("td", { class: "num", text: money(r.total) }))))));
  }

  const d = s.invoice_details;
  if (d && Array.isArray(d.items)) {
    parts.push(el("h4", { text: `Itemized details – ${d.month}` }));
    parts.push(el("table", { class: "tbl" },
      el("thead", null, el("tr", null,
        el("th", { scope: "col", text: "Item" }),
        el("th", { scope: "col", class: "num", text: "Amount" }))),
      el("tbody", null, ...d.items.map((it) =>
        el("tr", null,
          el("td", { text: (subsById[it.service] || it.service) + (it.description ? ` – ${it.description}` : "") }),
          el("td", { class: "num" + (Number(it.amount) < 0 ? " neg" : ""), text: money(it.amount) })))),
      el("tfoot", null, el("tr", null,
        el("th", { scope: "row", text: "Invoice total" }),
        el("td", { class: "num", text: money(d.total) })))));
  }

  if (!parts.length) {
    box.className = "muted";
    box.textContent = "No records fetched yet";
  } else {
    box.className = "";
    box.replaceChildren(...parts);
  }
}

function analysisText(a) {
  return `Difference ${money(a.difference)} (${a.month}: ${money(a.current_total)} vs ${a.previous_month}: ${money(a.previous_total)}). ` +
    `${a.explanation || ""}` + (a.sources && a.sources.length ? ` Sources: ${a.sources.join("; ")}` : "");
}

function renderAnalysis(a) {
  const card = $("analysis-card");
  if (!a) {
    card.hidden = true;
    $("analysis").replaceChildren();
    return;
  }
  card.hidden = false;
  $("analysis").replaceChildren(
    el("p", { class: "diff" }, "Difference ", el("strong", { text: money(a.difference) })),
    el("p", { class: "muted", text: `${a.month}: ${money(a.current_total)} vs ${a.previous_month}: ${money(a.previous_total)}` }),
    el("p", { text: a.explanation || "" }),
    a.sources && a.sources.length
      ? el("div", { class: "sources" }, el("span", { class: "muted", text: "Sources:" }),
          el("ul", null, ...a.sources.map((src) => el("li", { text: src }))))
      : null
  );
}

function renderNote(s) {
  const note = $("note");
  const btn = $("btn-save");
  if (typeof s.draft === "string" && s.draft.length && !state.noteDirty) {
    if (note.value !== s.draft) note.value = s.draft;
    state.draftLoaded = true;
  }
  note.disabled = !state.draftLoaded;
  note.placeholder = state.draftLoaded ? "" : "Draft appears when the call ends";
  btn.disabled = !state.draftLoaded;
}

function renderLog(serverLog) {
  const ul = $("log");
  const entries = [...serverLog, ...localLog];
  ul.replaceChildren(
    ...entries.map((e) =>
      el("li", { class: "log-row" + (e.kind === "error" ? " log-error" : "") },
        el("time", { class: "log-ts", text: e.ts || "" }),
        el("span", { class: "tag kind-" + (e.kind || "info"), text: e.kind || "info" }),
        el("span", { class: "log-msg", text: e.message || "" })))
  );
  ul.scrollTop = ul.scrollHeight;
}

// ---------- events ----------
$("btn-start").addEventListener("click", () => {
  $("btn-start").disabled = true;
  $("btn-restart").disabled = false;
  $("btn-stop").disabled = false;
  $("btn-pause").disabled = false;
  runCall();
});

$("btn-restart").addEventListener("click", () => {
  stopPlayback();
  $("btn-stop").disabled = false;
  $("btn-pause").disabled = false;
  runCall();
});

function setPaused(p) {
  if (p === state.paused) return;
  state.paused = p;
  if (p) {
    state.pausedAt = performance.now();
    if (state.audio) state.audio.pause();
  } else {
    state.pausedTotal += performance.now() - state.pausedAt;
    if (state.audio && !state.audio.ended) state.audio.play().catch(() => {});
  }
  const btn = $("btn-pause");
  btn.textContent = p ? "▶ Resume" : "❚❚ Pause";
  btn.setAttribute("aria-pressed", String(p));
}

$("btn-pause").addEventListener("click", () => {
  setPaused(!state.paused);
  setStatus(state.paused ? "Paused" : "Playing");
});

$("btn-stop").addEventListener("click", () => {
  setPaused(false);
  $("btn-pause").disabled = true;
  state.gen++;            // cancels pending playback and stream handlers
  stopPlayback();
  $("btn-stop").disabled = true;
  $("btn-start").disabled = false;
  setStatus("Stopped");
  addLocalLog("error", "Demo stopped by agent");
});

$("note").addEventListener("input", () => {
  state.noteDirty = true;
  $("save-status").textContent = "";
});

$("btn-save").addEventListener("click", async () => {
  const callId = state.callId;
  if (!callId) return;
  const btn = $("btn-save");
  const status = $("save-status");
  btn.disabled = true;
  status.className = "";
  status.textContent = "Saving…";
  try {
    const res = await postJSON(`/api/calls/${callId}/note`, { text: $("note").value });
    if (callId !== state.callId) return;
    if (!res || res.saved !== true) throw new Error("server did not confirm save");
    const at = res.saved_at ? new Date(res.saved_at) : new Date();
    const when = Number.isNaN(at.getTime()) ? String(res.saved_at) : at.toLocaleTimeString();
    status.className = "ok";
    status.textContent = `Saved ✓ at ${when}`;
  } catch (e) {
    status.className = "err";
    status.textContent = `Save failed: ${e.message}`;
  } finally {
    btn.disabled = !state.draftLoaded;
  }
});

$("copy-analysis").addEventListener("click", (ev) => {
  const a = state.lastSnapshot && state.lastSnapshot.analysis;
  if (a) copyText(analysisText(a), ev.currentTarget);
});

resetUI();
