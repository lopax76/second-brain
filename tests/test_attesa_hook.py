# 0.10.9: gli hook rinunciano al lucchetto del registro prima del limite di Claude Code, lo dicono
# nel diario e non bloccano la sessione (misurato il 20-21/11/2026: hook-fine ucciso a 15 s).
import io
import json
import threading
import time
from pathlib import Path

import second_brain.lavori as lavori
from second_brain import cli, lock


def test_attesa_degli_hook_sotto_i_limiti_di_claude_code():
    # hook-fine ha 15 s, hook-scrittura 20 s nelle impostazioni di Claude Code
    assert lavori.ATTESA_HOOK_S < 15


def _spazio(tmp_path: Path) -> Path:
    from second_brain.workspace import WORKSPACE_FILE
    (tmp_path / WORKSPACE_FILE).write_text(json.dumps({"projects": []}), encoding="utf-8")
    return tmp_path


def test_hook_fine_rinuncia_e_annota(tmp_path, monkeypatch):
    ws = _spazio(tmp_path)
    d = lavori._registry_dir(ws)
    monkeypatch.setattr(lavori, "ATTESA_HOOK_S", 1.0)
    pronto, fine = threading.Event(), threading.Event()

    def tiene():
        with lock.write_lock(d / "registro", blocking=True, timeout=5):
            pronto.set()
            fine.wait(10)

    t = threading.Thread(target=tiene)
    t.start()
    pronto.wait(5)
    # msvcrt locks belong to the handle: a second open in the same process conflicts
    # exactly as another process would
    ingresso = {"cwd": str(ws), "session_id": "s1", "hook_event_name": "UserPromptSubmit"}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(ingresso)))
    t0 = time.monotonic()
    rc = cli.main(["hook-fine", "--agente", "claude-code"])
    durata = time.monotonic() - t0
    fine.set()
    t.join()
    assert rc == 0
    assert durata < 5, durata
    diario = (d / lavori.EVENTI_NAME).read_text(encoding="utf-8").splitlines()
    righe = [json.loads(r) for r in diario]
    assert any(r["evento"] == "lucchetto-occupato" and r["chi"].startswith("turno_ripreso")
               for r in righe)
