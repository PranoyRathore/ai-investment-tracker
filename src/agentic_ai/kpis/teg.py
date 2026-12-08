"""Time Efficiency Gain: unit conversion, ranges, bounds, evidence grades and merging.

TEG = (T0 - T1) / T0 x 100 when the company published both times (grade A), the published
percentage when only that exists (grade B; "X% faster" is converted to time saved), and ND otherwise. A range gives a low and a high
result; a bound stays a bound. Results are per workflow and never averaged across workflows.
"""

import itertools
import re

from agentic_ai.kpis.formula import FormulaError, evaluate

MINUTES = {
    "second": 1 / 60, "sec": 1 / 60, "minute": 1, "min": 1, "hour": 60, "hr": 60,
    "day": 1440, "business day": 1440, "working day": 1440, "week": 10080, "month": 43800,
}  # fmt: skip
BOUND_SYMBOL = {"more_than": ">", "about": "~", "up_to": "≤", "exact": ""}
DEFAULT_FORMULA = "(time_before - time_after) / time_before * 100"


def to_minutes(value: float | None, unit: str | None) -> float | None:
    if value is None:
        return None
    u = re.sub(r"s$", "", (unit or "minute").strip().lower())
    u = {"sec": "second", "mins": "minute", "hrs": "hour"}.get(u, u)
    if u not in MINUTES:
        raise ValueError(f"unknown time unit: {unit}")
    return value * MINUTES[u]


def _points(value, low, high) -> list[float]:
    pts = [v for v in (low, high) if v is not None]
    if not pts and value is not None:
        pts = [value]
    return pts


def teg_from_times(m: dict, formula: str = DEFAULT_FORMULA) -> tuple[float, float] | None:
    """(low, high) TEG from published before and after times, or None if either is missing.
    Every combination of range ends is tried, so 12-15 minutes cut to 3 gives 75%-80%."""
    before = [to_minutes(v, m.get("before_unit")) for v in
              _points(m.get("before_value"), m.get("before_low"), m.get("before_high"))]
    after = [to_minutes(v, m.get("after_unit") or m.get("before_unit")) for v in
             _points(m.get("after_value"), m.get("after_low"), m.get("after_high"))]
    if not before or not after:
        return None
    results = []
    for b, a in itertools.product(before, after):
        try:
            results.append(evaluate(formula, {"time_before": b, "time_after": a}))
        except FormulaError:
            continue
    if not results:
        return None
    return round(min(results), 2), round(max(results), 2)


def times_bound(m: dict) -> str:
    """A TEG built from bounded times is itself a bound. "Over 8 hours" before or "under 30
    seconds" after means the reduction was at least the calculated figure."""
    before, after = m.get("before_bound") or "exact", m.get("after_bound") or "exact"
    if "about" in (before, after):
        return "about"
    if before == "more_than" or after == "less_than":
        return "more_than"
    if before == "less_than" or after == "more_than":
        return "up_to"
    return "exact"


def less_time(pct: float, kind: str | None) -> float:
    """A published percentage as time saved. "40% faster" means the work takes 1 / 1.4 of the
    time, so 28.57% less; a bound ("more than 40% faster") stays the same kind of bound."""
    if kind == "faster":
        return round((1 - 1 / (1 + pct / 100)) * 100, 2)
    return pct


def result_for(m: dict, formula: str = DEFAULT_FORMULA) -> dict:
    """One measurement's TEG result with its grade, tier and label."""
    label = f"TEG-{m.get('time_type') or '?'}"
    try:
        times = teg_from_times(m, formula)
    except ValueError as e:
        times, unit_error = None, str(e)
    else:
        unit_error = None
    if times:
        low, high = times
        return {"status": "computed", "value": low if low == high else None, "value_low": low,
                "value_high": high, "bound": times_bound(m), "evidence_grade": "A",
                "evidence_tier": "calculated", "label": label, "unit": "percent"}
    if m.get("reduction_low") is not None or m.get("reduction_high") is not None:
        ends = [less_time(float(x), m.get("reduction_kind"))
                for x in (m.get("reduction_low"), m.get("reduction_high")) if x is not None]
        low, high = min(ends), max(ends)
        return {"status": "computed", "value": low if low == high else None, "value_low": low,
                "value_high": high, "bound": m.get("reduction_bound") or "exact", "evidence_grade": "B",
                "evidence_tier": "reported", "label": label, "unit": "percent"}
    if m.get("reduction_value") is not None:
        v = less_time(float(m["reduction_value"]), m.get("reduction_kind"))
        return {"status": "computed", "value": v, "value_low": v, "value_high": v,
                "bound": m.get("reduction_bound") or "exact", "evidence_grade": "B",
                "evidence_tier": "reported", "label": label, "unit": "percent"}
    return {"status": "not_computable", "evidence_grade": "ND", "label": label,
            "reason": unit_error or "ND: neither before-and-after times nor a percentage were published"}


def display(result: dict) -> str:
    """75%-80%, >20% or 40%, as published."""
    if result.get("status") != "computed":
        return "ND"
    low, high = result.get("value_low"), result.get("value_high")
    symbol = BOUND_SYMBOL.get(result.get("bound") or "exact", "")
    if low is not None and high is not None and low != high:
        return f"{low:g}%–{high:g}%"
    return f"{symbol}{(result.get('value') if result.get('value') is not None else low):g}%"


def workflow_key(name: str) -> str:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    return " ".join(w for w in words if w not in {"the", "a", "an", "of", "for", "and", "process"})


def merge_key(m: dict, result: dict) -> tuple:
    """Measurements with the same workflow and the same numbers are one result."""
    return (workflow_key(m["workflow"]), m.get("time_type"), result.get("value_low"),
            result.get("value_high"), result.get("bound"))


def company_results(measurements: list[dict], formula: str = DEFAULT_FORMULA) -> list[dict]:
    """One result per workflow and numbers, listing every source measurement. A company
    with no usable measurement gets a single ND row."""
    groups: dict[tuple, dict] = {}
    for m in measurements:
        r = result_for(m, formula)
        if r["status"] != "computed":
            continue
        key = merge_key(m, r)
        if key not in groups:
            groups[key] = {**r, "workflow": m["workflow"], "inputs": [], "sources": [],
                           "unreviewed": 0}
        g = groups[key]
        g["inputs"].append({"input_name": "time_measurement", "input_value": r.get("value_low"),
                            "time_measurement_id": m["id"]})
        g["sources"].append({"measurement_id": m["id"], "document_id": m["document_id"],
                             "doc_type": m.get("doc_type"),
                             "published_on": str(m["published_on"]) if m.get("published_on") else None,
                             "fiscal_period": m.get("fiscal_period")})
        g["unreviewed"] += m.get("review_status") == "unreviewed"
    out = []
    used_names: dict[str, int] = {}
    for g in groups.values():
        # Two different results for the same workflow need distinct keys in kpi_values.
        name = g["workflow"]
        n = used_names.get(name.lower(), 0)
        used_names[name.lower()] = n + 1
        if n:
            name = f"{name} ({g['label']}, {display(g)})"
        out.append({
            **{k: g.get(k) for k in ("status", "value", "value_low", "value_high", "bound", "unit",
                                     "label", "evidence_grade", "evidence_tier")},
            "workflow": name, "inputs": g["inputs"],
            "details": {"display": display(g), "sources": g["sources"], "unreviewed": g["unreviewed"]},
        })
    if not out:
        out.append({"status": "not_computable", "workflow": "", "evidence_grade": "ND",
                    "reason": "ND: no published time results with verified quotes", "inputs": [],
                    "details": {"display": "ND", "measurements_seen": len(measurements)}})
    return out
