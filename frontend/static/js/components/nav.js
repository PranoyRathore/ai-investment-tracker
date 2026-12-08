// Shared page chrome: the review count in the navigation and the Source panel close button.
import { get } from "../api.js";
import { closeSource } from "./source_panel.js";

document.querySelector("[data-close-source]")?.addEventListener("click", closeSource);
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeSource(); });

get("/reviews/queue", { limit: 1 }).then((data) => {
  const total = Object.values(data.counts).reduce((a, b) => a + b, 0);
  const el = document.getElementById("review-count");
  if (el && total) { el.textContent = total; el.hidden = false; }
}).catch(() => {});
