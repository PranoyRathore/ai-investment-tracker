// The Source panel: the exact quote highlighted in its passage, with context, document
// details, source tier and a link to the original. One component used on every page.
import { get } from "../api.js";
import { docLabel, esc } from "../format.js";

const panel = () => document.getElementById("source-panel");

export function closeSource() {
  const p = panel();
  if (p) p.hidden = true;
}

function highlight(text, start, end) {
  if (start == null || end == null) return esc(text);
  return `${esc(text.slice(0, start))}<mark>${esc(text.slice(start, end))}</mark>${esc(text.slice(end))}`;
}

function render(s) {
  const where = s.speaker
    ? `${esc(s.speaker)}${s.call_part ? ` · ${s.call_part === "qa" ? "Q&amp;A" : "prepared remarks"}` : ""}`
    : esc(s.section_title || s.section || "");
  const context = s.context.map((c) => (c.is_target
    ? `<div class="target">${highlight(s.passage_text, s.quote_start, s.quote_end)}</div>`
    : `<div class="neighbour">${esc(c.text.length > 700 ? c.text.slice(0, 700) + "…" : c.text)}</div>`)).join("");
  return `
    ${s.quote ? `<blockquote class="quote">“${esc(s.quote)}”</blockquote>` : ""}
    ${s.quote && !s.quote_found ? '<p class="notice">The quote passed the check after normalizing spacing and punctuation, so it is shown above rather than highlighted.</p>' : ""}
    <dl class="source-meta">
      <dt>Company</dt><dd>${esc(s.company)} (${esc(s.ticker)})</dd>
      <dt>Document</dt><dd>${esc(docLabel(s.doc_type))}, ${esc(s.fiscal_period || "")}${s.published_on ? `, filed ${esc(s.published_on)}` : ""}</dd>
      <dt>${s.speaker ? "Speaker" : "Section"}</dt><dd>${where || "—"}</dd>
      ${s.page ? `<dt>Page</dt><dd>${s.page}</dd>` : ""}
      <dt>Source</dt><dd><span class="badge tier">${esc(s.tier)}</span></dd>
    </dl>
    <p>${s.link ? `<a class="button" href="${esc(s.link)}" target="_blank" rel="noopener">${esc(s.link_label)}</a>` : ""}
       ${s.link !== s.stored_copy ? `<a class="button secondary" href="${esc(s.stored_copy)}" target="_blank">Stored copy</a>` : ""}</p>
    ${s.also_in.length ? `<p class="small muted">The same statement also appears in: ${s.also_in.map((a) => `${esc(docLabel(a.doc_type))} ${esc(a.fiscal_period)}`).join(", ")}.</p>` : ""}
    <h3>In context</h3>
    <div class="source-context">${context}</div>`;
}

export async function openSource({ disclosureId, passageId, quote }) {
  const p = panel();
  const body = p.querySelector(".source-panel__body");
  p.hidden = false;
  body.innerHTML = '<p class="muted">Loading…</p>';
  try {
    const data = disclosureId
      ? await get(`/disclosures/${disclosureId}/source`)
      : await get(`/passages/${passageId}/source`, { quote });
    body.innerHTML = render(data);
  } catch (e) {
    body.innerHTML = `<div class="error">${esc(e.message)}</div>`;
  }
}

// Any element with data-disclosure or data-passage opens the panel when clicked.
document.addEventListener("click", (e) => {
  const el = e.target.closest("[data-disclosure], [data-passage]");
  if (!el || e.target.closest("a, button:not([data-disclosure]):not([data-passage]), select, input")) return;
  if (el.dataset.disclosure) openSource({ disclosureId: el.dataset.disclosure });
  else openSource({ passageId: el.dataset.passage, quote: el.dataset.quote });
});
