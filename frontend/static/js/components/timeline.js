// Swimlane timeline: one row per initiative, colored by status between its events, with a
// gone-quiet marker and hatching for quarters that lack documents.
import { esc, plural, STATUS_LABELS } from "../format.js";
import { hideTip, showTip } from "./tooltip.js";

const SVG = "http://www.w3.org/2000/svg";

function covered(c, rule) {
  if (!c) return false;
  return rule === "filing_or_call" ? (c.has_filing || c.has_call) : (c.has_filing && c.has_call);
}

export function renderSwimlane(el, company) {
  const rows = company.initiatives;
  const periods = company.periods;
  if (!rows.length) {
    el.innerHTML = '<p class="empty">No initiatives identified</p>';
    return;
  }
  const cov = new Map(company.coverage.map((c) => [c.fiscal_period, c]));
  const labelW = 230, cellW = Math.max(18, Math.min(34, 900 / periods.length)), rowH = 26, top = 34;
  const width = labelW + cellW * periods.length + 30, height = top + rowH * rows.length + 10;
  const x = (p) => labelW + periods.indexOf(p) * cellW;
  let svg = `<svg class="swimlane" xmlns="${SVG}" width="${width}" height="${height}">`;
  svg += '<defs><pattern id="hatch" width="6" height="6" patternUnits="userSpaceOnUse" patternTransform="rotate(45)"><rect width="6" height="6" fill="#f1f2f5"/><line x1="0" y1="0" x2="0" y2="6" stroke="#dfe2e8" stroke-width="3"/></pattern></defs>';
  svg += '<g class="axis">';
  periods.forEach((p, i) => {
    if (p.endsWith("Q1") || i === 0) svg += `<text x="${x(p)}" y="12">${p.slice(0, 4)}</text>`;
    svg += `<text x="${x(p) + 2}" y="26">${p.slice(4)}</text>`;
    if (!covered(cov.get(p), company.coverage_rule)) svg += `<rect x="${x(p)}" y="${top}" width="${cellW}" height="${rowH * rows.length}" fill="url(#hatch)" opacity=".7"/>`;
  });
  svg += "</g>";
  rows.forEach((row, r) => {
    const y = top + r * rowH;
    svg += `<rect class="row-bg" x="0" y="${y}" width="${width}" height="${rowH}" fill="transparent" data-row="${r}"/>`;
    const name = row.name.length > 34 ? row.name.slice(0, 33) + "…" : row.name;
    svg += `<text class="label" x="4" y="${y + 17}" data-id="${row.id}"${name !== row.name ? ` data-tip="${esc(row.name)}"` : ""}>${esc(name)}</text>`;
    const events = row.events.filter((e) => periods.includes(e.fiscal_period));
    const end = row.last_period && periods.includes(row.last_period) ? row.last_period : periods[periods.length - 1];
    events.forEach((ev, i) => {
      const next = events[i + 1];
      const x0 = x(ev.fiscal_period);
      const x1 = next ? x(next.fiscal_period) : x(end) + cellW;
      svg += `<rect x="${x0}" y="${y + 6}" width="${Math.max(cellW / 2, x1 - x0)}" height="${rowH - 12}" rx="3" fill="var(--s-${ev.status})" data-tip="${esc(STATUS_LABELS[ev.status])} from ${ev.fiscal_period}: ${esc((ev.summary || ev.exact_quote || "").slice(0, 160))}"/>`;
    });
    row.mentions.filter((m) => periods.includes(m)).forEach((m) => {
      svg += `<circle cx="${x(m) + cellW / 2}" cy="${y + rowH / 2}" r="2.5" fill="#1d2330" stroke="#fff" stroke-width="1"/>`;
    });
    if (row.status === "gone_quiet" || row.status === "insufficient_data") {
      const lx = x(end) + cellW + 4;
      const tip = row.status === "gone_quiet"
        ? `Last mentioned ${esc(row.quiet_since)} · no mention in ${plural(row.covered_after, "covered quarter")} since`
        : `Last mentioned ${esc(row.quiet_since)} · too few filings since to assess`;
      svg += `<text x="${lx}" y="${y + 17}" fill="var(--s-${row.status})" data-tip="${tip}">${esc(STATUS_LABELS[row.status])}</text>`;
    }
  });
  svg += "</svg>";
  el.innerHTML = svg;
  el.querySelectorAll("[data-tip]").forEach((n) => {
    n.addEventListener("mousemove", (e) => showTip(e, n.dataset.tip));
    n.addEventListener("mouseleave", hideTip);
  });
  el.querySelectorAll("text.label").forEach((n) => n.addEventListener("click", () => { location.href = `/initiative/${n.dataset.id}`; }));
}

export function statusLegend(el) {
  el.innerHTML = Object.entries(STATUS_LABELS).map(([k, v]) => `<span><span class="swatch" style="background:var(--s-${k})"></span>${v}</span>`).join("")
    + '<span><span class="swatch dot"></span>Mentioned</span><span><span class="swatch hatched"></span>No filings</span>';
}
