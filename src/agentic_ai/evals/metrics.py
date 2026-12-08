"""Metric arithmetic. Every rate keeps its counts, so a scorecard shows "85% (17/20)" and
nobody reads too much into a small sample."""

from itertools import combinations


def rate(num: int, den: int) -> dict:
    return {"value": round(num / den, 4) if den else None, "num": num, "den": den}


def show(r: dict | None) -> str:
    if not r or r.get("den") in (None, 0):
        return "n/a (no items)"
    return f"{r['value'] * 100:.0f}% ({r['num']}/{r['den']})"


def prf(tp: int, fp: int, fn: int) -> dict:
    precision, recall = rate(tp, tp + fp), rate(tp, tp + fn)
    p, r = precision["value"], recall["value"]
    f1 = round(2 * p * r / (p + r), 4) if p and r else (0.0 if p is not None and r is not None else None)
    return {"precision": precision, "recall": recall, "f1": f1, "tp": tp, "fp": fp, "fn": fn}


def pairwise(label_group: dict, system_group: dict) -> dict:
    """Pairwise precision and recall of a grouping. Both map item -> group id; items without a
    group should get a unique id of their own. A pair counts as "together" when both items
    share a group."""
    items = sorted(set(label_group) & set(system_group))
    tp = fp = fn = 0
    for a, b in combinations(items, 2):
        same_label = label_group[a] == label_group[b]
        same_system = system_group[a] == system_group[b]
        tp += same_label and same_system
        fp += same_system and not same_label
        fn += same_label and not same_system
    return {**prf(tp, fp, fn), "items": len(items)}


def ranking(ranks: list[int | None], k: int = 10) -> dict:
    """Recall@k and mean reciprocal rank, from the 1-based rank of the first relevant result
    for each query (None when it wasn't found)."""
    found = sum(1 for r in ranks if r is not None and r <= k)
    mrr = round(sum(1 / r for r in ranks if r) / len(ranks), 4) if ranks else None
    return {f"recall_at_{k}": rate(found, len(ranks)), "mrr": mrr, "queries": len(ranks)}
