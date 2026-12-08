import { get } from "../api.js";
import { amount, docLabel, errorBox, esc, metric, reviewBadge, scopeBadge, statusBadge, titleCase, typeLabel } from "../format.js";

const root = document.getElementById("initiative");
const id = root.dataset.id;

async function load() {
  try {
    const d = await get(`/initiatives/${id}`);
    document.title = `${d.name} · AI Investment Tracker`;
    document.getElementById("initiative-name").textContent = d.name;
    const crumb = document.getElementById("crumb-company");
    crumb.textContent = `${d.company} (${d.ticker})`;
    crumb.href = `/company/${d.ticker}`;
    const aliases = (d.aliases || []).length ? ` · also called ${d.aliases.map(esc).join(", ")}` : "";
    document.getElementById("initiative-meta").innerHTML =
      `${d.business_function ? `Function: ${esc(titleCase(d.business_function))} ` : ""}${scopeBadge(d.scope)}${aliases}${d.merged.length ? ` · merged from ${d.merged.map((m) => esc(m.name)).join(", ")}` : ""}`;
    const last = d.quiet_since || d.disclosures.map((x) => x.fiscal_period).filter(Boolean).sort().pop();
    document.getElementById("initiative-status").innerHTML = `<div class="small muted">Current stage</div>${statusBadge(d.status)}` +
      (last ? `<div class="small muted">Last mentioned ${esc(last)}</div>` : "");

    document.getElementById("vertical-timeline").innerHTML = d.disclosures.map((x) => `
      <li>
        <div class="when">${esc(x.fiscal_period || "")} · ${esc(docLabel(x.doc_type))}</div>
        <div class="meta"><span class="badge">${esc(typeLabel(x.disclosure_type))}</span>${scopeBadge(x.scope)}${x.initiative_stage ? statusBadge(x.initiative_stage) : ""}${reviewBadge(x.review_status)}${x.is_forward_looking ? '<span class="badge">forward-looking</span>' : ""}</div>
        <blockquote class="quote quote-link" data-disclosure="${x.id}">“${esc(x.exact_quote)}”</blockquote>
        <div class="small muted">${amount(x)} ${metric(x)}</div>
      </li>`).join("") || '<p class="empty">No disclosures</p>';

    document.getElementById("events").innerHTML = d.events.map((e) => `
      <li>${statusBadge(e.status)} <strong>${esc(e.fiscal_period)}</strong>
        <div class="quote quote-link small" data-disclosure="${e.disclosure_id}">“${esc(e.exact_quote)}”</div></li>`).join("")
      || '<li class="muted">No stage changes recorded</li>';

    document.getElementById("pairs").innerHTML = d.target_outcomes.map((p) => `
      <div class="pair"><div class="small muted">Target ${esc(p.target_period)} → outcome ${esc(p.outcome_period)} (${p.confidence >= 0.7 ? "same metric" : "possible match"})</div>
        <div class="quote quote-link small" data-disclosure="${p.target_disclosure_id}">“${esc(p.target_quote)}”</div>
        <div class="quote quote-link small" data-disclosure="${p.outcome_disclosure_id}">“${esc(p.outcome_quote)}”</div></div>`).join("")
      || '<p class="empty">No targets with a reported outcome</p>';
  } catch (e) {
    errorBox(document.getElementById("vertical-timeline"), e);
  }
}

load();
