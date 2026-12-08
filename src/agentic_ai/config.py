from functools import lru_cache
from pathlib import Path

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[2]
PROMPTS_DIR = Path(__file__).resolve().parent / "prompts"
RAW_DIR = ROOT / "data" / "raw"
PROCESSED_DIR = ROOT / "data" / "processed"

load_dotenv(ROOT / ".env")


def load_dotenv_once() -> None:
    """.env is loaded when this module is imported; kept for callers that want to be explicit."""


def load_config(name: str) -> dict:
    with open(ROOT / "configs" / f"{name}.yaml", encoding="utf-8") as f:
        return yaml.safe_load(f)


@lru_cache(maxsize=None)
def cached_config(name: str) -> dict:
    """A config read once per process, for settings that don't change while it runs."""
    return load_config(name)


def company_details() -> dict[str, dict]:
    """Ticker -> {name, segment, former_names}, from configs/pipeline.yaml."""
    cfg = cached_config("pipeline")
    details = cfg.get("company_details") or {}
    return {t: {"name": t, "segment": None, **(details.get(t) or {})} for t in cfg["companies"]}


def load_prompt(filename: str) -> str:
    return (PROMPTS_DIR / filename).read_text(encoding="utf-8")
