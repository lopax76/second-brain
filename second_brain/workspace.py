"""The workspace: one folder holding many projects, and the graph hierarchy over it (0.10).

A workspace is a directory with a ``.secondbrain-workspace.json`` file (``second-brain workspace
init`` writes one). Under it:

* every **project** (a top-level folder carrying a project marker, or one listed explicitly) has
  its OWN graph and store, ``<ws>/.secondbrain/progetti/<id>/``, with its own write lock — so two
  agents working on two projects never touch each other's graph;
* the **superior graph** lives in ``<ws>/.secondbrain/superiore/``: one node per project, every
  file that belongs to no project (the general memory: notes, instructions, tools, reports), the
  agents' memory files (Claude Code, Codex), and the links between all of them.

The workspace file is plain JSON, every key optional::

    {
      "progetti": "auto",                 // or a list: ["web-app", "docs-site", ...]
      "aggiungi": ["Maestro/tools", "corsie-*/*"],   // extra project roots (also nested ones);
                                          // `*` `?` `[..]` per path segment (0.11)
      "escludi":  ["old-archive", "Pictures"],   // never indexed at all
      "escludi_ovunque": [".local"],      // folder NAMES never walked, in every graph (0.11)
      "memorie":  ["~/.claude/CLAUDE.md", "~/.claude/projects/*/memory/*.md",
                   "~/.codex/memories/**/*.md", "~/.codex/AGENTS.md"]
    }

``aggiungi`` patterns are re-read when a folder they list changes (a new working copy appears, an
old one is archived), and so is ``"auto"``: no edit of the workspace file and no server restart.

Everything here is read-only on the user's files; only the store under ``.secondbrain`` is written.
"""

from __future__ import annotations

import fnmatch
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

WORKSPACE_FILE = ".secondbrain-workspace.json"
STORE_DIRNAME = ".secondbrain"

# What makes a top-level folder a project when "progetti" is "auto".
PROJECT_MARKERS = (".git", "PROGETTO.md", "CLAUDE.md", "AGENTS.md", "pyproject.toml",
                   "package.json", "project.godot", "Cargo.toml", "go.mod")

DEFAULT_MEMORY = (
    "~/.claude/CLAUDE.md",
    "~/.claude/projects/*/memory/*.md",
    "~/.codex/AGENTS.md",
    "~/.codex/memories/**/*.md",
    "~/.agents/AGENTS.md",
)


def slug(name: str) -> str:
    """A stable, filesystem-safe project id from a folder path: «Second Brain» -> «second-brain»."""
    s = re.sub(r"[^a-z0-9]+", "-", name.lower().replace("\\", "/").replace("/", "--")).strip("-")
    return s or "progetto"


@dataclass(frozen=True)
class Project:
    id: str
    rel: str           # POSIX path relative to the workspace root
    root: Path

    @property
    def name(self) -> str:
        return self.rel.rsplit("/", 1)[-1]


@dataclass
class Workspace:
    root: Path
    projects: list[Project] = field(default_factory=list)
    exclude: list[str] = field(default_factory=list)    # POSIX rel dirs, never indexed
    memory: list[str] = field(default_factory=list)     # glob patterns (may start with ~)
    # 0.11: folder names never walked in ANY graph of the workspace (superior and projects), e.g.
    # ".local" result folders that a project's own nested .gitignore excludes but SB never reads.
    skip_names: frozenset[str] = frozenset()
    # 0.11: folders whose LISTING decided the project set ("auto", wildcard `aggiungi`): when one
    # of them changes, the workspace is read again (see find_workspace).
    watched: tuple[str, ...] = ()

    # --- stores -----------------------------------------------------------------------------
    @property
    def store_root(self) -> Path:
        return self.root / STORE_DIRNAME

    def project_store(self, p: Project) -> Path:
        return self.store_root / "progetti" / p.id

    @property
    def superior_store(self) -> Path:
        return self.store_root / "superiore"

    # --- lookups ----------------------------------------------------------------------------
    def project_at(self, path: str | os.PathLike[str]) -> Project | None:
        """The project whose ROOT is exactly ``path``."""
        p = Path(path).resolve()
        for pr in self.projects:
            if pr.root == p:
                return pr
        return None

    def project_of(self, path: str | os.PathLike[str]) -> Project | None:
        """The deepest project containing ``path`` (a file or folder), or None."""
        p = Path(path).resolve()
        best: Project | None = None
        for pr in self.projects:
            if p == pr.root or pr.root in p.parents:
                if best is None or len(pr.root.parts) > len(best.root.parts):
                    best = pr
        return best

    def project_by_id(self, ident: str) -> Project | None:
        key = slug(ident)
        for pr in self.projects:
            if pr.id == key or pr.rel == ident or pr.name == ident:
                return pr
        return None

    def pruned_dirs(self) -> set[str]:
        """POSIX rel dirs the SUPERIOR walk must skip: projects (own graphs) and exclusions."""
        return {p.rel for p in self.projects} | set(self.exclude)

    def memory_files(self) -> list[Path]:
        """The agents' memory files that exist now, sorted, de-duplicated."""
        out: set[Path] = set()
        for pat in self.memory:
            pat = os.path.expanduser(pat)
            base, _, rest = pat.partition("*")
            if not rest:  # a plain file
                if os.path.isfile(pat):
                    out.add(Path(pat).resolve())
                continue
            anchor = Path(base).parent if not base.endswith(("/", "\\")) else Path(base)
            if not anchor.is_dir():
                continue
            rel_pat = Path(pat).relative_to(anchor).as_posix()
            for f in anchor.glob(rel_pat):
                if f.is_file():
                    out.add(f.resolve())
        return sorted(out)


def detect_projects(root: Path, exclude: set[str] | None = None) -> list[str]:
    """Top-level folders carrying a project marker (not hidden, not a junction/symlink)."""
    exclude = exclude or set()
    found: list[str] = []
    try:
        entries = sorted(os.scandir(root), key=lambda e: e.name.lower())
    except OSError:
        return found
    for e in entries:
        hidden = e.name.startswith((".", "_"))
        if hidden or e.name in exclude or not e.is_dir(follow_symlinks=False):
            continue
        try:
            if e.is_junction() or e.is_symlink():  # Windows junctions: Immagini, Musica, Video
                continue
        except (AttributeError, OSError):
            pass
        if any((Path(e.path) / m).exists() for m in PROJECT_MARKERS):
            found.append(e.name)
    return found


def _read_config(root: Path) -> dict:
    try:
        data = json.loads((root / WORKSPACE_FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


_WILD = re.compile(r"[*?\[]")


def _real_dirs(folder: Path) -> list[os.DirEntry[str]]:
    """Visible sub-folders of ``folder`` (not hidden, not a junction/symlink), sorted by name."""
    try:
        entries = sorted(os.scandir(folder), key=lambda e: e.name)
    except OSError:
        return []
    out = []
    for e in entries:
        if e.name.startswith(".") or not e.is_dir(follow_symlinks=False):
            continue
        try:
            if e.is_junction() or e.is_symlink():
                continue
        except (AttributeError, OSError):
            pass
        out.append(e)
    return out


def expand_pattern(root: Path, pattern: str) -> tuple[list[str], list[Path]]:
    """``aggiungi`` entry -> (matching folders as POSIX rel paths, folders listed to find them).

    Segment by segment: a segment with ``*`` ``?`` ``[..]`` is matched (fnmatchcase, so the same
    on every platform) against the visible sub-folders, a plain one is just joined. ``**`` is not
    supported. Hidden folders never match a wildcard. A plain entry is returned as is (it is
    checked for existence by the caller), with nothing listed.
    """
    parts = [s for s in pattern.strip("/").replace("\\", "/").split("/") if s]
    if not parts or not any(_WILD.search(s) for s in parts):
        return ["/".join(parts)] if parts else [], []
    level: list[tuple[Path, str]] = [(root, "")]
    listed: list[Path] = []
    for seg in parts:
        nxt: list[tuple[Path, str]] = []
        for folder, rel in level:
            if _WILD.search(seg):
                listed.append(folder)
                for e in _real_dirs(folder):
                    if fnmatch.fnmatchcase(e.name, seg):
                        nxt.append((Path(e.path), rel + e.name))
            elif (folder / seg).is_dir():
                nxt.append((folder / seg, rel + seg))
        level = [(f, r + "/") for f, r in nxt]
    return [r.rstrip("/") for _, r in level], listed


def load(root: str | os.PathLike[str]) -> Workspace:
    """Read the workspace at ``root`` (the folder holding the workspace file)."""
    root_p = Path(root).resolve()
    cfg = _read_config(root_p)
    exclude = [str(x).strip("/").replace("\\", "/") for x in cfg.get("escludi", [])]
    listed = cfg.get("progetti", "auto")
    watched: list[Path] = []
    if listed == "auto":
        rels = detect_projects(root_p, set(exclude))
        watched.append(root_p)
    else:
        rels = [str(x) for x in listed]
    for entry in cfg.get("aggiungi", []):
        found, scanned = expand_pattern(root_p, str(entry))
        rels += found
        watched += scanned
    excluded = {e for e in exclude if e}
    seen: set[str] = set()
    projects: list[Project] = []
    for rel in rels:
        rel = rel.strip("/").replace("\\", "/")
        if not rel or rel in seen or not (root_p / rel).is_dir():
            continue
        if any(rel == e or rel.startswith(e + "/") for e in excluded):
            continue  # an excluded folder is never indexed, not even as a project
        seen.add(rel)
        projects.append(Project(id=slug(rel), rel=rel, root=(root_p / rel).resolve()))
    memory = [str(x) for x in cfg.get("memorie", DEFAULT_MEMORY)]
    skip = frozenset(str(x).strip().strip("/\\") for x in cfg.get("escludi_ovunque", [])
                     if str(x).strip().strip("/\\") and "/" not in str(x).strip().strip("/\\"))
    return Workspace(root=root_p, projects=projects, exclude=exclude, memory=memory,
                     skip_names=skip,
                     watched=tuple(dict.fromkeys(str(w) for w in watched)))


# find_workspace is called on every store lookup: cache it, keyed on the workspace file's mtime
# so an edit to the file (a new project, an exclusion) is picked up without restarting a server.
# 0.11: also on the mtime of every folder whose listing chose the projects (`watched`): a folder's
# mtime moves when an entry is created, deleted or renamed in it, so a new working copy becomes a
# project at the next lookup, at the cost of one stat per watched folder.
_CACHE: dict[str, tuple[int, tuple[int, ...], Workspace | None]] = {}


def _stamp(folders: tuple[str, ...]) -> tuple[int, ...]:
    out = []
    for f in folders:
        try:
            out.append(os.stat(f).st_mtime_ns)
        except OSError:
            out.append(-1)
    return tuple(out)


def find_workspace(path: str | os.PathLike[str]) -> Workspace | None:
    """The workspace containing ``path`` (walking up), or None if there is none."""
    p = Path(path).resolve()
    for cand in (p, *p.parents):
        f = cand / WORKSPACE_FILE
        try:
            mtime = f.stat().st_mtime_ns
        except OSError:
            continue
        key = str(cand)
        hit = _CACHE.get(key)
        if hit is not None and hit[0] == mtime and (
                hit[2] is None or _stamp(hit[2].watched) == hit[1]):
            return hit[2]
        prima = time.time_ns() - 2_000_000_000  # margin for coarse folder timestamps
        ws = load(cand)
        stamp = _stamp(ws.watched)
        # A folder changed DURING load() may or may not have been seen by it: its stamp, taken
        # now, would then hide the change for good. Such a stamp is not kept, so the next lookup
        # reads the workspace again (one extra read, never a missed project).
        if any(m < 0 or m >= prima for m in stamp):
            stamp = (-2,)
        _CACHE[key] = (mtime, stamp, ws)
        return ws
    return None


def init(root: str | os.PathLike[str], *, exclude: list[str] | None = None) -> Path:
    """Write a workspace file listing the detected projects (never overwrites an existing one)."""
    root_p = Path(root).resolve()
    f = root_p / WORKSPACE_FILE
    if f.exists():
        return f
    ex = exclude or []
    data = {"progetti": "auto", "aggiungi": [], "escludi": ex, "memorie": list(DEFAULT_MEMORY),
            "_rilevati": detect_projects(root_p, set(ex))}
    f.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    _CACHE.pop(str(root_p), None)
    return f


__all__ = ["WORKSPACE_FILE", "Project", "Workspace", "detect_projects", "find_workspace",
           "init", "load", "slug"]
