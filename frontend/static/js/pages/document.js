import { get } from "../api.js";
import { docLabel, errorBox, esc } from "../format.js";

const root = document.getElementById("document");
const target = new URLSearchParams(location.search).get("passage");

async function load() {
  const body = document.getElementById("doc-body");
  try {
    const data = await get(`/documents/${root.dataset.id}`);
    const d = data.document;
    document.getElementById("doc-title").textContent = `${data.company}: ${docLabel(d.doc_type)} ${d.fiscal_period || ""}`;
    document.getElementById("doc-meta").innerHTML = `Stored copy of ${esc(d.file_name || "")}${d.published_on ? `, filed ${esc(d.published_on)}` : ""}.
      ${d.source_url ? `<a href="${esc(d.source_url)}" target="_blank" rel="noopener">Original</a>` : "The original needs an API key, so this copy is the citation target."}`;
    let lastSection = null;
    body.innerHTML = data.passages.map((p) => {
      const label = p.speaker || p.section;
      const head = label && label !== lastSection ? `<div class="section-label">${esc(label)}</div>` : "";
      lastSection = label;
      return `${head}<p id="p-${esc(p.id)}" class="${p.is_table ? "table" : ""} ${p.id === target ? "target" : ""}">${esc(p.text)}</p>`;
    }).join("");
    if (target) document.getElementById(`p-${target}`)?.scrollIntoView({ block: "center" });
  } catch (e) {
    errorBox(body, e);
  }
}

load();
