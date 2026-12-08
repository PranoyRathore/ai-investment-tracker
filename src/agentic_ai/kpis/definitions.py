"""KPI definition loader. Each KPI is one YAML file in configs/kpis/; the files are the only
copy of a definition, and the database stores only the KPI's id."""

from pathlib import Path

import yaml

from agentic_ai.config import ROOT

KPI_DIR = ROOT / "configs" / "kpis"
METHODS = {"rubric", "measurement", "formula"}


class DefinitionError(ValueError):
    pass


def validate(kpi: dict, source: str = "") -> dict:
    where = f" in {source}" if source else ""
    for key in ("id", "name", "method"):
        if not kpi.get(key):
            raise DefinitionError(f"KPI is missing '{key}'{where}")
    if kpi["method"] not in METHODS:
        raise DefinitionError(f"Unknown method '{kpi['method']}'{where}")
    if kpi["method"] == "rubric":
        dims = kpi.get("dimensions") or {}
        if not dims:
            raise DefinitionError(f"Rubric KPI {kpi['id']} has no dimensions{where}")
        _check_weights({d: spec.get("weight", 0) for d, spec in dims.items()}, kpi["id"], where)
        for d, spec in dims.items():
            if not spec.get("criteria"):
                raise DefinitionError(f"Dimension {d} of {kpi['id']} has no criteria{where}")
            for c, crit in spec["criteria"].items():
                if isinstance(crit, str):
                    spec["criteria"][c] = {"question": crit}
                elif not crit.get("question"):
                    raise DefinitionError(f"Criterion {c} of {kpi['id']} has no question{where}")
        for ticker, weights in (kpi.get("company_weights") or {}).items():
            unknown = set(weights) - set(dims)
            if unknown:
                raise DefinitionError(f"{ticker} overrides unknown dimensions {unknown}{where}")
            _check_weights({**{d: s["weight"] for d, s in dims.items()}, **weights},
                           f"{kpi['id']} ({ticker})", where)
    if kpi["method"] == "measurement":
        search = kpi.get("search") or {}
        if not search.get("concept_queries"):
            raise DefinitionError(f"Measurement KPI {kpi['id']} has no search.concept_queries{where}")
    if kpi["method"] == "formula":
        if not kpi.get("formula") or not kpi.get("inputs"):
            raise DefinitionError(f"Formula KPI {kpi['id']} needs 'formula' and 'inputs'{where}")
    return kpi


def _check_weights(weights: dict[str, float], kpi_id: str, where: str) -> None:
    total = sum(weights.values())
    if abs(total - 1.0) > 1e-6:
        raise DefinitionError(f"Weights of {kpi_id} add up to {total:.4f}, not 100%{where}")


def load_all(folder: Path = KPI_DIR) -> dict[str, dict]:
    kpis = {}
    for path in sorted(folder.glob("*.yaml")):
        kpi = validate(yaml.safe_load(path.read_text(encoding="utf-8")), path.name)
        if kpi["id"] in kpis:
            raise DefinitionError(f"Duplicate KPI id {kpi['id']} in {path.name}")
        kpi["_file"] = path.name
        kpis[kpi["id"]] = kpi
    return kpis


def load(kpi_id: str) -> dict:
    kpis = load_all()
    if kpi_id not in kpis:
        raise KeyError(f"No KPI with id {kpi_id} in configs/kpis/")
    return kpis[kpi_id]


def criteria(kpi: dict) -> list[tuple[str, str, dict]]:
    """(dimension, criterion, spec) for every criterion of a rubric KPI, in file order."""
    return [(d, c, spec) for d, dim in kpi["dimensions"].items() for c, spec in dim["criteria"].items()]


def weights_for(kpi: dict, ticker: str) -> dict[str, float]:
    base = {d: spec["weight"] for d, spec in kpi["dimensions"].items()}
    return {**base, **((kpi.get("company_weights") or {}).get(ticker) or {})}


def public_view(kpi: dict) -> dict:
    """The definition as the API shows it."""
    return {k: v for k, v in kpi.items() if not k.startswith("_")}
