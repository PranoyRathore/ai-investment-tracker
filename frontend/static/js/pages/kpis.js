import { get } from "../api.js";
import { renderBars } from "../components/bars.js";
import { docLabel, errorBox, esc, number, reviewBadge, setParams, TIME_TYPES, titleCase } from "../format.js";

const select = document.getElementById("kpi-select");
const main = document.getElementById("kpi-main");
const lineageEl = document.getElementById("lineage");
const params = new URLSearchParams(location.search);
const timeType = (code) => TIME_TYPES[String(code || "").slice(-1)] || code || "";
const reasonLabel = (reason) => (!reason || /^ND\b/.test(reason) ? "No data" : reason);
let definitions = [];

function definitionCard(def) {
  const rows = [
    ["Question", def.question], ["Method", titleCase(def.method)], ["Evidence tier", titleCase(def.evidence_tier)],
  ];
  let extra = "";
  if (def.method === "rubric") {
    extra = `<h3>Dimensions and weights</h3><table class="dim-table"><tbody>${Object.entries(def.dimensions).map(([k, d]) =>
      `<tr><td>${esc(d.name || k)}</td><td class="num">${Math.round(d.weight * 100)}%</td><td class="small muted">${Object.keys(d.criteria).length} criteria</td></tr>`).join("")}</tbody></table>
      <p class="small muted">Each criterion scores 0, 0.5 or 1 from public evidence. A dimension is its total out of 5 × 20; the score is the weighted sum.</p>`;
  } else if (def.method === "measurement") {
    extra = `<p class="small">(Before − After) ÷ Before × 100, or the published percentage reduction</p>
      <h3>Time types</h3><ul class="small">${Object.entries(def.time_types || TIME_TYPES).map(([, v]) => `<li>${esc(v)}</li>`).join("")}</ul>
      <h3>Evidence grades</h3><ul class="small">${Object.entries(def.evidence_grade || {}).map(([k, v]) => `<li><span class="badge grade-${k}">${k}</span> ${esc(v)}</li>`).join("")}</ul>`;
  }
  return `<div class="def-card"><h2>${esc(def.name)}</h2><dl>${rows.map(([k, v]) => `<dt>${k}</dt><dd>${esc(v)}</dd>`).join("")}</dl>${extra}
    <p class="notice">${esc(def.caveats || "")}</p></div>`;
}

function latestByCompany(values) {
  const out = new Map();
  values.filter((v) => v.status === "computed").forEach((v) => {
    const cur = out.get(v.ticker);
    if (!cur || v.fiscal_period > cur.fiscal_period) out.set(v.ticker, v);
  });
  return [...out.values()].sort((a, b) => b.value - a.value);
}

function renderRubric(def, values) {
  const latest = latestByCompany(values);
  const notComputable = values.filter((v) => v.status !== "computed");
  main.innerHTML = `<h2>${esc(def.name)} by company <span class="small muted">(latest fiscal year assessed)</span></h2>
    <div id="bars"></div>
    ${notComputable.length ? `<p class="small muted">Not computable: ${notComputable.map((v) => `${esc(v.ticker)} (${esc(reasonLabel(v.reason))})`).join("; ")}</p>` : ""}
    <h3>Trend</h3><div id="trend"></div>`;
  renderBars(document.getElementById("bars"), latest.map((v) => ({
    label: `${v.company} ${v.fiscal_period}`, value: v.value, display: number(v.value), id: v.id,
    tip: `${v.details.zero_for_lack_of_evidence} of 30 criteria scored 0 for lack of evidence; ${v.details.unreviewed} not reviewed`,
  })), { onClick: (it) => showLineage(it.id) });
  const byCompany = {};
  values.filter((v) => v.status === "computed").forEach((v) => { (byCompany[v.ticker] ||= []).push(v); });
  document.getElementById("trend").innerHTML = Object.entries(byCompany).map(([t, vs]) =>
    `<div class="small"><strong>${esc(t)}</strong>: ${vs.sort((a, b) => a.fiscal_period.localeCompare(b.fiscal_period)).map((v) =>
      `<a href="#" data-value="${v.id}">${esc(v.fiscal_period)} ${number(v.value)}</a>`).join(" → ")}</div>`).join("") || '<p class="empty">One year per company so far.</p>';
  document.querySelectorAll("#trend [data-value]").forEach((a) => a.addEventListener("click", (e) => { e.preventDefault(); showLineage(a.dataset.value); }));
}

function renderMeasurement(def, values) {
  const computed = values.filter((v) => v.status === "computed");
  const nd = values.filter((v) => v.status !== "computed");
  main.innerHTML = `<h2>${esc(def.name)} by workflow</h2>
    ${computed.length ? `<table><thead><tr><th>Company</th><th>Workflow</th><th>Time type</th><th class="num">Time Efficiency Gain</th><th>Grade</th><th>Sources</th></tr></thead><tbody>${computed.map((v) => `
      <tr class="clickable" data-value="${v.id}"><td>${esc(v.ticker)}</td><td>${esc(v.workflow)}</td>
      <td><span class="badge">${esc(timeType(v.label))}</span></td>
      <td class="num teg-value">${esc(v.details.display)}</td><td><span class="badge grade-${esc(v.evidence_grade)}">${esc(v.evidence_grade)}</span></td>
      <td class="small">${v.details.sources.length === 1 ? "1 document" : `${v.details.sources.length} documents`}${v.details.unreviewed ? ` · ${reviewBadge("unreviewed")}` : ""}</td></tr>`).join("")}</tbody></table>`
      : '<p class="empty">No published time results</p>'}
    ${nd.length ? `<p class="small muted">No data: ${nd.map((v) => esc(v.ticker)).join(", ")}</p>` : ""}
    <p class="small muted">Per workflow, as published. Not averaged.</p>`;
  main.querySelectorAll("[data-value]").forEach((tr) => tr.addEventListener("click", () => showLineage(tr.dataset.value)));
}

function quoteBlock(passageId, quote, verified = true) {
  return `<blockquote class="quote quote-link small" data-passage="${esc(passageId)}" data-quote="${esc(quote)}">“${esc(quote)}”${verified ? "" : ' <span class="badge unreviewed">Quote not matched</span>'}</blockquote>`;
}

async function showLineage(valueId) {
  lineageEl.hidden = false;
  lineageEl.innerHTML = '<p class="muted">Loading…</p>';
  setParams({ kpi: select.value, value: valueId });
  try {
    const l = await get(`/kpi-values/${valueId}/lineage`);
    const v = l.value;
    let body = "";
    if (l.definition.method === "rubric") {
      const dims = v.details.dimensions || {};
      const byDim = {};
      l.criterion_scores.forEach((s) => { (byDim[s.dimension] ||= []).push(s); });
      body = Object.entries(l.definition.dimensions).map(([dk, d]) => `
        <h3>${esc(d.name || dk)} — ${number(dims[dk])} <span class="small muted">(weight ${Math.round((v.details.weights?.[dk] ?? d.weight) * 100)}%)</span></h3>
        ${(byDim[dk] || []).map((s) => {
          const eff = v.details.criteria?.[s.criterion];
          return `<div class="criterion"><span class="score">${eff ? eff.score : s.score}</span> · ${esc(l.criteria[s.criterion]?.question || s.criterion)}
            ${reviewBadge(s.review_status)} ${eff?.note ? `<span class="badge">${esc(eff.note)}</span>` : ""}
            <div class="small muted">${esc(s.rationale || "")}</div>
            ${(s.evidence || []).map((e) => quoteBlock(e.passage_id, e.exact_quote, e.quote_verified)).join("")}</div>`;
        }).join("")}`).join("");
      body = `<p class="small muted">${v.details.zero_for_lack_of_evidence} criteria scored 0 for lack of evidence. Documents collected: ${Object.entries(v.details.document_kinds || {}).map(([k, n]) => `${esc(docLabel(k))} ${n}`).join(", ")}. A low score may reflect missing documents, not a missing capability.</p>` + body;
    } else if (l.definition.method === "measurement") {
      body = l.time_measurements.map((m) => `<div class="criterion">
        <strong>${esc(m.workflow)}</strong> <span class="badge">${esc(timeType(m.time_type))}</span> ${reviewBadge(m.review_status)}
        <div class="small">Before: ${m.before_value ?? (m.before_low != null ? `${m.before_low}–${m.before_high}` : "—")} ${esc(m.before_unit || "")} ·
          After: ${m.after_value ?? (m.after_low != null ? `${m.after_low}–${m.after_high}` : "—")} ${esc(m.after_unit || "")} ·
          Published reduction: ${m.reduction_value != null ? `${m.reduction_value}% (${esc(m.reduction_bound || "exact")})` : "—"}</div>
        ${quoteBlock(m.passage_id, m.exact_quote, m.quote_verified)}</div>`).join("");
    }
    const headline = v.status === "computed" ? (v.details.display || number(v.value)) : `Not computable: ${esc(reasonLabel(v.reason))}`;
    lineageEl.innerHTML = `<h2>Inputs behind ${esc(v.company)} ${esc(v.fiscal_period || v.workflow)}: ${headline}</h2>${body || '<p class="empty">No inputs recorded.</p>'}`;
    lineageEl.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (e) {
    errorBox(lineageEl, e);
  }
}

function coverageGrid(data) {
  const defs = data.definitions;
  return `<table class="coverage"><thead><tr><th>Company</th>${defs.map((d) => `<th>${esc(d.name)}</th>`).join("")}</tr></thead><tbody>${data.coverage.map((row) => `
    <tr><td><a href="/company/${esc(row.ticker)}">${esc(row.name)}</a></td>${defs.map((d) => {
      const c = row.kpis[d.id];
      const text = c.status === "computed" ? `✓ ${c.count === 1 ? "1 value" : `${c.count} values`}` : c.status === "not_run" ? "Not assessed" : esc(reasonLabel(c.reason));
      return `<td class="${c.status} small">${text}</td>`;
    }).join("")}</tr>`).join("")}</tbody></table>`;
}

async function showKpi(kpiId) {
  setParams({ kpi: kpiId });
  lineageEl.hidden = true;
  const def = definitions.find((d) => d.id === kpiId);
  document.getElementById("definition-card").innerHTML = definitionCard(def);
  try {
    const detail = await get(`/kpis/${kpiId}`);
    if (def.method === "rubric") renderRubric(def, detail.values);
    else renderMeasurement(def, detail.values);
  } catch (e) {
    errorBox(main, e);
  }
}

async function init() {
  try {
    const data = await get("/kpis");
    definitions = data.definitions;
    definitions.forEach((d) => select.add(new Option(d.name, d.id)));
    select.value = params.get("kpi") || definitions[0]?.id;
    document.getElementById("coverage").innerHTML = coverageGrid(data);
    await showKpi(select.value);
    if (params.get("value")) showLineage(params.get("value"));
  } catch (e) {
    errorBox(main, e);
  }
}

select.addEventListener("change", () => showKpi(select.value));
init();
