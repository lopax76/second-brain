"""0.11.1: the MCP server's in-process graph caches are bounded (LRU). Before, a server bound to a
workspace kept every project graph it had ever loaded: +12 MB per project, never given back."""

from __future__ import annotations

import json

from second_brain import mcp_server, workspace


def _ws(tmp_path, n):
    root = tmp_path / "ws"
    for i in range(n):
        p = root / f"P{i:02d}"
        (p / "src").mkdir(parents=True)
        (p / "PROGETTO.md").write_text(f"# P{i}\n", encoding="utf-8")
        (p / "src" / "a.py").write_text("import os\n", encoding="utf-8")
    (root / workspace.WORKSPACE_FILE).write_text(json.dumps({"progetti": "auto", "memorie": []}),
                                                encoding="utf-8")
    return root


def test_the_graph_cache_keeps_at_most_max_grafi_projects(tmp_path, monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_MAX_GRAFI", "3")
    monkeypatch.setenv("SECOND_BRAIN_REFRESH_TTL", "150")
    mcp_server.clear_graph_cache()
    root = _ws(tmp_path, 6)
    progetti = [str((root / f"P{i:02d}").resolve()) for i in range(6)]
    for p in progetti:
        mcp_server._graph(p)
        assert len(mcp_server._GRAPH_CACHE) <= 3
    assert list(mcp_server._GRAPH_CACHE) == progetti[3:]


def test_a_recently_used_project_is_not_the_one_evicted(tmp_path, monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_MAX_GRAFI", "2")
    monkeypatch.setenv("SECOND_BRAIN_REFRESH_TTL", "150")
    mcp_server.clear_graph_cache()
    root = _ws(tmp_path, 3)
    a, b, c = (str((root / f"P{i:02d}").resolve()) for i in range(3))
    ga = mcp_server._graph(a)
    mcp_server._graph(b)
    assert mcp_server._graph(a) is ga          # a hit: a becomes the most recent
    mcp_server._graph(c)                        # evicts b, not a
    assert list(mcp_server._GRAPH_CACHE) == [a, c]
    assert mcp_server._graph(a) is ga


def test_an_evicted_project_is_loaded_again_from_its_store(tmp_path, monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_MAX_GRAFI", "1")
    monkeypatch.setenv("SECOND_BRAIN_REFRESH_TTL", "150")
    mcp_server.clear_graph_cache()
    root = _ws(tmp_path, 2)
    a, b = (str((root / f"P{i:02d}").resolve()) for i in range(2))
    ga = mcp_server._graph(a)
    mcp_server._graph(b)
    ga2 = mcp_server._graph(a)
    assert ga2 is not ga and set(ga2.nodes) == set(ga.nodes)


def test_the_stored_graph_cache_of_health_is_bounded_too(tmp_path, monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_MAX_GRAFI", "2")
    mcp_server.clear_graph_cache()
    root = _ws(tmp_path, 4)
    progetti = [str((root / f"P{i:02d}").resolve()) for i in range(4)]
    for p in progetti:
        mcp_server._graph(p)           # builds the store
        mcp_server._stored_graph(p)
    assert list(mcp_server._STORED) == progetti[2:]


def _grafo(n):
    from second_brain.model import Edge, EdgeType, Graph, Node, NodeType
    g = Graph(project="p")
    for i in range(n):
        g.add_node(Node(id=f"f{i}.py", type=NodeType.PROGRAM, label=f"f{i}.py", path=f"f{i}.py"))
    for i in range(n - 1):
        g.add_edge(Edge(source=f"f{i}.py", target=f"f{i + 1}.py", type=EdgeType.IMPORTS))
    return g


def test_the_focus_cache_is_bounded_by_the_values_it_holds(monkeypatch):
    """The 25/11/2026 shape: entries as large as the graph, 256 of them. Now the total is capped."""
    from second_brain import query
    monkeypatch.setenv("SECOND_BRAIN_FOCUS_VALORI", "1000")
    query.clear_focus_cache()
    g = _grafo(300)                      # each entry costs >= 300 values
    for i in range(20):
        query.focus(g, f"f{i}.py", budget_tokens=200)
        assert query._FOCUS_TOTAL <= 1000
    assert 1 <= len(query._FOCUS_CACHE) <= 3
    assert query._FOCUS_TOTAL == sum(query._FOCUS_COST.values())
    assert set(query._FOCUS_COST) == set(query._FOCUS_CACHE)


def test_an_entry_larger_than_the_whole_budget_is_not_kept(monkeypatch):
    from second_brain import query
    monkeypatch.setenv("SECOND_BRAIN_FOCUS_VALORI", "100")
    query.clear_focus_cache()
    res = query.focus(_grafo(300), "f1.py", budget_tokens=200)
    assert res["nodes"]                   # the answer is still given
    assert not query._FOCUS_CACHE and query._FOCUS_TOTAL == 0


def test_a_bad_value_falls_back_to_the_default(monkeypatch):
    monkeypatch.setenv("SECOND_BRAIN_MAX_GRAFI", "molti")
    assert mcp_server._max_grafi() == 8
    monkeypatch.setenv("SECOND_BRAIN_MAX_GRAFI", "0")
    assert mcp_server._max_grafi() == 1
