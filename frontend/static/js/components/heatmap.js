// Company x quarter heatmap. The number and the shade are both the count of specific
// disclosures (an amount, a metric or a named initiative). Hatched = no filings that
// quarter; grey = documents exist but have not been through extraction.
import { esc, plural } from "../format.js";
import { hideTip, showTip } from "./tooltip.js";

export function renderHeatmap(el, data, onCell) {
  const { companies, periods, cells, coverage } = data;
  if (!companies.length || !periods.length) {
    el.innerHTML = '<p class="empty">No data</p>';
    return;
  }
  const cellMap = new Map(cells.map((c) => [`${c.ticker}|${c.fiscal_period}`, c]));
  const covMap = new Map(coverage.map((c) => [`${c.ticker}|${c.fiscal_period}`, c]));
  const max = Math.max(1, ...cells.map((c) => c.specific));
  const color = (v) => `rgba(36, 86, 201, ${0.12 + 0.88 * Math.min(1, v / max)})`;
  const head = periods.map((p) => `<th>${p.endsWith("Q1") ? esc(p.slice(0, 4)) + "<br>" : "<br>"}${esc(p.slice(4))}</th>`).join("");
  const rows = companies.map((c) => {
    const tds = periods.map((p) => {
      const key = `${c.ticker}|${p}`;
      const cell = cellMap.get(key);
      const cov = covMap.get(key);
      const head = `<strong>${esc(c.ticker)} · ${p}</strong><br>`;
      if (!cov) return `<td class="nodocs" data-tip="${head}No filings"></td>`;
      if (!cell && !cov.analyzed) return `<td class="notcovered" data-tip="${head}Not covered"></td>`;
      if (!cell) return `<td class="zero" data-ticker="${esc(c.ticker)}" data-period="${p}" data-tip="${head}No disclosures · ${plural(cov.documents, "document")}"></td>`;
      const v = cell.specific;
      const tip = `${head}${plural(cell.disclosures, "disclosure")} · ${cell.specific} specific · ${plural(cell.outcomes, "outcome")} · ${plural(cell.initiatives, "initiative")}${cov.has_call ? "" : "<br>No earnings call"}`;
      return `<td style="background:${color(v)};color:${v / max > .5 ? "#fff" : "inherit"}" data-ticker="${esc(c.ticker)}" data-period="${p}" data-tip="${tip}">${v || ""}</td>`;
    }).join("");
    return `<tr><th class="company"><a href="/company/${esc(c.ticker)}">${esc(c.ticker)}</a></th>${tds}</tr>`;
  }).join("");
  el.innerHTML = `<table class="heatmap"><thead><tr><th></th>${head}</tr></thead><tbody>${rows}</tbody></table>`;
  el.querySelectorAll("td[data-tip]").forEach((td) => {
    td.addEventListener("mousemove", (e) => showTip(e, td.dataset.tip));
    td.addEventListener("mouseleave", hideTip);
    if (td.dataset.ticker) td.addEventListener("click", () => onCell(td.dataset.ticker, td.dataset.period));
  });
}
