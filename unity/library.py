"""Read the shared Unity library for agent instructions and subagent definitions."""

import json
import re
import tempfile
from pathlib import Path

from .config import copy_new_file, file_inventory
from .core import trial

_DEFAULT_TOOLS = "Read,Write,Edit,Bash,Glob,Grep,WebSearch,WebFetch,Agent,Skill"


SUBDIRS = ("tactics", "lemmas", "references", "subagents", "skills")


def library_dir() -> Path:
    """Use the private working copy for a controlled trial."""
    return trial.library() or Path.home() / ".unity" / "library"


def ensure_library() -> Path:
    """Create the global library skeleton if missing; returns the library dir."""
    lib = library_dir()
    for sub in SUBDIRS:
        (lib / sub).mkdir(parents=True, exist_ok=True)
    return lib


def _backup_dir(lib: Path) -> Path:
    store = lib.parent / "library-backups"
    for path in (lib.parent, store, lib):
        if path.is_symlink() or (path.exists() and not path.is_dir()):
            raise ValueError(f"Expected a separate folder: {path}")
    return store


def removal_plan(lib: Path, reset: bool) -> dict[str, str]:
    """Include each file in a removed skill. Keep all valid entries during clean."""
    _backup_dir(lib)
    entries = file_inventory(lib)
    if reset:
        return entries
    removed = set()
    for name, digest in entries.items():
        path = lib / name
        if digest and path.suffix == ".md" and (
            path.stat().st_size == 0 or (path.parent == lib / "subagents" and
            not re.match(r"^---\n.*?name:", path.read_text(errors="replace"), re.DOTALL))
        ):
            removed.add(name)
        if not digest and path.parent == lib / "skills":
            skill = path / "SKILL.md"
            if not skill.is_file() or not skill.stat().st_size:
                removed.add(name)
    return {n: d for n, d in entries.items() if n in removed or any(p.as_posix() in removed for p in Path(n).parents)}


def _copy_entries(entries: dict[str, str], src: Path, dest: Path) -> None:
    """Create new files only. Keep the originals if a copy fails."""
    for name, digest in entries.items():
        target = dest / name
        if digest:
            target.parent.mkdir(parents=True, exist_ok=True)
            copy_new_file(src / name, target)
        else:
            target.mkdir(parents=True, exist_ok=True)


def save_library(lib: Path, entries: dict[str, str]) -> Path:
    """Make a separate copy of the removal list and check its contents."""
    store = _backup_dir(lib)
    store.mkdir(exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix="unity-", dir=store))
    _copy_entries(entries, lib, backup / "library")
    inventory = file_inventory(backup / "library")
    if any(inventory.get(name) != digest for name, digest in entries.items()):
        raise ValueError("The library changed. The original files remain in place.")
    (backup / "inventory.json").write_text(json.dumps(inventory))
    return backup


def restore_library(lib: Path, identifier: str) -> None:
    """Verify the full backup and all destinations before the first write."""
    if not re.fullmatch(r"unity-[A-Za-z0-9_-]+", identifier):
        raise ValueError("Specify the backup ID from clean or reset.")
    backup = _backup_dir(lib) / identifier
    manifest = backup / "inventory.json"
    if backup.is_symlink() or manifest.is_symlink() or not manifest.is_file():
        raise ValueError(f"Unknown library backup: {identifier}")
    saved = file_inventory(backup / "library")
    if not saved or saved != json.loads(manifest.read_text()):
        raise ValueError(f"The library backup changed: {identifier}")
    current = file_inventory(lib)
    for name, digest in saved.items():
        if name in current and current[name] != digest:
            raise ValueError(f"Restore would replace {lib / name}. Move it first.")
    _copy_entries({name: d for name, d in saved.items() if name not in current}, backup / "library", lib)


# ── Autostrength ────────────────────────────────────────────────────────────────
# Per-model strengths learned across runs: an EMA over each run's end-of-phase forum
# credit (the same clamp used for dynamic re-ranking). Rosters no longer declare
# strength; an explicit strength in agents.yaml still overrides the learned value.

_STRENGTH_BASE = 5.0
_STRENGTH_EMA = 0.3  # weight of the newest observation


def strengths_path() -> Path:
    return library_dir() / "strengths.json"


def learned_strength(model: str) -> float:
    """The stored strength for a model (default 5.0)."""
    import json
    try:
        return float(json.loads(strengths_path().read_text()).get(model, _STRENGTH_BASE))
    except (OSError, ValueError, json.JSONDecodeError):
        return _STRENGTH_BASE


def update_strengths(roster, forum_dir: Path) -> None:
    """Fold this run's forum credit into the per-model strength store (best-effort)."""
    import json
    try:
        raw = json.loads((Path(forum_dir) / "balances.json").read_text())
        balances = {k.lower(): v.get("balance", 0.0) for k, v in raw.items()}
    except (OSError, json.JSONDecodeError, AttributeError):
        return
    observed: dict[str, list[float]] = {}
    for a in roster.agents:
        boost = min(3.0, max(-1.0, balances.get(a.name.lower(), 0.0) / 10.0))
        observed.setdefault(a.model, []).append(_STRENGTH_BASE + boost)
    try:
        stored = json.loads(strengths_path().read_text())
    except (OSError, json.JSONDecodeError):
        stored = {}
    for model, obs in observed.items():
        prev = float(stored.get(model, _STRENGTH_BASE))
        new = (1 - _STRENGTH_EMA) * prev + _STRENGTH_EMA * (sum(obs) / len(obs))
        stored[model] = round(new, 2)
    try:
        strengths_path().parent.mkdir(parents=True, exist_ok=True)
        strengths_path().write_text(json.dumps(stored, indent=2))
    except OSError:
        pass


def _first_heading(path: Path) -> str:
    try:
        for line in path.read_text(errors="replace").splitlines():
            line = line.strip()
            if line.startswith("#"):
                return re.sub(r"^#+\s*", "", line)
    except OSError:
        pass
    return path.stem.replace("-", " ").replace("_", " ").title()


def library_context() -> str:
    """A manifest of available library files, for injection into system prompts. Empty
    string if the library is absent/empty. Agents Read individual files on demand."""
    lib = library_dir()
    sections: list[str] = []
    for subdir in ("tactics", "lemmas", "references", "skills"):
        d = lib / subdir
        if not d.exists():
            continue
        candidates = list(d.glob("*.md")) + list(d.glob("*/SKILL.md"))
        files = sorted(f for f in candidates if f.stat().st_size > 0)
        if not files:
            continue
        lines = [f"*{subdir}/*"] + [f"- `{f}` — {_first_heading(f)}" for f in files]
        sections.append("\n".join(lines))
    if not sections:
        return ""
    return trial.prompt(
        "**Unity library** — `~/.unity/library/`\nUse `Read` to access any file listed below.\n\n"
        + "\n\n".join(sections)
    )


def library_subagents() -> list[dict]:
    """Parse ~/.unity/library/subagents/*.md frontmatter into backend-neutral dicts
    ({name, description, prompt, tools}). The spawners adapt these to each backend."""
    out: list[dict] = []
    d = library_dir() / "subagents"
    if not d.exists():
        return out
    for md in sorted(d.glob("*.md")):
        m = re.match(r"^---\n(.*?)\n---\n(.*)", md.read_text(), re.DOTALL)
        if not m:
            continue
        fm, body = m.group(1), m.group(2).strip()
        meta: dict = {}
        for line in fm.splitlines():
            if ":" in line:
                k, _, v = line.partition(":")
                meta[k.strip()] = v.strip()
        tools = [t.strip() for t in meta.get("tools", _DEFAULT_TOOLS).split(",")]
        out.append({
            "name": meta.get("name", md.stem),
            "description": meta.get("description", ""),
            "prompt": trial.prompt(body),
            "tools": tools,
        })
    return out
