"""Work registry: who is working where, so two agents never overwrite each other (0.10).

Second Brain never writes the user's files; here it acts as the shared notice board between
agents (Claude Code, Codex, ...) working in the same workspace:

* an agent's work on a project is registered — explicitly (``inizia``, with an intent and the
  files it plans to touch) or implicitly, the first time it asks to write there;
* before every write the agent asks :func:`posso_scrivere`:
    - ``blocco``     the file was declared or already written by ANOTHER agent's active work;
    - ``attenzione`` another agent is active on the same project and the file is linked (one
                     hop in the project graph) to what that agent touched — or the file changed
                     on disk since this agent last touched it (someone else wrote it in between);
    - ``ok``         otherwise. The file is recorded as touched by the asking agent;
* a work ends with its owner process, with ``chiudi`` or with the end-of-session hook; a work with
  no sign of life expires by itself (see :func:`_alive`).

The registry is one JSON file in the workspace store, rewritten atomically under its own lock.
Projects are independent: work on project A never sees or blocks work on project B.

The identity of a work is (agent, session) (0.10.8): hooks always know the session, subagents
included, so a session's subagents are one work and two parallel executors are two. An empty
session is never a wildcard. A caller that cannot know its session (Claude Code's MCP server keeps
the id it was started with; the command line has none) is recognised by its agent process, and
only then the process counts as identity: otherwise it is just the owner's sign of life.

Every block, expiry and closure is appended to ``lavori-eventi.jsonl`` next to the registry.
"""

from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from second_brain import lock
from second_brain.workspace import Workspace, find_workspace

SCADENZA_MIN = 30           # silence allowed after a turn ended, or when the owner is unknown
SCADENZA_LUNGA_ORE = 12     # silence allowed to a live owner in the middle of a turn
REGISTRY_NAME = "lavori.json"
EVENTI_NAME = "lavori-eventi.jsonl"
EVENTI_MAX_BYTE = 5_000_000
# the agents' own processes: hooks and MCP servers both descend from them (measured, 07/11/2026)
AGENTI_EXE = ("codex.exe", "claude.exe")
# 0.10.9: the hooks wait for the registry lock less than Claude Code waits for them (hook-fine
# 15 s, hook-scrittura 20 s). With 30 s a hook stuck behind the lock was killed at its limit and
# the session showed a timeout warning (13 + 5 times on 20-21/11/2026); now it gives up, allows,
# and leaves a trace.
ATTESA_HOOK_S = 8.0
LENTO_S = 2.0  # a lock wait longer than this goes in the journal (to find who holds it)


def _registry_dir(anchor: Path) -> Path:
    ws = find_workspace(anchor)
    return ws.store_root if ws is not None else anchor / ".secondbrain"


def _now() -> float:
    return time.time()


def _stamp(t: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def _load(d: Path) -> dict[str, Any]:
    try:
        data = json.loads((d / REGISTRY_NAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or not isinstance(data.get("lavori"), list):
        data = {"lavori": []}
    return data


def _save(d: Path, data: dict[str, Any]) -> None:
    from second_brain.store import _atomic_write
    _atomic_write(d / REGISTRY_NAME, json.dumps(data, ensure_ascii=False, indent=1))


def _evento(d: Path, tipo: str, now: float, **campi: Any) -> None:
    """Append one line to the journal, under the registry lock. The journal is a diagnostic: its
    failure must never stop a write, so nothing it raises gets out."""
    try:
        f = d / EVENTI_NAME
        if f.exists() and f.stat().st_size > EVENTI_MAX_BYTE:
            f.replace(d / (EVENTI_NAME + ".1"))
        riga = {"ora": _stamp(now), "evento": tipo, **campi}
        with f.open("a", encoding="utf-8") as out:
            out.write(json.dumps(riga, ensure_ascii=False) + "\n")
    except OSError:
        pass


@contextlib.contextmanager
def _lucchetto(d: Path, chi: str, attesa: float = 30.0) -> Iterator[None]:
    """The registry lock, with the wait measured: a long wait is journaled with the holder seen."""
    t0 = time.monotonic()
    try:
        with lock.write_lock(d / "registro", blocking=True, timeout=attesa):
            atteso = time.monotonic() - t0
            if atteso >= LENTO_S:
                _evento(d, "attesa-lucchetto", _now(), chi=chi, secondi=round(atteso, 1))
            yield
    except lock.Busy as exc:
        _evento(d, "lucchetto-occupato", _now(), chi=chi, secondi=round(time.monotonic() - t0, 1),
                da=exc.holder)
        raise


def avvio_processo(pid: int) -> int | None:
    """Creation time of ``pid`` (Windows FILETIME), to tell it from a later process with the same
    pid. None when unknown: only ever a stricter check, never a requirement."""
    if os.name != "nt":
        return None
    import ctypes
    import ctypes.wintypes as w
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.OpenProcess.restype = w.HANDLE
    h = k.OpenProcess(0x1000, False, int(pid))
    if not h:
        return None
    try:
        tempi = [w.FILETIME() for _ in range(4)]
        if not k.GetProcessTimes(w.HANDLE(h), *[ctypes.byref(t) for t in tempi]):
            return None
        return (tempi[0].dwHighDateTime << 32) | tempi[0].dwLowDateTime
    finally:
        k.CloseHandle(w.HANDLE(h))


def _processo_vivo(pid: int, avvio: int | None = None) -> bool:
    """Is process ``pid`` still running? Unknown -> True (never drop a work by mistake)."""
    try:
        if os.name == "nt":
            import ctypes
            import ctypes.wintypes as w
            k = ctypes.WinDLL("kernel32", use_last_error=True)
            k.OpenProcess.restype = w.HANDLE
            h = k.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return ctypes.get_last_error() == 5  # access denied = exists; 87 = no such process
            try:
                code = ctypes.c_ulong()
                if not k.GetExitCodeProcess(w.HANDLE(h), ctypes.byref(code)):
                    return True
                if code.value != 259:  # STILL_ACTIVE
                    return False
            finally:
                k.CloseHandle(w.HANDLE(h))
            ora = avvio_processo(int(pid))
            return avvio is None or ora is None or ora == avvio  # the pid may have been reused
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except Exception:  # noqa: BLE001
        return True


def _antenati() -> list[tuple[int, str]]:
    """(pid, lowercase executable) of this process and its ancestors, nearest first. Windows only:
    elsewhere the owner stays unknown and a work falls back to the short expiry."""
    if os.name != "nt":
        return []
    import ctypes
    import ctypes.wintypes as w

    class _Voce(ctypes.Structure):
        _fields_ = [("dwSize", w.DWORD), ("cntUsage", w.DWORD), ("th32ProcessID", w.DWORD),
                    ("th32DefaultHeapID", ctypes.c_size_t), ("th32ModuleID", w.DWORD),
                    ("cntThreads", w.DWORD), ("th32ParentProcessID", w.DWORD),
                    ("pcPriClassBase", ctypes.c_long), ("dwFlags", w.DWORD),
                    ("szExeFile", ctypes.c_wchar * 260)]

    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateToolhelp32Snapshot.restype = w.HANDLE
    foto = k.CreateToolhelp32Snapshot(2, 0)  # TH32CS_SNAPPROCESS
    if foto in (None, w.HANDLE(-1).value):
        return []
    tutti: dict[int, tuple[int, str]] = {}
    try:
        e = _Voce()
        e.dwSize = ctypes.sizeof(_Voce)
        ok = k.Process32FirstW(w.HANDLE(foto), ctypes.byref(e))
        while ok:
            tutti[e.th32ProcessID] = (e.th32ParentProcessID, e.szExeFile.lower())
            ok = k.Process32NextW(w.HANDLE(foto), ctypes.byref(e))
    finally:
        k.CloseHandle(w.HANDLE(foto))
    out: list[tuple[int, str]] = []
    pid = os.getpid()
    while pid in tutti and not any(p == pid for p, _ in out):
        out.append((pid, tutti[pid][1]))
        pid = tutti[pid][0]
    return out


def proprietario() -> tuple[int | None, int | None]:
    """(pid, creation time) of the agent process this hook or MCP server descends from. A fresh
    server per subagent and a shared one both trace back to it. (None, None) when not found."""
    try:
        for pid, exe in _antenati():
            if exe in AGENTI_EXE:
                return pid, avvio_processo(pid)
    except Exception:  # noqa: BLE001 - only a sign of life: never stop a write for it
        pass
    return None, None


def _perche_finito(w: dict[str, Any], now: float) -> str | None:
    """Why a work is over (None = alive):

    closed; its owner process is gone; or silence longer than allowed. A live owner in the middle
    of a turn may stay silent for hours (a long test run), so 30 minutes without writes never
    frees the files of an executor at work. After its turn ended, or with no known owner, the
    short expiry applies; the long one is a cap for owners that hang without ending.
    """
    if w.get("chiuso") is not None:
        return "chiuso"
    if "pid_avvio" not in w:  # written by 0.10.7: its identity and owner mean something else
        return "formato precedente"
    pid = w.get("pid")
    if pid and not _processo_vivo(int(pid), w.get("pid_avvio")):
        return "processo finito"
    silenzio = now - float(w.get("battito", 0))
    breve = not pid or w.get("turno_finito") is not None
    if silenzio >= (SCADENZA_MIN * 60 if breve else SCADENZA_LUNGA_ORE * 3600):
        return "silenzio"
    return None


def _alive(w: dict[str, Any], now: float) -> bool:
    return _perche_finito(w, now) is None


def _pulisci(d: Path, data: dict[str, Any], now: float) -> None:
    """Drop the works that are over, recording why."""
    vivi = []
    for w in data["lavori"]:
        motivo = _perche_finito(w, now)
        if motivo is None:
            vivi.append(w)
        elif motivo != "chiuso":
            _evento(d, "scaduto", now, lavoro=w["id"], agente=w["agente"],
                    sessione=w.get("sessione", ""), motivo=motivo, file=len(w["toccati"]))
    data["lavori"] = vivi


def _project_key(path: Path, ws: Workspace | None) -> tuple[str, Path]:
    """(project id, project root) for a file or folder; the workspace root counts as 'superiore'."""
    if ws is not None:
        p = ws.project_of(path)
        if p is not None:
            return p.id, p.root
        return "superiore", ws.root
    # standalone: the nearest folder holding a .secondbrain store, else the folder itself
    for cand in (path, *path.parents):
        if (cand / ".secondbrain").is_dir():
            return cand.name, cand
    return path.parent.name, path.parent


def _rel(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return path.as_posix()


def _sig(path: Path) -> str | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return f"{st.st_size}:{st.st_mtime_ns}"


def _stesso(w: dict[str, Any], agente: str, sessione: str, pid: int | None = None) -> bool:
    """Same agent AND same session (0.10.8). Before, an empty session matched any other: an MCP
    call with no session joined another executor's work, and that executor's hook then refused the
    files of the first; a work born from the MCP merged all the executors in one. A missing session
    now matches only inside the same agent process, never across processes."""
    if w["agente"] != agente:
        return False
    sua = w.get("sessione", "")
    if sua and sessione:
        return sua == sessione
    if pid is not None and w.get("pid"):  # two callers without a session are two processes too
        return w["pid"] == pid
    return sua == sessione


def _mine(data: dict[str, Any], agente: str, progetto: str, now: float,
          sessione: str = "", pid: int | None = None) -> dict[str, Any] | None:
    for w in data["lavori"]:
        if _stesso(w, agente, sessione, pid) and w["progetto"] == progetto and _alive(w, now):
            return w
    return None


def _nuovo(agente: str, sessione: str, progetto: str, root: Path, intento: str, now: float,
           pid: int | None, avvio: int | None) -> dict[str, Any]:
    return {"id": uuid.uuid4().hex[:10], "agente": agente, "sessione": sessione,
            "progetto": progetto, "radice": str(root), "intento": intento,
            "dichiarati": [], "toccati": {}, "inizio": now, "battito": now, "chiuso": None,
            "pid": pid, "pid_avvio": avvio}


def _segnale(w: dict[str, Any], now: float, pid: int | None, avvio: int | None,
             sessione: str = "") -> None:
    """A sign of life: the turn is running again, and a work learns what it did not know."""
    w["battito"] = now
    w.pop("turno_finito", None)
    if pid and not w.get("pid"):
        w["pid"], w["pid_avvio"] = pid, avvio
    if sessione and not w.get("sessione"):
        w["sessione"] = sessione


def _neighbours(project_root: Path, rels: set[str]) -> set[str]:
    """Files one hop away (imports/references, both ways) from ``rels`` in the project graph."""
    from second_brain import store
    g = store.load_graph(project_root)
    if g is None or not rels:
        return set()
    out: set[str] = set()
    for e in g.edges:
        if e.type.value not in ("imports", "references", "calls"):
            continue
        if e.source in rels:
            out.add(e.target)
        if e.target in rels:
            out.add(e.source)
    return out - rels


def inizia(path: str | os.PathLike[str], agente: str, intento: str = "",
           file: list[str] | None = None, sessione: str = "",
           pid: int | None = None, avvio: int | None = None) -> dict[str, Any]:
    """Register (or refresh) ``agente``'s work on the project containing ``path``."""
    p = Path(path).resolve()
    ws = find_workspace(p)
    progetto, root = _project_key(p, ws)
    d = _registry_dir(p)
    now = _now()
    with lock.write_lock(d / "registro", blocking=True, timeout=30):
        data = _load(d)
        _pulisci(d, data, now)
        w = _mine(data, agente, progetto, now, sessione, pid)
        if w is None:
            w = _nuovo(agente, sessione, progetto, root, intento, now, pid, avvio)
            data["lavori"].append(w)
            _evento(d, "inizio", now, lavoro=w["id"], agente=agente, sessione=sessione,
                    progetto=progetto, intento=intento, pid=pid)
        if intento:
            w["intento"] = intento
        vivi = [o for o in data["lavori"] if o is not w and o["progetto"] == progetto]
        altrui = {f for o in vivi for f in [*o["dichiarati"], *o["toccati"]]}
        conflitti = set(w["dichiarati"]) & altrui
        for f in file or []:
            rel = _rel((root / f).resolve() if not Path(f).is_absolute() else Path(f).resolve(),
                       root)
            if rel in altrui:  # a contested file stays with who has it: never two holders
                conflitti.add(rel)
            elif rel not in w["dichiarati"]:
                w["dichiarati"].append(rel)
        _segnale(w, now, pid, avvio, sessione)
        _save(d, data)
    return {"lavoro": w["id"], "progetto": progetto,
            "altri_al_lavoro": [_describe(o) for o in vivi], "file_contesi": sorted(conflitti)}


def _describe(w: dict[str, Any]) -> dict[str, Any]:
    return {"lavoro": w["id"], "agente": w["agente"], "sessione": w.get("sessione", ""),
            "intento": w.get("intento", ""),
            "dal": _stamp(float(w["inizio"])), "ultimo_segnale": _stamp(float(w["battito"])),
            "file": sorted({*w["dichiarati"], *w["toccati"]})[:30]}


def _fuori(p: Path) -> dict[str, Any]:
    return {"esito": "ok", "progetto": "", "file": str(p),
            "motivo": ("fuori da ogni spazio di lavoro di Second Brain: "
                       "nessun controllo anti-collisione"),
            "altri_al_lavoro": []}


def posso_scrivere(path: str | os.PathLike[str], agente: str,
                   sessione: str = "", pid: int | None = None,
                   avvio: int | None = None, attesa: float = 30.0) -> dict[str, Any]:
    """May ``agente`` write ``path`` now? ``esito`` = ok | attenzione | blocco, with the reason.

    On ``ok``/``attenzione`` the file is recorded as touched by ``agente`` (its work on the project
    is created if needed). A ``blocco`` records nothing.
    The project graph (for the warning on linked files) is read AFTER the lock is released
    (0.10.9): loading it inside held the lock of every agent for the time of an 11 MB read.
    """
    p = Path(path).resolve()
    ws = find_workspace(p)
    if ws is None:
        # 0.10.4: outside every workspace there is no shared registry to check. Before, the
        # registry went to <file>/.secondbrain: an error on existing files and, for a new file, a
        # folder with the file's name that then blocked the real write (projects moved to P:).
        return _fuori(p)
    progetto, root = _project_key(p, ws)
    rel = _rel(p, root)
    d = _registry_dir(p)
    now = _now()
    with _lucchetto(d, f"posso_scrivere {agente}", attesa):
        data = _load(d)
        _pulisci(d, data, now)
        mio = _mine(data, agente, progetto, now, sessione, pid)
        # every other work counts, also of this process: a caller with no session owns one work
        altri = [w for w in data["lavori"] if w["progetto"] == progetto and w is not mio]

        for o in altri:
            if rel in o["toccati"] or rel in o["dichiarati"]:
                _evento(d, "blocco", now, file=rel, chi=agente, sessione=sessione,
                        lavoro=o["id"], di=o["agente"], sessione_di=o.get("sessione", ""))
                _save(d, data)
                return {"esito": "blocco", "progetto": progetto, "file": rel,
                        "motivo": (f"{rel} è in lavorazione da {o['agente']}"
                                   f" (lavoro {o['id']}, sessione"
                                   f" {o.get('sessione') or 'non nota'}, tua sessione"
                                   f" {sessione or 'non nota'},"
                                   f" intento: {o.get('intento') or 'non dichiarato'},"
                                   f" ultimo segnale {_stamp(float(o['battito']))})."
                                   " Coordinatevi o aspetta che chiuda il lavoro:"
                                   " non liberarlo da solo."),
                        "altri_al_lavoro": [_describe(o)]}

        avvisi: list[str] = []
        touched = {f for o in altri for f in [*o["toccati"], *o["dichiarati"]]}
        chi = ", ".join(sorted({o["agente"] for o in altri}))
        if mio is not None and mio["toccati"].get(rel):
            # the signature recorded AFTER this agent's last write (dopo_scrittura): if the file
            # moved since, someone else wrote it in between
            ora = _sig(p)
            if ora and ora != mio["toccati"][rel]:
                avvisi.append(f"{rel} è cambiato sul disco dopo la tua ultima modifica: "
                              "rileggilo prima di scrivere")

        if mio is None:
            mio = _nuovo(agente, sessione, progetto, root, "", now, pid, avvio)
            data["lavori"].append(mio)
            _evento(d, "inizio", now, lavoro=mio["id"], agente=agente, sessione=sessione,
                    progetto=progetto, pid=pid)
        # "" = touched, post-write signature not known yet (set by dopo_scrittura, if hooked)
        mio["toccati"].setdefault(rel, "")
        _segnale(mio, now, pid, avvio, sessione)
        _save(d, data)
    # outside the lock: read-only, and only a warning
    if touched and rel in _neighbours(root, touched):
        avvisi.insert(0, f"{rel} è collegato a file su cui sta lavorando {chi}: "
                         "controlla che le modifiche siano compatibili")
    return {"esito": "attenzione" if avvisi else "ok", "progetto": progetto, "file": rel,
            "motivo": "; ".join(avvisi),
            "altri_al_lavoro": [_describe(o) for o in altri]}


def dopo_scrittura(path: str | os.PathLike[str], agente: str, sessione: str = "") -> None:
    """Record the file's signature AFTER the agent wrote it (so a later change by someone else
    is recognisable). Called by a post-write hook; harmless if never called."""
    p = Path(path).resolve()
    ws = find_workspace(p)
    if ws is None:  # 0.10.4: nothing to record outside a workspace (see posso_scrivere)
        return
    progetto, root = _project_key(p, ws)
    d = _registry_dir(p)
    now = _now()
    with lock.write_lock(d / "registro", blocking=True, timeout=30):
        data = _load(d)
        mio = _mine(data, agente, progetto, now, sessione)
        if mio is None:
            return
        mio["toccati"][_rel(p, root)] = _sig(p) or ""
        _segnale(mio, now, None, None)
        _save(d, data)


def _della_sessione(data: dict[str, Any], agente: str, sessione: str, pid: int | None,
                    now: float) -> list[dict[str, Any]]:
    """The live works of a session, also those a caller without a session opened in its process:
    an MCP declaration not followed by a write is the session's work all the same."""
    miei = [w for w in data["lavori"] if _stesso(w, agente, sessione, pid) and _alive(w, now)]
    for w in miei:
        if sessione and not w.get("sessione"):
            w["sessione"] = sessione
    return miei


def fine_turno(path: str | os.PathLike[str], agente: str, sessione: str,
               pid: int | None = None, attesa: float = 30.0) -> dict[str, Any]:
    """The agent's turn ended (Stop hook): its works go on the short expiry, nothing is freed. The
    next write brings them back. An executor that exits frees its files with its process."""
    p = Path(path).resolve()
    if find_workspace(p) is None:
        return {"segnati": 0}
    d = _registry_dir(p)
    now = _now()
    with _lucchetto(d, f"fine_turno {agente}", attesa):
        data = _load(d)
        miei = _della_sessione(data, agente, sessione, pid, now)
        for w in miei:
            w["turno_finito"] = now
            w["battito"] = now
        if miei:
            _save(d, data)
    return {"segnati": len(miei)}


def turno_ripreso(path: str | os.PathLike[str], agente: str, sessione: str,
                  pid: int | None = None, attesa: float = 30.0) -> dict[str, Any]:
    """A new turn started (UserPromptSubmit hook): the agent may read and think for hours before
    its next write, and its works must not expire meanwhile."""
    p = Path(path).resolve()
    if find_workspace(p) is None:
        return {"ripresi": 0}
    d = _registry_dir(p)
    now = _now()
    with _lucchetto(d, f"turno_ripreso {agente}", attesa):
        data = _load(d)
        miei = _della_sessione(data, agente, sessione, pid, now)
        for w in miei:
            _segnale(w, now, None, None)
        if miei:
            _save(d, data)
    return {"ripresi": len(miei)}


def chiudi(path: str | os.PathLike[str], agente: str, sessione: str = "",
           pid: int | None = None) -> dict[str, Any]:
    """End ``agente``'s work on the project containing ``path``; returns what it touched."""
    p = Path(path).resolve()
    ws = find_workspace(p)
    progetto, _root = _project_key(p, ws)
    d = _registry_dir(p)
    now = _now()
    with lock.write_lock(d / "registro", blocking=True, timeout=30):
        data = _load(d)
        mio = _mine(data, agente, progetto, now, sessione, pid)
        if mio is None:
            return {"chiuso": False, "progetto": progetto}
        mio["chiuso"] = now
        _evento(d, "chiuso", now, lavoro=mio["id"], agente=agente, sessione=sessione,
                file=len(mio["toccati"]))
        _pulisci(d, data, now)
        _save(d, data)
    return {"chiuso": True, "progetto": progetto, "toccati": sorted(mio["toccati"])}


def chiudi_sessione(path: str | os.PathLike[str], agente: str, sessione: str,
                    pid: int | None = None, attesa: float = 30.0) -> dict[str, Any]:
    """End every work of ``agente`` in ``sessione`` in the workspace containing ``path`` (0.10.6).

    For the end-of-session hook, so that a finished session does not keep its files. Without a
    session id nothing is closed (it could free the files of another executor of the same agent).
    """
    p = Path(path).resolve()
    if not sessione or find_workspace(p) is None:
        return {"chiusi": 0}
    d = _registry_dir(p)
    now = _now()
    with _lucchetto(d, f"chiudi_sessione {agente}", attesa):
        data = _load(d)
        chiusi = _della_sessione(data, agente, sessione, pid, now)
        for w in chiusi:
            w["chiuso"] = now
            _evento(d, "chiuso", now, lavoro=w["id"], agente=agente, sessione=sessione,
                    file=len(w["toccati"]), motivo="fine sessione")
        _pulisci(d, data, now)
        _save(d, data)
    return {"chiusi": len(chiusi), "progetti": sorted({w["progetto"] for w in chiusi})}


def libera(path: str | os.PathLike[str], lavoro: str, motivo: str) -> dict[str, Any]:
    """Whoever coordinates the agents frees a work by hand; the journal keeps who and why."""
    if not motivo.strip():
        raise ValueError("per liberare un lavoro serve il motivo")
    p = Path(path).resolve()
    d = _registry_dir(p)
    now = _now()
    with lock.write_lock(d / "registro", blocking=True, timeout=30):
        data = _load(d)
        trovati = [w for w in data["lavori"] if w["id"] == lavoro]
        if not trovati:
            return {"liberato": False, "lavoro": lavoro}
        w = trovati[0]
        w["chiuso"] = now
        _evento(d, "liberato", now, lavoro=lavoro, agente=w["agente"],
                sessione=w.get("sessione", ""), file=len(w["toccati"]), motivo=motivo)
        _pulisci(d, data, now)
        _save(d, data)
    return {"liberato": True, "lavoro": lavoro, "toccati": sorted(w["toccati"])}


def diario(path: str | os.PathLike[str], ultimi: int = 30) -> list[dict[str, Any]]:
    """The last events of the journal, oldest first."""
    f = _registry_dir(Path(path).resolve()) / EVENTI_NAME
    try:
        righe = f.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for riga in righe[-ultimi:]:
        try:
            out.append(json.loads(riga))
        except ValueError:
            continue
    return out


def in_corso(path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """Every active work in the registry of the workspace containing ``path``."""
    p = Path(path).resolve()
    data = _load(_registry_dir(p))
    now = _now()
    return [{"progetto": w["progetto"], **_describe(w), "pid": w.get("pid"),
             "turno_finito": w.get("turno_finito") is not None,
             "file_totali": len({*w["dichiarati"], *w["toccati"]})}
            for w in data["lavori"] if _alive(w, now)]


__all__ = ["SCADENZA_LUNGA_ORE", "SCADENZA_MIN", "avvio_processo", "chiudi", "chiudi_sessione",
           "diario", "dopo_scrittura", "fine_turno", "in_corso", "inizia", "libera",
           "posso_scrivere", "proprietario", "turno_ripreso"]
