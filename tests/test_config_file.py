from __future__ import annotations

import importlib
import sys


def test_noesis_toml_overrides(tmp_path, monkeypatch):
    cfg = tmp_path / "noesis.toml"
    cfg.write_text("runs_dir = \"logs\"\ndirection_min_confidence = 0.75\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    # Restore the original session provider and class identities after the cold import.
    for name in list(sys.modules):
        if name.startswith("noesis"):
            monkeypatch.delitem(sys.modules, name)

    module = importlib.import_module("noesis")
    settings = module.get()
    assert settings["runs_dir"].endswith("logs")
    assert settings["direction_min_confidence"] == 0.75
