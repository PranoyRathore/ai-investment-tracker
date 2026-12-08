from agentic_ai.config import load_config


def test_configs_load():
    assert "extract" in load_config("extraction")["stages"]
    assert "embedding" in load_config("ingestion")
