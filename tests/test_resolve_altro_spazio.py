r"""0.10.5: a server bound to one workspace (Documents) must also find the projects of the
workspace the agent works in (P:\Progetti), by name or from the working folder."""

from __future__ import annotations

import json
import os

import pytest

from second_brain import workspace
from second_brain.mcp_server import resolve_target


def _spazio(root, nomi):
    for n in nomi:
        (root / n).mkdir(parents=True)
        (root / n / "PROGETTO.md").write_text(f"# {n}\n", encoding="utf-8")
    (root / workspace.WORKSPACE_FILE).write_text(json.dumps({"memorie": []}), encoding="utf-8")


def test_a_project_of_the_agents_workspace_is_found(tmp_path, monkeypatch):
    doc, prog = tmp_path / "Documents", tmp_path / "Progetti"
    _spazio(doc, ["Alfa"])
    _spazio(prog, ["progetto-a"])
    monkeypatch.chdir(prog / "progetto-a")
    assert os.path.samefile(resolve_target(str(doc), "progetto-a"), prog / "progetto-a")
    assert os.path.samefile(resolve_target(str(doc), ""), prog / "progetto-a")
    assert os.path.samefile(resolve_target(str(doc), "Alfa"), doc / "Alfa")


def test_an_unknown_project_still_says_which_exist(tmp_path, monkeypatch):
    doc, prog = tmp_path / "Documents", tmp_path / "Progetti"
    _spazio(doc, ["Alfa"])
    _spazio(prog, ["progetto-a"])
    monkeypatch.chdir(prog / "progetto-a")
    with pytest.raises(ValueError, match="progetto-a"):
        resolve_target(str(doc), "inesistente")
