// Small formatting helpers shared by every page.

export function esc(value) {
  return String(value ?? "").replace(/[&<>"']/g, (c) => (
    { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

export const STATUS_LABELS = {
  announced: "Announced", pilot: "Pilot", rollout: "Rollout", scaled: "Scaled",
  outcome_reported: "Outcome reported", paused_or_ended: "Paused or ended",
  gone_quiet: "Inactive", insufficient_data: "Limited data",
};

export const SCOPE_LABELS = {
  ai_specific: "AI-specific", ai_and_digital: "AI and digital", broad_technology: "Broad technology",
};

export const DOC_LABELS = { earnings_call: "Earnings call" };

export function docLabel(t) { return DOC_LABELS[t] || t || ""; }

export function statusBadge(status) {
  if (!status) return "";
  return `<span class="badge status" style="background:var(--s-${esc(status)})">${esc(STATUS_LABELS[status] || status)}</span>`;
}

export function reviewBadge(status) {
  if (status === "unreviewed") return '<span class="badge unreviewed">Not reviewed</span>';
  if (status === "approved" || status === "edited") return `<span class="badge ${esc(status)}">Reviewed</span>`;
  return "";
}

export function scopeBadge(scope) {
  return scope ? `<span class="badge scope">${esc(SCOPE_LABELS[scope] || scope)}</span>` : "";
}

export function amount(d) {
  if (d.amount_text) return esc(d.amount_text);
  if (d.amount_value == null) return "";
  return `${Number(d.amount_value).toLocaleString()} ${esc(d.amount_unit || "")}`;
}

export function metric(d) {
  if (d.metric_value == null && !d.metric_name) return "";
  const arrow = { increase: "▲", decrease: "▼", flat: "■" }[d.direction] || "";
  return `${esc(d.metric_name || "")} ${arrow} ${d.metric_value ?? ""}${d.metric_unit === "percent" ? "%" : " " + esc(d.metric_unit || "")}`;
}

export function plural(n, word, many = `${word}s`) {
  return `${Number(n ?? 0).toLocaleString()} ${Number(n) === 1 ? word : many}`;
}

export function titleCase(code) {
  const s = String(code ?? "").replaceAll("_", " ").replaceAll("-", " ").trim();
  return s ? s[0].toUpperCase() + s.slice(1) : "";
}

export const TYPE_LABELS = {
  investment: "Investment", deployment: "Deployment", outcome: "Outcome", target: "Target",
  strategy: "Strategy", risk_boilerplate: "Risk boilerplate",
};

export function typeLabel(t) { return TYPE_LABELS[t] || titleCase(t); }

export const TIME_TYPES = { T: "Employee touch time", C: "End-to-end cycle time", W: "Customer wait time", S: "System processing time" };

export function number(v, digits = 1) {
  return v == null ? "—" : Number(v).toLocaleString(undefined, { maximumFractionDigits: digits });
}

export function errorBox(el, error) {
  el.innerHTML = `<div class="error">${esc(error.message || error)}</div>`;
}

export function setParams(params) {
  const q = new URLSearchParams();
  Object.entries(params).forEach(([k, v]) => { if (v) q.set(k, v); });
  history.replaceState(null, "", `${location.pathname}${q.toString() ? "?" + q : ""}`);
}
