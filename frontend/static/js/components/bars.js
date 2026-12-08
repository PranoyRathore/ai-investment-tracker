// Horizontal bar chart in hand-written SVG (no chart library needed).
import { esc } from "../format.js";
import { hideTip, showTip } from "./tooltip.js";

export function renderBars(el, items, { max = 100, onClick, unit = "" } = {}) {
  if (!items.length) { el.innerHTML = '<p class="empty">No values yet.</p>'; return; }
  const labelW = 200, barW = 420, rowH = 26, width = labelW + barW + 70, height = rowH * items.length + 24;
  let svg = `<svg class="bars" viewBox="0 0 ${width} ${height}" width="100%" style="max-width:${width}px" xmlns="http://www.w3.org/2000/svg"><g class="axis">`;
  [0, 25, 50, 75, 100].forEach((t) => {
    const x = labelW + (t / 100) * barW;
    svg += `<line x1="${x}" x2="${x}" y1="0" y2="${height - 18}" stroke="#eceef2"/><text x="${x - 6}" y="${height - 4}">${Math.round((t / 100) * max)}</text>`;
  });
  svg += "</g>";
  items.forEach((it, i) => {
    const y = i * rowH;
    const w = Math.max(2, (Math.min(it.value, max) / max) * barW);
    svg += `<text x="${labelW - 8}" y="${y + 17}" text-anchor="end">${esc(it.label)}</text>`;
    svg += `<rect class="bar" x="${labelW}" y="${y + 5}" width="${w}" height="${rowH - 10}" rx="3" data-i="${i}" data-tip="${esc(it.tip || "")}"/>`;
    svg += `<text x="${labelW + w + 6}" y="${y + 17}">${esc(it.display ?? it.value)}${unit}</text>`;
  });
  el.innerHTML = svg + "</svg>";
  el.querySelectorAll(".bar").forEach((b) => {
    b.addEventListener("click", () => onClick && onClick(items[b.dataset.i]));
    b.addEventListener("mousemove", (e) => b.dataset.tip && showTip(e, b.dataset.tip));
    b.addEventListener("mouseleave", hideTip);
  });
}
