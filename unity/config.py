"""Read the Unity project settings and the agent list."""

import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

import asyncclick as click
import yaml
from dotenv import load_dotenv

UNITY_DIRNAME = ".unity"


@dataclass
class Paths:
    project_root: Path
    unity: Path
    env: Path
    unity_md: Path
    agents_yaml: Path
    forum: Path
    logs: Path
    artifacts: Path

    @classmethod
    def from_unity_dir(cls, unity: Path) -> "Paths":
        return cls(
            project_root=unity.parent,
            unity=unity,
            env=unity / ".env",
            unity_md=unity / "UNITY.md",
            agents_yaml=unity / "agents.yaml",
            forum=unity / "forum",
            logs=unity / "logs",
            artifacts=unity / "artifacts",
        )


def find_unity_dir(start: Path | None = None) -> Path | None:
    """Walk up from `start` (default: cwd) looking for a project `.unity/` directory.
    The global home `~/.unity` (the cross-run library) is never a project dir."""
    home_unity = (Path.home() / UNITY_DIRNAME).resolve()
    here = (start or Path.cwd()).resolve()
    for d in (here, *here.parents):
        candidate = d / UNITY_DIRNAME
        if candidate.is_dir() and candidate.resolve() != home_unity:
            return candidate
    return None


def require_unity_dir(start: Path | None = None) -> Path:
    """Like `find_unity_dir`, but fail with a clear message if none exists."""
    unity = find_unity_dir(start)
    if unity is None:
        raise click.ClickException("no .unity/ found — run 'unity init' first")
    return unity


def project_entry(unity: Path, area: str, name: str, *, nested=False, read=False) -> Path:
    """Reject names that can change a different entry or a generated source."""
    if (not isinstance(name, str) or not name or name.startswith("/") or "\x00" in name
            or (not nested and "/" in name) or any(p in ("", ".", "..") for p in name.split("/"))):
        raise ValueError("Specify a valid project file name.")
    if area == "source" and not read and name.split("/")[0].casefold() in {"proof.tex", "drafts", "spec.md"}:
        raise ValueError(f"Unity reserves this source path for generated files: {name}")
    path = unity / area / name
    current = unity
    if current.is_symlink():
        raise ValueError(f"Refused a symbolic link: {current}")
    for part in path.relative_to(unity).parts:
        current /= part
        if current.is_symlink():
            raise ValueError(f"Refused a symbolic link: {current}")
        if current.exists() and not current.is_dir():
            if current != path or not current.is_file() or (not read and current.stat().st_nlink != 1):
                raise ValueError(f"Expected a separate file: {current}")
    return path


def file_inventory(root: Path) -> dict[str, str]:
    """List every file and folder. Stop at a link, an unreadable path or a special file."""
    entries = {}
    def visit(path):
        if path.is_symlink():
            raise ValueError(f"Refused a symbolic link: {path}")
        name = path.relative_to(root).as_posix()
        if path.is_dir():
            entries[name] = ""
            for child in sorted(path.iterdir()):
                visit(child)
        elif path.is_file() and path.stat().st_nlink == 1:
            with path.open("rb") as stream:
                entries[name] = hashlib.file_digest(stream, "sha256").hexdigest()
        else:
            raise ValueError(f"Expected a separate file or folder: {path}")
    if root.is_symlink() or (root.exists() and not root.is_dir()):
        visit(root)
    elif root.exists():
        for child in sorted(root.iterdir()):
            visit(child)
    return entries


def copy_new_file(src: Path, dest: Path) -> None:
    """Copy one regular file. Keep existing files and remove incomplete copies."""
    if src.is_symlink() or not src.is_file():
        raise ValueError(f"Expected a regular file: {src}")
    with src.open("rb") as source, dest.open("xb") as target:
        try:
            shutil.copyfileobj(source, target)
            target.flush()
            shutil.copystat(src, dest)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise


def source_name(unity: Path, data: Path) -> str:
    """Check a saved source before recovery. Keep its original relative path."""
    store = unity / "source-backups"
    path = Path(os.path.abspath(data))
    if not path.is_relative_to(store):
        return data.name
    relative = path.relative_to(store)
    if len(relative.parts) < 3 or relative.parts[1] != "entry":
        raise ValueError("Use the recovery command for the saved source.")
    manifest = project_entry(unity, "source-backups", f"{relative.parts[0]}/inventory.json", nested=True)
    project_entry(unity, "source-backups", str(relative), nested=True)
    name = "/".join(relative.parts[2:])
    if json.loads(manifest.read_text()) != {"name": name, "files": file_inventory(data)}:
        raise ValueError("The saved source changed. Check the recovery copy.")
    return name


def save_source(unity: Path, name: str, data: Path | bytes, *, replace=False, edit=False) -> str:
    """Prepare the complete entry before replacement. Return the recovery command."""
    nested = edit or isinstance(data, Path)
    dest = project_entry(unity, "source", name, nested=nested)
    if edit and not dest.is_file():
        raise ValueError("Source file not found.")
    if isinstance(data, Path):
        if data.is_symlink() or dest.resolve().is_relative_to(data.resolve()) or data.resolve().is_relative_to(dest.resolve()):
            raise ValueError("The source and the destination must be separate.")
        if data.is_dir():
            for p in data.rglob("*"):
                if p.is_symlink() or not (p.is_file() or p.is_dir()):
                    raise ValueError(f"Invalid source entry: {p}")
    if dest.exists() and not replace:
        raise FileExistsError(f"Source {name} exists. To replace it, use --replace.")
    dest.parent.mkdir(exist_ok=True, parents=True)
    with tempfile.TemporaryDirectory(dir=unity) as tmp:
        staged = Path(tmp) / "new"
        if isinstance(data, bytes):
            staged.write_bytes(data)
        elif data.is_dir():
            shutil.copytree(data, staged, symlinks=True)
        else:
            copy_new_file(data, staged)
        # Serialize dashboard and command line replacements of the same source.
        fd = os.open(unity / "source", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            dest = project_entry(unity, "source", name, nested=nested)
            backup = None
            if dest.exists():
                if not replace:
                    raise FileExistsError(f"Source {name} exists. To replace it, use --replace.")
                if edit and not dest.is_file():
                    raise ValueError("Source file not found.")
                store = project_entry(unity, "", "source-backups")
                store.mkdir(exist_ok=True)
                snapshot = {"name": name, "files": file_inventory(dest)}
                folder = Path(tempfile.mkdtemp(dir=store))
                (folder / "inventory.json").write_text(json.dumps(snapshot))
                backup = folder / "entry" / name
                backup.parent.mkdir(parents=True, exist_ok=True)
                dest.rename(backup)
            elif edit:
                raise ValueError("Source file not found.")
            try:
                staged.rename(dest)
            except BaseException:
                if backup and not os.path.lexists(dest):
                    backup.rename(dest)
                raise
        finally:
            os.close(fd)
    if not backup:
        return ""
    return f"unity source add {shlex.quote(str(backup))} --replace"


def load_env(unity: Path) -> None:
    """Load `.unity/.env` into the process environment, if present."""
    env = unity / ".env"
    if env.is_file():
        load_dotenv(env)


def load_paths(start: Path | None = None) -> Paths:
    """Locate `.unity/`, load its `.env`, and return resolved paths."""
    unity = require_unity_dir(start)
    load_env(unity)
    return Paths.from_unity_dir(unity)


BACKENDS = {"claude_code", "codex", "antigravity"}
DEFAULT_STRENGTH = 5.0
# user-facing aliases: the yaml (and web UI) may say which API an agent speaks
_BACKEND_ALIASES = {"anthropic": "claude_code", "openai": "codex",
                    "antigravity": "antigravity", "gemini": "antigravity",
                    "claude_code": "claude_code", "codex": "codex"}
_VAR = re.compile(r"\$\{(\w+)\}|\$(\w+)")


@dataclass
class Agent:
    name: str
    model: str
    provider: str
    backend: str  # "claude_code" | "codex"
    strength: float  # autostrength (learned per model) unless overridden in agents.yaml
    base_url: str | None
    api_key: str | None
    auth_token: str | None
    budget: float | None  # USD per instance; None = unlimited
    is_primary: bool


@dataclass
class Roster:
    agents: list[Agent]

    @property
    def primary(self) -> Agent:
        return next((a for a in self.agents if a.is_primary), self.agents[0])


def _interp(value, where: str):
    """Resolve ${VAR}/$VAR against the environment; missing var is an error."""
    if not isinstance(value, str):
        return value

    def sub(m):
        name = m.group(1) or m.group(2)
        if name not in os.environ:
            raise ValueError(f"{where}: undefined environment variable ${name}")
        return os.environ[name]

    return _VAR.sub(sub, value)


def load_roster(path: Path, *, use_learned_strength: bool = True) -> Roster:
    """Load and validate `agents.yaml`, flattening groups into per-instance agents."""
    from .core.state import author_key
    from .worktree import _safe

    if not path.is_file():
        raise ValueError(f"agents.yaml not found at {path}")

    doc = yaml.safe_load(path.read_text()) or {}
    groups = doc.get("agents")
    if not groups:
        raise ValueError("agents.yaml: 'agents' is empty or missing")

    # The primary group: explicit `primary: true` flag, else the first group.
    primary_idx = next((i for i, g in enumerate(groups) if g.get("primary")), 0)

    agents: list[Agent] = []
    authors, worktrees = set(), set()
    for i, g in enumerate(groups):
        where = f"agents.yaml: group #{i + 1}"
        # `name: X` (one agent per entry, the default) or legacy `names: [X, Y]`
        names = g.get("names") or ([g["name"]] if g.get("name") else None)
        if not names or not isinstance(names, list):
            raise ValueError(f"{where}: 'name' (or 'names') is required")

        backend = _BACKEND_ALIASES.get(str(g.get("backend", "")).lower())
        if backend not in BACKENDS:
            raise ValueError(f"{where}: 'backend' must be one of "
                             f"{sorted(BACKENDS)} (or aliases 'anthropic'/'openai'/'antigravity')")

        model = g.get("model")
        if not model:
            raise ValueError(f"{where}: 'model' is required")

        api_key = _interp(g.get("api_key"), where)
        base_url = _interp(g.get("base_url"), where)
        auth_token = _interp(g.get("auth_token"), where)

        # codex: custom providers need api_key; without one, the agent rides the
        # user's ChatGPT/Codex subscription login (~/.codex/auth.json).
        if backend == "codex" and g.get("base_url") and not api_key:
            raise ValueError(f"{where}: codex with a custom base_url requires 'api_key'")

        budget = g.get("budget")
        budget = float(budget) if budget not in (None, "") else None

        # Autostrength: learned per-model (EMA of forum credit across runs); an explicit
        # strength in agents.yaml overrides.
        raw_strength = g.get("strength")
        if raw_strength in (None, ""):
            if use_learned_strength:
                from .library import learned_strength
                strength = learned_strength(model)
            else:
                strength = DEFAULT_STRENGTH
        else:
            strength = float(raw_strength)

        for j, name in enumerate(names):
            if not isinstance(name, str) or not (author := author_key(name)):
                raise ValueError(f"{where}: each agent must have a nonempty name")
            folder = _safe(name).casefold()
            if author in authors or folder in worktrees:
                raise ValueError(f"{where}: agent {name!r} shares an identity or worktree with another agent")
            authors.add(author)
            worktrees.add(folder)
            agents.append(Agent(
                name=name,
                model=model,
                provider=g.get("provider", ""),
                backend=backend,
                strength=strength,
                base_url=base_url,
                api_key=api_key,
                auth_token=auth_token,
                budget=budget,
                is_primary=(i == primary_idx and j == 0),
            ))

    from .core.trial import check_roster
    roster = Roster(agents=agents)
    check_roster(roster)
    return roster
