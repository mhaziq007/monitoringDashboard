"""Settings are WYRMWATCH_*; installs from before the rename still set HOMELAB_*."""

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).parents[1]


def load(folder):
    spec = importlib.util.spec_from_file_location(f"envvars_{folder}", ROOT / folder / "envvars.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("folder", ["agent", "backend"])
def test_new_name_old_name_then_default(folder, monkeypatch):
    env = load(folder).env
    monkeypatch.delenv("WYRMWATCH_INTERVAL", raising=False)
    monkeypatch.delenv("HOMELAB_INTERVAL", raising=False)
    assert env("INTERVAL", "5") == "5"
    monkeypatch.setenv("HOMELAB_INTERVAL", "10")
    assert env("INTERVAL", "5") == "10"
    monkeypatch.setenv("WYRMWATCH_INTERVAL", "15")
    assert env("INTERVAL", "5") == "15"
    monkeypatch.setenv("WYRMWATCH_INTERVAL", "")
    assert env("INTERVAL", "5") == ""


def test_agent_and_backend_copies_match():
    assert (ROOT / "agent/envvars.py").read_text() == (ROOT / "backend/envvars.py").read_text()
