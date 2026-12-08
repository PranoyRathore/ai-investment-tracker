import { get } from "../api.js";
import { renderDisclosureTable } from "../components/disclosure_list.js";
import { renderSwimlane, statusLegend } from "../components/timeline.js";
import { docLabel, errorBox, esc, number, plural } from "../format.js";

const root = document.getElementById("company");
const ticker = root.dataset.ticker;

function kpiTable(values) {
  if (!values.length) return '<p class="empty">No KPI results</p>';
  return `<table><thead><tr><th>KPI</th><th>Period / workflow</th><th class="num">Value</th></tr></thead><tbody>${values.map((v) => `
    <tr>
      <td><a href="/kpis?kpi=${esc(v.kpi_id)}&value=${v.id}">${esc(v.kpi_name)}</a></td><td>${esc(v.fiscal_period || v.workflow || "—")} ${v.label ? `<span class="badge">${esc(v.label)}</span>` : ""}</td>
      <td class="num">${v.status === "computed" ? esc(v.details?.display || number(v.value)) : `<span class="muted small" title="${esc(v.reason || "")}">${esc(reasonLabel(v.reason))}</span>`}</td>
    </tr>`).join("")}</tbody></table>`;
}

// Stored reasons start with "ND:" when no data was published; the full reason is the tooltip.
function reasonLabel(reason) {
  return !reason || /^ND\b/.test(reason) ? "No data" : reason;
}

function docTable(data) {
  const kinds = Object.entries(data.document_kinds).map(([k, n]) => `${esc(docLabel(k))}: ${n}`).join(" · ");
  const calls = data.coverage.filter((c) => c.has_call).length;
  return `<p>${kinds || "None"}</p><p class="small muted">${plural(data.coverage.length, "quarter")} with documents · ${calls} with an earnings call</p>`;
}

async function load() {
  try {
    const data = await get(`/companies/${ticker}`);
    document.getElementById("company-name").textContent = `${data.name} (${data.ticker})`;
    document.getElementById("company-meta").textContent = `${data.segment === "health" ? "Health insurer" : "Property & casualty insurer"} · ${plural(data.initiatives.length, "initiative")} tracked`;
    renderSwimlane(document.getElementById("swimlane"), data);
    statusLegend(document.getElementById("status-legend"));
    document.getElementById("company-kpis").innerHTML = kpiTable(data.kpi_values);
    document.getElementById("company-docs").innerHTML = docTable(data);
    const quarter = new URLSearchParams(location.search).get("quarter");
    const discl = await get("/disclosures", { ticker, period_from: quarter, period_to: quarter, limit: 25 });
    if (quarter) document.querySelector("#company-disclosures").previousElementSibling.textContent = `Disclosures in ${quarter}`;
    renderDisclosureTable(document.getElementById("company-disclosures"), discl.items, { showCompany: false });
  } catch (e) {
    errorBox(document.getElementById("swimlane"), e);
  }
}

load();
