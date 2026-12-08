// A single floating tooltip for SVG and table views.
let tip;

export function showTip(event, html) {
  if (!tip) {
    tip = document.createElement("div");
    tip.className = "tooltip";
    document.body.appendChild(tip);
  }
  tip.innerHTML = html;
  tip.hidden = false;
  tip.style.left = `${Math.min(event.clientX + 12, window.innerWidth - 330)}px`;
  tip.style.top = `${event.clientY + 12}px`;
}

export function hideTip() {
  if (tip) tip.hidden = true;
}
