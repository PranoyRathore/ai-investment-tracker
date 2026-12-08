import { get, post } from "../api.js";
import { docLabel, errorBox, esc, plural, statusBadge, TIME_TYPES, titleCase, TYPE_LABELS } from "../format.js";

const list = document.getElementById("queue-list");
const itemEl = document.getElementById("review-item");
const sourceEl = document.getElementById("review-source");
const kindSelect = document.getElementById("kind");
const tickerSelect = document.getElementById("ticker");
const problemSelect = document.getElementById("problem");
const selectAll = document.getElementById("select-all");
const bulkApprove = document.getElementById("bulk-approve");
const bulkReject = document.getElementById("bulk-reject");
const selectedCount = document.getElementById("selected-count");
const recentList = document.getElementById("recent-list");

const KIND_LABELS = { initiative: "Initiative card", disclosure: "Disclosure", link: "Initiative link", criterion_score: "Criterion score", time_measurement: "Time measurement" };
const TYPES = TYPE_LABELS;
const SCOPES = { ai_specific: "AI-specific", ai_and_digital: "AI and digital", broad_technology: "Broad technology" };
const SCORES = [["0", "0"], ["0.5", "0.5"], ["1", "1"]];
const REASON_LABELS = {
  check_disagrees: "Verification disagrees", check_failed: "Verification failed", not_checked: "Not verified",
  quote_check_failed: "Quote not matched", low_link_confidence: "Low link confidence",
};
const queueTitle = (t) => String(t || "").replace(/\(TEG-(\w)\)/, (m, c) => `(${TIME_TYPES[c] || c})`);
const reasonLabel = (p) => REASON_LABELS[String(p || "").replaceAll(" ", "_")] || titleCase(p);
const DECISION_LABELS = { approved: "Approved", edited: "Edited", rejected: "Rejected", merged: "Merged", unmerged: "Unmerged" };
let items = [];
const selected = new Set();

// --- queue -------------------------------------------------------------------------------

async function loadCompanies() {
  try {
    const companies = await get("/companies");
    tickerSelect.innerHTML += companies.map((c) => `<option value="${esc(c.ticker)}">${esc(c.ticker)} · ${esc(c.name)}</option>`).join("");
  } catch { /* the filter just stays at "All" */ }
}

function fillProblems(problems) {
  const current = problemSelect.value;
  problemSelect.innerHTML = '<option value="">Any</option>' + Object.entries(problems)
    .sort((a, b) => b[1] - a[1])
    .map(([p, n]) => `<option value="${esc(p)}" ${p === current ? "selected" : ""}>${esc(reasonLabel(p))} (${n})</option>`).join("");
}

async function loadQueue(selectKey) {
  try {
    const data = await get("/reviews/queue", { kind: kindSelect.value, ticker: tickerSelect.value, problem: problemSelect.value, limit: 300 });
    items = data.items;
    selected.clear();
    fillProblems(data.problems || {});
    document.getElementById("queue-total").textContent = Object.values(data.counts).reduce((a, b) => a + b, 0);
    list.innerHTML = items.map((it, i) => `<li data-i="${i}">
        <input type="checkbox" class="pick" data-i="${i}" aria-label="Select item">
        <div><div class="kind">${KIND_LABELS[it.kind]} · ${esc(it.ticker)} ${esc(it.fiscal_period || "")}${it.problem ? ` · <span class="reason">${esc(reasonLabel(it.problem))}</span>` : ""}</div>
        ${esc(queueTitle(it.title || it.quote || "").slice(0, 110))}</div></li>`).join("")
      || '<li class="muted">Nothing to review</li>';
    list.querySelectorAll("li[data-i]").forEach((li) => li.addEventListener("click", (e) => {
      if (e.target.classList.contains("pick")) return;
      select(Number(li.dataset.i));
    }));
    list.querySelectorAll(".pick").forEach((cb) => cb.addEventListener("change", () => {
      const it = items[Number(cb.dataset.i)];
      cb.checked ? selected.add(it) : selected.delete(it);
      updateBulk();
    }));
    selectAll.checked = false;
    updateBulk();
    const next = selectKey ? items.findIndex((it) => it.key === selectKey) : 0;
    if (items.length) select(Math.max(0, next));
    else { itemEl.innerHTML = '<p class="muted">Queue is clear</p>'; sourceEl.innerHTML = ""; }
  } catch (e) {
    errorBox(itemEl, e);
  }
}

function updateBulk() {
  selectedCount.textContent = selected.size ? `${selected.size} selected` : "";
  bulkApprove.disabled = bulkReject.disabled = selected.size === 0;
}

selectAll.addEventListener("change", () => {
  list.querySelectorAll(".pick").forEach((cb) => {
    cb.checked = selectAll.checked;
    const it = items[Number(cb.dataset.i)];
    selectAll.checked ? selected.add(it) : selected.delete(it);
  });
  updateBulk();
});

async function bulk(decision) {
  const chosen = [...selected];
  const word = decision === "approved" ? "Approve" : "Reject";
  if (!chosen.length || !confirm(`${word} ${plural(chosen.length, "item")}? Initiative cards include their disclosures.`)) return;
  try {
    await post("/reviews/bulk", { items: chosen.map((it) => ({ target_type: it.kind, target_key: it.key })), decision });
    await Promise.all([loadQueue(), loadRecent()]);
  } catch (e) {
    errorBox(itemEl, e);
  }
}
bulkApprove.addEventListener("click", () => bulk("approved"));
bulkReject.addEventListener("click", () => bulk("rejected"));

// --- one item ----------------------------------------------------------------------------

function field(name, label, value, options) {
  const input = options
    ? `<select name="${name}">${(Array.isArray(options) ? options : Object.entries(options)).map(([v, text]) => `<option value="${esc(v)}" ${v === String(value) ? "selected" : ""}>${esc(text)}</option>`).join("")}</select>`
    : `<input name="${name}" value="${esc(value ?? "")}">`;
  return `<label>${label}</label>${input}`;
}

async function showSource(passageId, quote) {
  if (!passageId) { sourceEl.innerHTML = '<p class="muted">No source passage</p>'; return; }
  try {
    const s = await get(`/passages/${passageId}/source`, { quote });
    const text = s.quote_start != null
      ? `${esc(s.passage_text.slice(0, s.quote_start))}<mark>${esc(s.passage_text.slice(s.quote_start, s.quote_end))}</mark>${esc(s.passage_text.slice(s.quote_end))}`
      : esc(s.passage_text);
    sourceEl.innerHTML = `<h2>Source</h2><p class="small muted">${esc(s.company)} · ${esc(docLabel(s.doc_type))} ${esc(s.fiscal_period)} · ${esc(s.speaker || s.section_title || s.section || "")} · <span class="badge tier">${esc(s.tier)}</span></p>
      <div class="source-context"><div class="target">${text}</div></div>
      <p><a href="${esc(s.link || s.stored_copy)}" target="_blank" rel="noopener">${esc(s.link_label)}</a></p>`;
  } catch (e) {
    errorBox(sourceEl, e);
  }
}

const ACTIONS = `<label class="small muted">Note <input name="note" placeholder="optional"></label>
  <div class="actions"><button type="button" data-d="approved">Approve</button>
  <button type="button" class="secondary" data-d="edited">Save edits</button>
  <button type="button" class="danger" data-d="rejected">Reject</button></div>`;

async function disclosureForm(it) {
  const d = await get(`/disclosures/${it.key}`);
  const copies = (it.title || "").match(/^\((\d+) identical\)/);
  return `<h2>Disclosure</h2><blockquote class="quote">“${esc(d.exact_quote)}”</blockquote>
    ${copies ? `<p class="notice info">This exact text appears ${copies[1]} times for ${esc(d.ticker)}. Your decision applies to every copy.</p>` : ""}
    <div class="edit-grid">${field("disclosure_type", "Type", d.disclosure_type, TYPES)}${field("scope", "Scope", d.scope, SCOPES)}
    ${field("summary", "Summary", d.summary)}${field("initiative_name", "Initiative", d.initiative_name)}
    ${field("amount_text", "Amount as stated", d.amount_text)}${field("amount_value", "Amount value", d.amount_value)}
    ${field("metric_name", "Metric", d.metric_name)}${field("metric_value", "Metric value", d.metric_value)}</div>
    ${d.judge_verdict === "drop" ? `<p class="notice"><strong>Excluded by verification${d.judge_problem ? ` · ${esc(titleCase(d.judge_problem))}` : ""}.</strong> ${esc(d.judge_reason || "")}</p>` : ""}
    <p class="small muted">Confidence ${Math.round((d.confidence ?? 0) * 100)}%</p>${ACTIONS}`;
}

async function criterionForm(it) {
  const s = await get(`/assessments/${it.key}`);
  const check = s.check_verdict === "disagree"
    ? `<p class="notice"><strong>Verification suggests ${s.check_score}</strong> (scored ${s.score}). ${esc(s.check_reason || "")}</p>`
    : s.check_verdict === "agree" ? `<p class="notice good"><strong>Verification agrees.</strong> ${esc(s.check_reason || "")}</p>` : "";
  const quotes = s.evidence.map((e) => `<li>“${esc(e.exact_quote)}”${e.quote_verified ? "" : ' <span class="badge bad">Quote not matched</span>'}</li>`).join("");
  return `<h2>Criterion score</h2><p><strong>${esc(s.dimension)} / ${esc(s.criterion)}</strong> · ${esc(s.ticker)} ${esc(s.fiscal_period)}</p>
    <p>Score given: <strong>${s.score}</strong></p><p class="small">${esc(s.rationale || "")}</p>
    ${quotes ? `<ul class="quotes">${quotes}</ul>` : '<p class="small muted">No supporting quotes</p>'}${check}
    <div class="edit-grid">${field("score", "Score", String(s.check_verdict === "disagree" ? s.check_score : s.score), SCORES)}</div>${ACTIONS}`;
}

async function initiativeForm(it) {
  const ini = await get(`/initiatives/${it.key}`);
  const others = (await get("/initiatives", { ticker: ini.ticker })).filter((o) => o.id !== ini.id);
  const events = ini.events.map((e) => `${statusBadge(e.status)} <span class="small muted">${esc(e.fiscal_period)}</span>`).join(" → ");
  const rows = ini.disclosures.map((d) => `<li>
      <label><input type="checkbox" class="belongs" value="${d.id}" checked></label>
      <div><div class="small muted">${esc(d.fiscal_period || "")} · ${esc(docLabel(d.doc_type))} · ${esc(TYPE_LABELS[d.disclosure_type] || titleCase(d.disclosure_type))}</div>
      <a href="#" class="show-src" data-p="${esc(d.passage_id)}" data-q="${esc(d.exact_quote)}">“${esc(d.exact_quote.slice(0, 180))}${d.exact_quote.length > 180 ? "…" : ""}”</a></div></li>`).join("");
  const merged = ini.merged.map((m) => `<li>${esc(m.name)} <button type="button" class="small-btn secondary unmerge" data-id="${m.id}">Unmerge</button></li>`).join("");
  return `<h2>Initiative card</h2>
    <div class="edit-grid">${field("name", "Name", ini.name)}</div>
    <p class="small">${esc(ini.description || "")}</p>
    ${events ? `<p class="timeline-line">${events}</p>` : ""}
    <h3>Disclosures <span class="small muted">Untick to unlink</span></h3>
    <ul class="card-disclosures">${rows || '<li class="muted">None</li>'}</ul>
    ${merged ? `<h3>Merged into this card</h3><ul class="merged">${merged}</ul>` : ""}
    <div class="merge-row"><label class="small">Same initiative as
      <select id="merge-into"><option value="">choose…</option>${others.map((o) => `<option value="${o.id}">${esc(o.name)}</option>`).join("")}</select></label>
      <button type="button" class="small-btn secondary" id="merge-btn">Merge into it</button></div>
    <label class="small muted">Note <input name="note" placeholder="optional"></label>
    <div class="actions"><button type="button" data-d="approved">Approve initiative</button>
    <button type="button" class="danger" data-d="rejected">Reject initiative</button></div>`;
}

async function select(i) {
  const it = items[i];
  list.querySelectorAll("li").forEach((li) => li.classList.toggle("selected", Number(li.dataset.i) === i));
  itemEl.innerHTML = '<p class="muted">Loading…</p>';
  showSource(it.passage_id, it.kind === "criterion_score" || it.kind === "initiative" ? undefined : it.quote);
  let form;
  try {
    if (it.kind === "disclosure") form = await disclosureForm(it);
    else if (it.kind === "initiative") form = await initiativeForm(it);
    else if (it.kind === "criterion_score") form = await criterionForm(it);
    else if (it.kind === "link") {
      form = `<h2>Initiative link</h2><p>${esc(it.title)}</p><blockquote class="quote">“${esc(it.quote)}”</blockquote>
        <p class="small muted">Confidence ${Math.round(it.priority * 100)}%</p>
        <div class="edit-grid">${field("initiative_id", "Initiative id", it.detail)}</div>${ACTIONS}`;
    } else {
      form = `<h2>Time measurement</h2><p>${esc(queueTitle(it.title))}</p><blockquote class="quote">“${esc(it.quote)}”</blockquote>
        <div class="edit-grid">${field("time_type", "Time type", it.title.match(/TEG-(\w)/)?.[1], TIME_TYPES)}</div>${ACTIONS}`;
    }
  } catch (e) {
    errorBox(itemEl, e);
    return;
  }
  itemEl.innerHTML = `<form id="decision">${form}</form>`;
  itemEl.querySelectorAll("[data-d]").forEach((b) => b.addEventListener("click", () => decide(it, b.dataset.d)));
  itemEl.querySelectorAll(".show-src").forEach((a) => a.addEventListener("click", (e) => { e.preventDefault(); showSource(a.dataset.p, a.dataset.q); }));
  itemEl.querySelectorAll(".unmerge").forEach((b) => b.addEventListener("click", () => send(it, { target_type: "initiative", target_key: b.dataset.id, decision: "unmerged" }, it.key)));
  const mergeBtn = document.getElementById("merge-btn");
  if (mergeBtn) mergeBtn.addEventListener("click", () => {
    const into = document.getElementById("merge-into").value;
    if (!into) return;
    send(it, { target_type: "initiative", target_key: it.key, decision: "merged", edits: { into: Number(into) } });
  });
}

async function send(it, body, stayOn) {
  try {
    await post("/reviews", body);
    const idx = items.indexOf(it);
    await Promise.all([loadQueue(stayOn || items[idx + 1]?.key), loadRecent()]);
  } catch (e) {
    errorBox(itemEl, e);
  }
}

function decide(it, decision) {
  const form = document.getElementById("decision");
  const fd = new FormData(form);
  const note = fd.get("note") || null;
  if (it.kind === "initiative") {
    const ids = [...form.querySelectorAll(".belongs")].filter((c) => c.checked).map((c) => Number(c.value));
    const name = fd.get("name");
    const renamed = decision === "approved" && name && name !== form.querySelector('[name="name"]').defaultValue;
    send(it, { target_type: "initiative", target_key: it.key, decision: renamed ? "edited" : decision,
               edits: { disclosure_ids: ids, ...(renamed ? { name } : {}) }, note });
    return;
  }
  const edits = {};
  for (const [k, v] of fd.entries()) {
    if (k === "note" || v === "") continue;
    edits[k] = ["amount_value", "metric_value", "score"].includes(k) ? Number(v) : v;
  }
  send(it, { target_type: it.kind, target_key: it.key, decision, edits: decision === "edited" ? edits : {}, note });
}

// --- recent decisions and undo -------------------------------------------------------------

async function loadRecent() {
  try {
    const rows = await get("/reviews/recent", { limit: 15 });
    recentList.innerHTML = rows.map((r) => `<tr class="${r.undone_at ? "undone" : ""}">
        <td class="small muted">${esc(new Date(r.created_at).toLocaleString())}</td>
        <td>${esc(KIND_LABELS[r.target_type] || r.target_type)} · ${esc(r.ticker || "")} <span class="small">${esc((r.label || "").slice(0, 80))}</span></td>
        <td>${esc(DECISION_LABELS[r.decision] || titleCase(r.decision))}</td>
        <td class="small">${r.follow_ons ? `${r.follow_ons} more` : ""}</td>
        <td>${r.undone_at ? '<span class="small muted">Undone</span>' : `<button type="button" class="small-btn secondary undo" data-id="${r.id}">Undo</button>`}</td></tr>`).join("")
      || '<tr><td colspan="5" class="muted">No decisions</td></tr>';
    recentList.querySelectorAll(".undo").forEach((b) => b.addEventListener("click", async () => {
      try {
        await post(`/reviews/${b.dataset.id}/undo`, {});
        await Promise.all([loadQueue(), loadRecent()]);
      } catch (e) {
        alert(e.message || e);
      }
    }));
  } catch (e) {
    recentList.innerHTML = `<tr><td colspan="5">${esc(e.message || e)}</td></tr>`;
  }
}

[kindSelect, tickerSelect, problemSelect].forEach((s) => s.addEventListener("change", () => loadQueue()));
loadCompanies();
loadQueue();
loadRecent();
