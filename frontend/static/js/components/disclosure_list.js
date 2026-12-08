// A table of disclosures; each row opens its Source panel.
import { amount, docLabel, esc, metric, reviewBadge, scopeBadge, typeLabel } from "../format.js";

export function renderDisclosureTable(el, items, { showCompany = true } = {}) {
  if (!items.length) { el.innerHTML = '<p class="empty">No disclosures match.</p>'; return; }
  const rows = items.map((d) => `
    <tr class="clickable" data-disclosure="${d.id}">
      <td>${esc(d.fiscal_period || "")}</td>
      ${showCompany ? `<td><a href="/company/${esc(d.ticker)}">${esc(d.ticker)}</a></td>` : ""}
      <td>${esc(docLabel(d.doc_type))}</td>
      <td><span class="badge">${esc(typeLabel(d.disclosure_type))}</span> ${scopeBadge(d.scope)}</td>
      <td><div class="quote">“${esc(d.exact_quote)}”</div>
        <div class="small muted">${esc(d.summary || "")}${d.initiative ? ` · <a href="/initiative/${d.initiative_id}">${esc(d.initiative)}</a>` : ""}</div></td>
      <td class="small">${amount(d)}${metric(d) ? `<br>${metric(d)}` : ""}</td>
      <td>${reviewBadge(d.review_status)}</td>
    </tr>`).join("");
  el.innerHTML = `<table><thead><tr><th>Period</th>${showCompany ? "<th>Company</th>" : ""}<th>Document</th><th>Type</th><th>Disclosure</th><th>Numbers</th><th></th></tr></thead><tbody>${rows}</tbody></table>`;
}
