import { get, url } from "../api.js";
import { renderDisclosureTable } from "../components/disclosure_list.js";
import { docLabel, errorBox, esc, setParams } from "../format.js";

const form = document.getElementById("search-form");
const fields = ["q", "ticker", "type", "doc_type", "period_from", "period_to"];
const params = new URLSearchParams(location.search);

function values() {
  const fd = new FormData(form);
  return Object.fromEntries(fields.map((f) => [f, (fd.get(f) || "").trim()]));
}

function showTab(name) {
  document.querySelectorAll(".tab").forEach((t) => t.classList.toggle("active", t.dataset.tab === name));
  document.getElementById("tab-disclosures").hidden = name !== "disclosures";
  document.getElementById("tab-passages").hidden = name !== "passages";
}

function renderPassages(el, result) {
  if (!result) { el.innerHTML = '<p class="empty">Type a phrase to search every passage by meaning and by words.</p>'; return; }
  const note = result.note ? `<p class="notice">${esc(result.note)}</p>` : "";
  el.innerHTML = note + (result.passages.map((p) => `
    <div class="hit quote-link" data-passage="${esc(p.id)}">
      <div class="meta">${esc(p.ticker)} · ${esc(docLabel(p.doc_type))} ${esc(p.fiscal_period || "")} · ${esc(p.speaker || p.section_title || p.section || "")}
        ${p.kw_rank ? ` · Keyword #${p.kw_rank}` : ""}${p.vec_rank ? ` · Semantic #${p.vec_rank}` : ""}</div>
      <div>${esc(p.text.length > 600 ? p.text.slice(0, 600) + "…" : p.text)}</div>
    </div>`).join("") || '<p class="empty">No passages match.</p>');
}

async function run() {
  const v = values();
  setParams(v);
  const filter = { ticker: v.ticker, type: v.type, doc_type: v.doc_type, period_from: v.period_from, period_to: v.period_to };
  document.getElementById("csv").href = url("/disclosures.csv", { ...filter, q: v.q });
  const dEl = document.getElementById("tab-disclosures");
  const pEl = document.getElementById("tab-passages");
  dEl.innerHTML = '<p class="muted">Searching…</p>';
  try {
    const [discl, passages] = await Promise.all([
      get("/disclosures", { ...filter, q: v.q, limit: 200 }),
      v.q ? get("/search", { q: v.q, ticker: v.ticker, doc_type: v.doc_type, period_from: v.period_from, period_to: v.period_to }) : null,
    ]);
    renderDisclosureTable(dEl, discl.items);
    if (discl.total > discl.items.length) dEl.insertAdjacentHTML("beforeend", `<p class="small muted">Showing ${discl.items.length} of ${discl.total}. Export the CSV for all of them.</p>`);
    document.getElementById("n-disclosures").textContent = discl.total;
    document.getElementById("n-passages").textContent = passages ? passages.passages.length : "";
    renderPassages(pEl, passages);
  } catch (e) {
    errorBox(dEl, e);
  }
}

async function init() {
  const companies = await get("/companies").catch(() => []);
  const sel = document.getElementById("f-ticker");
  companies.forEach((c) => sel.add(new Option(`${c.name} (${c.ticker})`, c.ticker)));
  fields.forEach((f) => { if (params.get(f)) form.elements[f].value = params.get(f); });
  run();
}

form.addEventListener("submit", (e) => { e.preventDefault(); run(); });
document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => showTab(t.dataset.tab)));
init();
