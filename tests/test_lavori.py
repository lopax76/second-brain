"""0.10: the work registry keeps two agents from overwriting each other."""

from __future__ import annotations

import json
import os
import time

from second_brain import freshness, lavori, workspace


def _ws(tmp_path):
    root = tmp_path / "Documents"
    for name in ("Alfa", "Beta"):
        (root / name).mkdir(parents=True)
        (root / name / "PROGETTO.md").write_text(f"# {name}\n", encoding="utf-8")
    (root / "Alfa" / "a.py").write_text("import b\n", encoding="utf-8")
    (root / "Alfa" / "b.py").write_text("X = 1\n", encoding="utf-8")
    (root / "Alfa" / "c.md").write_text("# c\n", encoding="utf-8")
    (root / workspace.WORKSPACE_FILE).write_text(json.dumps({"memorie": []}), encoding="utf-8")
    return root


def test_different_projects_never_block_each_other(tmp_path):
    root = _ws(tmp_path)
    assert lavori.posso_scrivere(root / "Alfa" / "a.py", "claude-code")["esito"] == "ok"
    assert lavori.posso_scrivere(root / "Beta" / "PROGETTO.md", "codex")["esito"] == "ok"


def test_the_same_file_is_blocked_for_the_other_agent(tmp_path):
    root = _ws(tmp_path)
    assert lavori.posso_scrivere(root / "Alfa" / "a.py", "claude-code")["esito"] == "ok"
    res = lavori.posso_scrivere(root / "Alfa" / "a.py", "codex")
    assert res["esito"] == "blocco" and "claude-code" in res["motivo"]
    # the agent that holds it is never blocked by itself
    assert lavori.posso_scrivere(root / "Alfa" / "a.py", "claude-code")["esito"] == "ok"


def test_declared_files_are_protected_before_being_touched(tmp_path):
    root = _ws(tmp_path)
    lavori.inizia(root / "Alfa", "codex", intento="refactor di c", file=["c.md"])
    res = lavori.posso_scrivere(root / "Alfa" / "c.md", "claude-code")
    assert res["esito"] == "blocco" and "refactor di c" in res["motivo"]


def test_a_linked_file_gets_a_warning_not_a_block(tmp_path):
    root = _ws(tmp_path)
    freshness.load_or_refresh(root / "Alfa")          # a.py imports b.py
    assert lavori.posso_scrivere(root / "Alfa" / "b.py", "codex")["esito"] == "ok"
    res = lavori.posso_scrivere(root / "Alfa" / "a.py", "claude-code")
    assert res["esito"] == "attenzione" and "codex" in res["motivo"]


def test_closing_a_work_frees_its_files(tmp_path):
    root = _ws(tmp_path)
    lavori.posso_scrivere(root / "Alfa" / "a.py", "codex")
    assert lavori.chiudi(root / "Alfa", "codex")["toccati"] == ["a.py"]
    assert lavori.posso_scrivere(root / "Alfa" / "a.py", "claude-code")["esito"] == "ok"


def test_an_abandoned_work_expires(tmp_path, monkeypatch):
    root = _ws(tmp_path)
    lavori.posso_scrivere(root / "Alfa" / "a.py", "codex")
    later = time.time() + (lavori.SCADENZA_MIN + 1) * 60
    monkeypatch.setattr(lavori, "_now", lambda: later)
    assert lavori.posso_scrivere(root / "Alfa" / "a.py", "claude-code")["esito"] == "ok"


def test_a_file_changed_by_someone_else_since_my_write_is_flagged(tmp_path):
    root = _ws(tmp_path)
    f = root / "Alfa" / "c.md"
    assert lavori.posso_scrivere(f, "claude-code")["esito"] == "ok"
    f.write_text("# c, scritto da claude\n", encoding="utf-8")
    lavori.dopo_scrittura(f, "claude-code")
    f.write_text("# c, riscritto da un editor esterno, piu' lungo\n", encoding="utf-8")
    os.utime(f, None)
    res = lavori.posso_scrivere(f, "claude-code")
    assert res["esito"] == "attenzione" and "rileggilo" in res["motivo"]


def test_my_own_write_is_never_flagged(tmp_path):
    root = _ws(tmp_path)
    f = root / "Alfa" / "c.md"
    lavori.posso_scrivere(f, "claude-code")
    f.write_text("# c bis\n", encoding="utf-8")
    lavori.dopo_scrittura(f, "claude-code")
    assert lavori.posso_scrivere(f, "claude-code")["esito"] == "ok"


def test_in_corso_lists_active_works_per_project(tmp_path):
    root = _ws(tmp_path)
    lavori.inizia(root / "Alfa", "codex", intento="test")
    lavori.inizia(root / "Beta", "claude-code", intento="docs")
    rows = {(r["progetto"], r["agente"]) for r in lavori.in_corso(root)}
    assert rows == {("alfa", "codex"), ("beta", "claude-code")}


def test_the_claude_code_hook_denies_a_contested_write(tmp_path):
    """End to end through the CLI, with the JSON Claude Code sends on stdin."""
    import subprocess
    import sys

    root = _ws(tmp_path)
    lavori.posso_scrivere(root / "Alfa" / "a.py", "codex")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "Edit", "session_id": "s1",
               "cwd": str(root / "Alfa"), "tool_input": {"file_path": "a.py"}}
    out = subprocess.run([sys.executable, "-m", "second_brain", "hook-scrittura"],
                         input=json.dumps(payload), capture_output=True, text=True, check=True)
    decision = json.loads(out.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert "codex" in decision["permissionDecisionReason"]

    payload["tool_input"] = {"file_path": str(root / "Alfa" / "c.md")}
    out = subprocess.run([sys.executable, "-m", "second_brain", "hook-scrittura"],
                         input=json.dumps(payload), capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""  # free file: allowed silently


def test_the_codex_hook_reads_every_file_of_an_apply_patch(tmp_path):
    """Codex sends ``apply_patch`` with the patch text in ``tool_input.command``."""
    import subprocess
    import sys

    root = _ws(tmp_path)
    lavori.posso_scrivere(root / "Alfa" / "b.py", "claude-code")
    patch = ("*** Begin Patch\n*** Update File: c.md\n@@\n-# c\n+# c2\n"
             "*** Update File: b.py\n@@\n-X = 1\n+X = 2\n*** End Patch\n")
    payload = {"hook_event_name": "PreToolUse", "tool_name": "apply_patch", "session_id": "x",
               "cwd": str(root / "Alfa"), "tool_input": {"command": patch}}
    out = subprocess.run([sys.executable, "-m", "second_brain", "hook-scrittura",
                          "--agente", "codex"],
                         input=json.dumps(payload), capture_output=True, text=True, check=True)
    decision = json.loads(out.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"           # b.py is Claude's: whole patch denied
    assert "claude-code" in decision["permissionDecisionReason"]

    payload["tool_input"] = {"command": "*** Begin Patch\n*** Add File: nuovo.md\n+# n\n"
                                        "*** End Patch\n"}
    out = subprocess.run([sys.executable, "-m", "second_brain", "hook-scrittura",
                          "--agente", "codex"],
                         input=json.dumps(payload), capture_output=True, text=True, check=True)
    assert out.stdout.strip() == ""
    rows = [r for r in lavori.in_corso(root) if r["agente"] == "codex"]
    assert rows and "nuovo.md" in json.dumps(rows)              # Codex's work is now registered


def test_patch_headers_are_parsed_including_moves():
    from second_brain.cli import _hook_targets
    patch = ("*** Begin Patch\n*** Update File: a/x.py\n*** Move to: a/y.py\n"
             "*** Delete File: z.md\n*** Add File: C:\\w\\n.md\n*** End Patch")
    assert _hook_targets({"command": patch}) == ["a/x.py", "a/y.py", "z.md", "C:\\w\\n.md"]
    assert _hook_targets({"file_path": "f.py"}) == ["f.py"]
    assert _hook_targets({"command": "ls -la"}) == []


def test_outside_any_workspace_nothing_is_created(tmp_path):
    """03/11/2026: a file outside every workspace (projects moved to P:) made the registry go to
    <file>/.secondbrain - an error for existing files and a folder named like a NEW file, which
    then could not be written. Outside a workspace there is no check and nothing on disk."""
    fuori = tmp_path / "P" / "Progetti" / "x"
    fuori.mkdir(parents=True)
    esistente = fuori / "PROGETTO.md"
    esistente.write_text("# x\n", encoding="utf-8")
    nuovo = fuori / "nuovo.ts"
    for f in (esistente, nuovo):
        res = lavori.posso_scrivere(f, "claude-code")
        assert res["esito"] == "ok" and "fuori" in res["motivo"]
        lavori.dopo_scrittura(f, "claude-code")
    assert not nuovo.exists()                      # no folder named like the new file
    assert esistente.is_file()
    assert not any(p.name == ".secondbrain" for p in tmp_path.rglob("*"))


def test_two_codex_executors_are_two_works(tmp_path):
    """0.10.6: parallel Codex executors (same agent name) protect their files from each other."""
    root = _ws(tmp_path)
    f = root / "Alfa" / "a.py"
    assert lavori.posso_scrivere(f, "codex", sessione="s1")["esito"] == "ok"
    assert lavori.posso_scrivere(f, "codex", sessione="s2")["esito"] == "blocco"
    assert lavori.posso_scrivere(f, "codex", sessione="s1")["esito"] == "ok"


def test_the_end_hook_frees_only_its_own_session(tmp_path, monkeypatch, capsys):
    """0.10.6: an executor that finished no longer keeps its files locked for 30 minutes."""
    import io

    from second_brain import cli
    root = _ws(tmp_path)
    a, b = root / "Alfa" / "a.py", root / "Alfa" / "b.py"
    assert lavori.posso_scrivere(a, "codex", sessione="s1")["esito"] == "ok"
    assert lavori.posso_scrivere(b, "codex", sessione="s2")["esito"] == "ok"
    evento = {"hook_event_name": "SessionEnd", "session_id": "s1", "cwd": str(root / "Alfa")}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(evento)))
    assert cli.main(["hook-fine", "--agente", "codex"]) == 0
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "ok"        # s1 freed
    assert lavori.posso_scrivere(b, "claude-code")["esito"] == "blocco"    # s2 still working
    # without a session id nothing is closed
    evento = {"hook_event_name": "SessionEnd", "cwd": str(root / "Alfa")}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(evento)))
    assert cli.main(["hook-fine", "--agente", "codex"]) == 0
    assert lavori.posso_scrivere(b, "claude-code")["esito"] == "blocco"


def test_a_work_ends_with_its_owner_process(tmp_path):
    """0.10.6: a work registered through the MCP server carries the server's pid; when the
    agent's session (and its server) is gone, its files are free at once."""
    import subprocess
    import sys
    root = _ws(tmp_path)
    f = root / "Alfa" / "a.py"
    figlio = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert lavori.posso_scrivere(f, "codex", pid=figlio.pid)["esito"] == "ok"
        assert lavori.posso_scrivere(f, "claude-code")["esito"] == "blocco"
    finally:
        figlio.kill()
        figlio.wait()
    assert lavori.posso_scrivere(f, "claude-code")["esito"] == "ok"
    # our own (living) process keeps its work
    assert lavori.posso_scrivere(root / "Alfa" / "b.py", "codex", pid=os.getpid())["esito"] == "ok"
    assert lavori.posso_scrivere(root / "Alfa" / "b.py", "claude-code")["esito"] == "blocco"


# --- 0.10.8: identita' esatta (agente, sessione); casi riprodotti il 07/11/2026 sulla 0.10.7 -----

def _registro(root):
    return json.loads((lavori._registry_dir(root / "Alfa") / "lavori.json")
                      .read_text(encoding="utf-8"))["lavori"]


def _eventi(root):
    return [e["evento"] for e in lavori.diario(root / "Alfa", 100)]


def test_a_declaration_never_joins_the_work_of_another_session(tmp_path):
    """The block of 06/11: D declared its work through the MCP and ended up in A's; then D's own
    hook refused D's files, with D's own intent in the message."""
    root = _ws(tmp_path)
    a, b = root / "Alfa" / "a.py", root / "Alfa" / "b.py"
    assert lavori.posso_scrivere(a, "codex", sessione="A")["esito"] == "ok"
    lavori.inizia(b, "codex", intento="corsia D", file=[str(b)], sessione="D")
    assert len(_registro(root)) == 2
    assert lavori.posso_scrivere(b, "codex", sessione="D")["esito"] == "ok"
    assert lavori.posso_scrivere(b, "codex", sessione="A")["esito"] == "blocco"
    assert next(w for w in _registro(root) if w["sessione"] == "A")["intento"] == ""


def test_an_empty_session_is_an_identity_not_a_wildcard(tmp_path):
    """The merge of 07/11: a work with no session held 39 files of A and 70 of D."""
    root = _ws(tmp_path)
    a, b = root / "Alfa" / "a.py", root / "Alfa" / "b.py"
    assert lavori.posso_scrivere(a, "codex")["esito"] == "ok"
    assert lavori.posso_scrivere(b, "codex", sessione="D")["esito"] == "ok"
    assert len(_registro(root)) == 2
    assert lavori.posso_scrivere(a, "codex", sessione="D")["esito"] == "blocco"
    assert lavori.posso_scrivere(b, "codex")["esito"] == "blocco"


def test_closing_only_touches_the_session_that_asks(tmp_path):
    root = _ws(tmp_path)
    a, b = root / "Alfa" / "a.py", root / "Alfa" / "b.py"
    lavori.posso_scrivere(a, "codex", sessione="A")
    lavori.posso_scrivere(b, "codex", sessione="D")
    assert lavori.chiudi(root / "Alfa", "codex", sessione="D")["chiuso"] is True
    assert lavori.chiudi(root / "Alfa", "codex", sessione="D")["chiuso"] is False
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "blocco"
    assert lavori.posso_scrivere(b, "claude-code")["esito"] == "ok"


def test_the_owner_ending_frees_only_its_own_work(tmp_path):
    """Before, the end of a subagent's MCP server dropped the protection of the whole lane."""
    import subprocess
    import sys
    root = _ws(tmp_path)
    a, b = root / "Alfa" / "a.py", root / "Alfa" / "b.py"
    figlio = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        lavori.posso_scrivere(a, "codex", sessione="A", pid=figlio.pid)
        lavori.posso_scrivere(b, "codex", sessione="D", pid=os.getpid())
    finally:
        figlio.kill()
        figlio.wait()
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "ok"
    assert lavori.posso_scrivere(b, "claude-code")["esito"] == "blocco"
    assert "scaduto" in _eventi(root)


def test_a_reused_pid_is_not_the_owner_any_more(tmp_path):
    root = _ws(tmp_path)
    a = root / "Alfa" / "a.py"
    vero = lavori.avvio_processo(os.getpid())
    if os.name != "nt":  # only Windows knows the creation time here
        return
    assert vero
    lavori.posso_scrivere(a, "codex", sessione="A", pid=os.getpid(), avvio=vero + 1)
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "ok"


def _sposta_orologio(monkeypatch, minuti):
    ora = time.time() + minuti * 60
    monkeypatch.setattr(lavori, "_now", lambda: ora)


def test_a_live_executor_keeps_its_files_through_a_long_silence(tmp_path, monkeypatch):
    """Defect of 07/11: 30 minutes without writes, during a long run, dropped the protection."""
    root = _ws(tmp_path)
    a = root / "Alfa" / "a.py"
    lavori.posso_scrivere(a, "codex", sessione="A", pid=os.getpid())
    _sposta_orologio(monkeypatch, 120)
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "blocco"
    _sposta_orologio(monkeypatch, lavori.SCADENZA_LUNGA_ORE * 60 + 1)  # a hung owner has a cap
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "ok"


def test_after_the_turn_the_short_expiry_applies_and_a_new_write_cancels_it(tmp_path, monkeypatch):
    root = _ws(tmp_path)
    a, b = root / "Alfa" / "a.py", root / "Alfa" / "b.py"
    lavori.posso_scrivere(a, "codex", sessione="A", pid=os.getpid())
    assert lavori.fine_turno(root / "Alfa", "codex", "A")["segnati"] == 1
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "blocco"  # not freed at once
    assert lavori.posso_scrivere(b, "codex", sessione="A", pid=os.getpid())["esito"] == "ok"
    _sposta_orologio(monkeypatch, 60)
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "blocco"  # working again
    lavori.fine_turno(root / "Alfa", "codex", "A")
    _sposta_orologio(monkeypatch, 60 + lavori.SCADENZA_MIN + 1)
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "ok"


def test_the_stop_hook_marks_the_turn_and_a_subagent_stop_does_not(tmp_path, monkeypatch):
    import io

    from second_brain import cli
    root = _ws(tmp_path)
    a = root / "Alfa" / "a.py"
    lavori.posso_scrivere(a, "codex", sessione="A", pid=os.getpid())

    def stop(**extra):
        ev = {"hook_event_name": "Stop", "session_id": "A", "cwd": str(root / "Alfa"), **extra}
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(ev)))
        assert cli.main(["hook-fine", "--agente", "codex"]) == 0
        return _registro(root)[0].get("turno_finito")

    assert stop(agent_id="sotto") is None
    assert stop() is not None
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "blocco"


def test_a_block_explains_itself_and_leaves_a_trace(tmp_path):
    root = _ws(tmp_path)
    a = root / "Alfa" / "a.py"
    lavori.posso_scrivere(a, "codex", sessione="A")
    lavoro = _registro(root)[0]["id"]
    res = lavori.posso_scrivere(a, "codex", sessione="D")
    assert res["esito"] == "blocco"
    assert lavoro in res["motivo"] and "sessione A" in res["motivo"]
    assert "tua sessione D" in res["motivo"] and "non liberarlo" in res["motivo"]
    ultimo = lavori.diario(root / "Alfa", 1)[0]
    assert ultimo["evento"] == "blocco" and ultimo["lavoro"] == lavoro and ultimo["sessione"] == "D"


def test_freeing_by_hand_needs_a_reason_and_is_recorded(tmp_path, capsys):
    from second_brain import cli
    root = _ws(tmp_path)
    a = root / "Alfa" / "a.py"
    lavori.posso_scrivere(a, "codex", sessione="A")
    lavoro = _registro(root)[0]["id"]
    assert cli.main(["lavori", "libera", lavoro, "--path", str(root / "Alfa")]) == 2
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "blocco"
    assert cli.main(["lavori", "libera", lavoro, "--path", str(root / "Alfa"),
                     "--motivo", "esecutore fermo"]) == 0
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "ok"
    riga = next(e for e in lavori.diario(root / "Alfa", 100) if e["evento"] == "liberato")
    assert riga["motivo"] == "esecutore fermo" and riga["lavoro"] == lavoro
    capsys.readouterr()
    assert cli.main(["lavori", "--path", str(root / "Alfa")]) == 0
    assert "file 1" in capsys.readouterr().out


def test_a_broken_journal_never_stops_a_write(tmp_path):
    root = _ws(tmp_path)
    (lavori._registry_dir(root / "Alfa")).mkdir(parents=True, exist_ok=True)
    (lavori._registry_dir(root / "Alfa") / lavori.EVENTI_NAME).mkdir()
    assert lavori.posso_scrivere(root / "Alfa" / "a.py", "codex", sessione="A")["esito"] == "ok"


def test_the_journal_rotates(tmp_path, monkeypatch):
    root = _ws(tmp_path)
    monkeypatch.setattr(lavori, "EVENTI_MAX_BYTE", 10)
    lavori.posso_scrivere(root / "Alfa" / "a.py", "codex", sessione="A")
    lavori.posso_scrivere(root / "Alfa" / "a.py", "codex", sessione="D")
    d = lavori._registry_dir(root / "Alfa")
    assert (d / (lavori.EVENTI_NAME + ".1")).exists()


def test_the_session_of_an_mcp_call_is_the_one_the_hooks_see(monkeypatch):
    """The shapes measured on 07/11/2026: Codex in `_meta` (a subagent gets the parent's session);
    Claude Code sends none, and is recognised by its process."""
    from types import SimpleNamespace
    mcp_server = __import__("second_brain.mcp_server", fromlist=["sessione_chiamata"])
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    meta = {"sessionId": "sess", "threadId": "sotto",
            "x-codex-turn-metadata": {"session_id": "sess", "thread_id": "sotto"}}
    assert mcp_server.sessione_chiamata(SimpleNamespace(meta=meta)) == "sess"
    solo_turno = {"x-codex-turn-metadata": {"session_id": "sess"}}
    assert mcp_server.sessione_chiamata(SimpleNamespace(meta=solo_turno)) == "sess"

    class Modello:  # mcp 1.x: a pydantic object under request_context
        def model_dump(self):
            return meta
    ctx = SimpleNamespace(request_context=SimpleNamespace(meta=Modello()))
    assert mcp_server.sessione_chiamata(ctx) == "sess"

    assert mcp_server.sessione_chiamata(SimpleNamespace(meta=None)) == ""
    monkeypatch.setenv("CLAUDE_CODE_SESSION_ID", "vecchia")
    claude = SimpleNamespace(meta={"claudecode/toolUseId": "toolu_1", "progressToken": 2})
    monkeypatch.setattr(lavori, "proprietario", lambda: (123, 456))
    assert mcp_server.chi_chiama(claude) == {"sessione": "", "pid": 123, "avvio": 456}
    monkeypatch.setattr(lavori, "proprietario", lambda: (None, None))
    assert mcp_server.chi_chiama(claude)["sessione"] == "vecchia"
    monkeypatch.setattr(lavori, "proprietario", lambda: (123, 456))
    assert mcp_server.chi_chiama(SimpleNamespace(meta=meta))["sessione"] == "sess"


def test_a_caller_without_session_is_its_own_process_and_only_that(tmp_path):
    """Claude Code's MCP server and the command line know no session; the hook does. After /clear
    the server would still say the old one and refuse what the hook registered, or the reverse."""
    root = _ws(tmp_path)
    a, b = root / "Alfa" / "a.py", root / "Alfa" / "b.py"
    mio = os.getpid()
    assert lavori.posso_scrivere(a, "claude-code", pid=mio)["esito"] == "ok"
    assert lavori.posso_scrivere(a, "claude-code", sessione="S2", pid=mio)["esito"] == "ok"
    assert len(_registro(root)) == 1 and _registro(root)[0]["sessione"] == "S2"
    assert lavori.posso_scrivere(b, "claude-code", pid=mio)["esito"] == "ok"
    assert lavori.chiudi(root / "Alfa", "claude-code", pid=mio)["chiuso"] is True
    # another process with no session is someone else
    lavori.posso_scrivere(a, "claude-code", sessione="S3", pid=mio)
    assert lavori.posso_scrivere(a, "claude-code", pid=mio + 1)["esito"] == "blocco"


def test_two_known_sessions_stay_two_even_in_one_process(tmp_path):
    root = _ws(tmp_path)
    a = root / "Alfa" / "a.py"
    assert lavori.posso_scrivere(a, "codex", sessione="A", pid=os.getpid())["esito"] == "ok"
    assert lavori.posso_scrivere(a, "codex", sessione="B", pid=os.getpid())["esito"] == "blocco"


def test_works_written_by_the_old_version_do_not_survive(tmp_path):
    """0.10.7 stored the pid of an MCP server and an empty session: they would block the new works
    of the same executor, and for hours."""
    root = _ws(tmp_path)
    a = root / "Alfa" / "a.py"
    d = lavori._registry_dir(root / "Alfa")
    d.mkdir(parents=True, exist_ok=True)
    vecchio = {"id": "vecchio", "agente": "codex", "sessione": "", "progetto": "alfa",
               "radice": str(root / "Alfa"), "intento": "", "dichiarati": [],
               "toccati": {"a.py": ""},
               "inizio": time.time(), "battito": time.time(), "chiuso": None, "pid": os.getpid()}
    (d / lavori.REGISTRY_NAME).write_text(json.dumps({"lavori": [vecchio]}), encoding="utf-8")
    assert lavori.posso_scrivere(a, "codex", sessione="A")["esito"] == "ok"
    assert [w["sessione"] for w in _registro(root)] == ["A"]
    assert "scaduto" in _eventi(root)


def test_a_new_turn_without_writes_keeps_the_files(tmp_path, monkeypatch):
    import io

    from second_brain import cli
    root = _ws(tmp_path)
    a = root / "Alfa" / "a.py"
    lavori.posso_scrivere(a, "codex", sessione="A", pid=os.getpid())
    lavori.fine_turno(root / "Alfa", "codex", "A")
    ev = {"hook_event_name": "UserPromptSubmit", "session_id": "A", "cwd": str(root / "Alfa")}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(ev)))
    assert cli.main(["hook-fine", "--agente", "codex"]) == 0
    assert "turno_finito" not in _registro(root)[0]
    _sposta_orologio(monkeypatch, lavori.SCADENZA_MIN + 30)
    assert lavori.posso_scrivere(a, "claude-code")["esito"] == "blocco"


def test_a_contested_declaration_leaves_the_file_to_who_has_it(tmp_path):
    """Both sides used to be refused: the declaration went through and reported the conflict."""
    root = _ws(tmp_path)
    a = root / "Alfa" / "a.py"
    lavori.posso_scrivere(a, "codex", sessione="A")
    res = lavori.inizia(root / "Alfa", "codex", file=[str(a)], sessione="B")
    assert res["file_contesi"] == ["a.py"]
    assert lavori.posso_scrivere(a, "codex", sessione="A")["esito"] == "ok"
    assert lavori.posso_scrivere(a, "codex", sessione="B")["esito"] == "blocco"


# --- 0.10.8, seconda revisione: gli scenari riprodotti dal revisore ------------------------------

def test_two_callers_without_a_session_in_two_processes_are_two_works(tmp_path):
    root = _ws(tmp_path)
    a = root / "Alfa" / "a.py"
    assert lavori.posso_scrivere(a, "claude-code", pid=os.getpid())["esito"] == "ok"
    assert lavori.posso_scrivere(a, "claude-code", pid=os.getpid() + 1)["esito"] == "blocco"
    assert len(_registro(root)) == 1


def test_a_caller_without_session_owns_one_work_in_a_shared_process(tmp_path):
    root = _ws(tmp_path)
    a, b = root / "Alfa" / "a.py", root / "Alfa" / "b.py"
    mio = os.getpid()
    lavori.posso_scrivere(a, "codex", sessione="A", pid=mio)
    lavori.posso_scrivere(b, "codex", sessione="B", pid=mio)
    assert lavori.inizia(root / "Alfa", "codex", file=[str(b)], pid=mio)["file_contesi"] == ["b.py"]
    assert lavori.posso_scrivere(b, "codex", pid=mio)["esito"] == "blocco"
    assert lavori.posso_scrivere(b, "codex", sessione="B", pid=mio)["esito"] == "ok"


def test_the_session_hooks_reach_a_work_opened_without_a_session(tmp_path, monkeypatch):
    """Claude Code's MCP opens a work with no session and nothing is written: the turn hooks and
    the end of the session must still find it."""
    root = _ws(tmp_path)
    a, b = root / "Alfa" / "a.py", root / "Alfa" / "b.py"
    mio = os.getpid()
    lavori.inizia(root / "Alfa", "claude-code", file=[str(a)], pid=mio)
    assert lavori.fine_turno(root / "Alfa", "claude-code", "S", mio)["segnati"] == 1
    assert _registro(root)[0]["sessione"] == "S"
    assert lavori.turno_ripreso(root / "Alfa", "claude-code", "S", mio)["ripresi"] == 1
    assert "turno_finito" not in _registro(root)[0]
    lavori.inizia(root / "Alfa", "codex", file=[str(b)], pid=mio)
    assert lavori.chiudi_sessione(root / "Alfa", "claude-code", "S", mio)["chiusi"] == 1
    assert lavori.posso_scrivere(a, "codex", pid=mio)["esito"] == "ok"
