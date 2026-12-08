import { get } from "../api.js";
import { renderHeatmap } from "../components/heatmap.js";
import { errorBox, esc, number, setParams } from "../format.js";

const segmentSelect = document.getElementById("segment");
const params = new URLSearchParams(location.search);

function tiles(t) {
  const share = t.disclosures ? Math.round((100 * t.quantified) / t.disclosures) : 0;
  return [
    ["Documents processed", number(t.documents, 0)],
    ["Disclosures", number(t.disclosures, 0)],
    ["With an amount or metric", `${share}%`],
    ["Initiatives", number(t.initiatives, 0)],
  ].map(([label, value]) => `<div class="tile"><div class="value">${value}</div><div class="label">${label}</div></div>`).join("");
}

async function load() {
  const segment = segmentSelect.value;
  setParams({ segment });
  try {
    const data = await get("/overview", { segment });
    if (segmentSelect.options.length === 1) {
      data.segments.forEach((s) => segmentSelect.add(new Option(s === "p_and_c" ? "Property & casualty" : s[0].toUpperCase() + s.slice(1), s)));
      segmentSelect.value = params.get("segment") || "";
    }
    document.getElementById("tiles").innerHTML = tiles(data.totals);
    renderHeatmap(document.getElementById("heatmap"), data, (ticker, period) => {
      location.href = `/company/${ticker}?quarter=${period}`;
    });
    document.getElementById("legend").innerHTML =
      '<span><span class="swatch" style="background:rgba(36,86,201,.2)"></span>Fewer</span>' +
      '<span><span class="swatch" style="background:rgba(36,86,201,1)"></span>More specific disclosures</span>' +
      '<span><span class="swatch hatched"></span>No filings</span>' +
      '<span><span class="swatch" style="background:#dfe2e8"></span>Not covered</span>' +
      `<span>${esc(data.companies.length)} companies</span>`;
  } catch (e) {
    errorBox(document.getElementById("heatmap"), e);
  }
}

segmentSelect.value = params.get("segment") || "";
segmentSelect.addEventListener("change", load);
load();
