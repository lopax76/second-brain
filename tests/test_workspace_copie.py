"""0.11: working copies as projects (wildcards in `aggiungi`) and folders kept out of every graph
(`escludi_ovunque`). The case: P:\\Progetti on 25/11/2026 — 1.1 million files in the superior graph,
53 % in `.local` result folders, the rest mostly 117 working copies of one repository."""

from __future__ import annotations

import json
import os
import time

from second_brain import freshness, indexer, lavori, store, workspace

VECCHIO = time.time() - 3600  # folder times far from "now": the workspace cache may trust them


def _scrivi(p, testo="x\n"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(testo, encoding="utf-8")


def _copia(base):
    """A working copy of a repository: a `.git` FILE, code, and a heavy `.local` result folder."""
    _scrivi(base / ".git", "gitdir: altrove\n")
    _scrivi(base / "src" / "main.py", "import os\n")
    _scrivi(base / "README.md", "# copia\n")
    for i in range(5):
        _scrivi(base / ".local" / "letture-sql" / f"r{i}.json", "{}\n")


def _ws(tmp_path, **cfg):
    root = tmp_path / "Progetti"
    _scrivi(root / "Vero" / "PROGETTO.md", "# Vero\n")
    _scrivi(root / "Vero" / ".local" / "esito.json", "{}\n")
    _scrivi(root / "nota.md", "# nota\n")
    for c in ("INT-1", "AGE-2"):
        _copia(root / "corsie-2026-11-20" / c / "app-esempio")
    _copia(root / "i2-mod" / "app-esempio")
    _copia(root / "i2-mod-b" / "app-esempio")
    _scrivi(root / "corsie-2026-11-20" / ".nascosta" / "x.md")
    data = {"progetti": "auto", "memorie": [], **cfg}
    (root / workspace.WORKSPACE_FILE).write_text(json.dumps(data), encoding="utf-8")
    for d in (root, root / "corsie-2026-11-20"):
        os.utime(d, (VECCHIO, VECCHIO))
    return root


def test_wildcards_in_aggiungi_make_each_working_copy_a_project(tmp_path):
    root = _ws(tmp_path, aggiungi=["corsie-*/*", "i2-mod*", "manca-*/*", "Vero"])
    ws = workspace.find_workspace(root)
    assert [p.rel for p in ws.projects] == [
        "Vero", "corsie-2026-11-20/AGE-2", "corsie-2026-11-20/INT-1", "i2-mod", "i2-mod-b"]
    # hidden folders never match a wildcard; a pattern with no match is no error
    assert not any(".nascosta" in p.rel for p in ws.projects)
    assert ws.project_of(root / "corsie-2026-11-20" / "INT-1" / "app-esempio" / "a.py").id \
        == "corsie-2026-11-20-int-1"
    assert store.store_dir(root / "corsie-2026-11-20" / "INT-1") == \
        root / ".secondbrain" / "progetti" / "corsie-2026-11-20-int-1"


def test_an_excluded_folder_is_not_a_project_even_if_a_pattern_matches_it(tmp_path):
    root = _ws(tmp_path, aggiungi=["i2-mod*"], escludi=["i2-mod-b"])
    assert [p.rel for p in workspace.find_workspace(root).projects] == ["Vero", "i2-mod"]


def test_escludi_ovunque_prunes_the_folder_in_the_superior_and_in_every_project(tmp_path):
    root = _ws(tmp_path, aggiungi=["corsie-*/*"], escludi_ovunque=[".local"])
    sup = indexer.iter_files(root, [])
    assert "nota.md" in sup
    assert not any(r.startswith("corsie-2026-11-20/INT-1") for r in sup)   # its own project
    assert not any("/.local/" in "/" + r for r in sup)                     # i2-mod's .local too
    copia = indexer.iter_files(root / "corsie-2026-11-20" / "INT-1", [])
    # the working copy's `.git` FILE is a file like any other (as before 0.11)
    assert sorted(copia) == ["app-esempio/.git", "app-esempio/README.md",
                             "app-esempio/src/main.py"]
    vero = indexer.iter_files(root / "Vero", [])
    assert vero == ["PROGETTO.md"]


def test_without_the_new_keys_nothing_changes(tmp_path):
    root = _ws(tmp_path)
    ws = workspace.find_workspace(root)
    assert [p.rel for p in ws.projects] == ["Vero"]
    assert ws.skip_names == frozenset()
    sup = indexer.iter_files(root, [])
    assert "corsie-2026-11-20/INT-1/app-esempio/.local/letture-sql/r0.json" in sup
    assert indexer.iter_files(root / "Vero", []) == [".local/esito.json", "PROGETTO.md"]


def test_a_name_with_a_slash_is_not_a_folder_name_and_is_ignored(tmp_path):
    root = _ws(tmp_path, escludi_ovunque=["/.local/", "a/b", ""])
    assert workspace.find_workspace(root).skip_names == frozenset({".local"})


def test_a_new_working_copy_becomes_a_project_without_touching_the_workspace_file(tmp_path):
    root = _ws(tmp_path, aggiungi=["corsie-*/*"])
    primo = workspace.find_workspace(root)
    assert workspace.find_workspace(root) is primo        # nothing moved: served from the cache
    _copia(root / "corsie-2026-11-20" / "NUOVA-1" / "app-esempio")
    rels = [p.rel for p in workspace.find_workspace(root).projects]
    assert "corsie-2026-11-20/NUOVA-1" in rels
    # a whole new batch folder too (it changes the root's listing)
    _copia(root / "corsie-2026-12-01" / "X-1" / "app-esempio")
    assert "corsie-2026-12-01/X-1" in [p.rel for p in workspace.find_workspace(root).projects]


def test_an_archived_working_copy_stops_being_a_project(tmp_path):
    import shutil
    root = _ws(tmp_path, aggiungi=["corsie-*/*"])
    assert "corsie-2026-11-20/AGE-2" in [p.rel for p in workspace.find_workspace(root).projects]
    shutil.rmtree(root / "corsie-2026-11-20" / "AGE-2")
    assert "corsie-2026-11-20/AGE-2" not in [p.rel for p in
                                             workspace.find_workspace(root).projects]


def test_auto_sees_a_new_top_level_project_without_editing_the_file(tmp_path):
    root = _ws(tmp_path)
    assert [p.rel for p in workspace.find_workspace(root).projects] == ["Vero"]
    _scrivi(root / "Nuovo" / "CLAUDE.md", "# Nuovo\n")
    assert [p.rel for p in workspace.find_workspace(root).projects] == ["Nuovo", "Vero"]


def test_adding_escludi_ovunque_refreshes_an_existing_project_graph(tmp_path, monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_REFRESH_TTL", "0")
    root = _ws(tmp_path, aggiungi=["corsie-*/*"])
    copia = root / "corsie-2026-11-20" / "INT-1"
    g = freshness.load_or_refresh(copia)
    assert any("/.local/" in n for n in g.nodes)
    wf = root / workspace.WORKSPACE_FILE
    data = json.loads(wf.read_text(encoding="utf-8"))
    data["escludi_ovunque"] = [".local"]
    wf.write_text(json.dumps(data), encoding="utf-8")
    g2 = freshness.load_or_refresh(copia)
    assert not any("/.local/" in n for n in g2.nodes)
    assert "app-esempio/src/main.py" in g2.nodes


def test_the_superior_graph_keeps_general_files_and_one_node_per_copy(tmp_path, monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_REFRESH_TTL", "0")
    root = _ws(tmp_path, aggiungi=["corsie-*/*", "i2-mod*"], escludi_ovunque=[".local"])
    sup = freshness.load_or_refresh(root)
    assert "nota.md" in sup.nodes
    assert {"progetto:corsie-2026-11-20-int-1", "progetto:i2-mod"} <= set(sup.nodes)
    copie = ("corsie-2026-11-20/INT-1/", "corsie-2026-11-20/AGE-2/", "i2-mod/", "i2-mod-b/")
    assert not any(n.startswith(copie) for n in sup.nodes)
    # what belongs to no copy stays in the superior (here a hidden folder next to the copies)
    assert "corsie-2026-11-20/.nascosta/x.md" in sup.nodes


def test_writes_in_a_working_copy_are_registered_on_that_copy(tmp_path):
    root = _ws(tmp_path, aggiungi=["corsie-*/*"])
    f = root / "corsie-2026-11-20" / "INT-1" / "app-esempio" / "src" / "main.py"
    res = lavori.posso_scrivere(f, "codex", sessione="s1")
    assert res["esito"] == "ok" and res["progetto"] == "corsie-2026-11-20-int-1"
    assert res["file"] == "app-esempio/src/main.py"
    altro = lavori.posso_scrivere(f, "codex", sessione="s2")
    assert altro["esito"] == "blocco"
    # the same path in another copy is another file of another project
    g = root / "corsie-2026-11-20" / "AGE-2" / "app-esempio" / "src" / "main.py"
    assert lavori.posso_scrivere(g, "codex", sessione="s2")["esito"] == "ok"
