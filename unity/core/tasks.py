"""Read Lean source ranges for task assignment. These ranges give no proof of correctness."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath


def now() -> str:
    """Return the current time in UTC."""
    return datetime.now(timezone.utc).isoformat()


def relative_path(value: str) -> str:
    """Check the project path and reject internal directories."""
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "." == str(path):
        raise ValueError("expected a project-relative path")
    if any(part in {".git", ".unity", ".lake"} for part in path.parts):
        raise ValueError("internal project paths cannot be assigned")
    return path.as_posix()


def mask_source(source: str) -> str:
    """Replace comments and strings with spaces. Keep line breaks and quoted names."""
    chars = list(source)
    i, depth, string, quoted = 0, 0, False, False
    while i < len(source):
        ch, pair = source[i], source[i:i + 2]
        if depth:
            if pair == "/-":
                chars[i:i + 2] = "  "
                depth += 1
                i += 2
                continue
            if pair == "-/":
                chars[i:i + 2] = "  "
                depth -= 1
                i += 2
                continue
            if ch != "\n":
                chars[i] = " "
        elif string:
            if ch == "\\":
                chars[i] = " "
                if i + 1 < len(source):
                    if source[i + 1] != "\n":
                        chars[i + 1] = " "
                    i += 2
                    continue
            if ch == '"':
                string = False
            if ch != "\n":
                chars[i] = " "
        elif quoted:
            if ch == "»":
                quoted = False
        elif ch == "«":
            quoted = True
        elif pair == "/-":
            chars[i:i + 2] = "  "
            depth = 1
            i += 2
            continue
        elif pair == "--":
            end = source.find("\n", i)
            if end < 0:
                end = len(source)
            chars[i:end] = " " * (end - i)
            i = end
            continue
        elif ch == '"':
            chars[i] = " "
            string = True
        i += 1
    return "".join(chars)


_IDENT = r"(?:«[^»\n]+»|[\w\u0080-\uffff][\w\u0080-\uffff'.]*)"
_COMMAND = re.compile(
    r"^\s*(?:@\[[^\n]*?\]\s*)*(?:(?:private|protected|noncomputable|unsafe|partial|local|scoped)\s+)*"
    r"(?P<kind>theorem|lemma|def|abbrev|opaque|axiom|constant|instance|inductive|structure|class|example|"
    r"namespace|section|end|mutual|import|open|variable|universe|set_option|attribute|export|"
    r"syntax|macro_rules|macro|elab_rules|elab|notation|infixl|infixr|infix|prefix|postfix|initialize|#exit)"
    r"(?=\s|$|\[|\(|:)(?P<rest>.*)$")
DECLARATIONS = frozenset({"theorem", "lemma", "def", "abbrev", "opaque", "axiom", "constant", "instance",
         "inductive", "structure", "class", "example", "initialize"})


def scan_sources(hooks, root: Path, files, *, limitation, initial, after_exit) -> dict:
    """List the declarations and their source ranges for task assignment."""
    root = Path(root).resolve()
    inventory = {"files": {}, "chunks": {}, "limitations": [limitation]}
    for value in sorted(files):
        path = hooks.relative_path(str(value))
        source_path = root / path
        if not source_path.resolve().is_relative_to(root):
            raise ValueError("source symlink escapes project")
        source = source_path.read_text()
        lines = hooks.mask_source(source).splitlines()
        commands = hooks._commands(lines)
        imports, namespace, blocks, mutual, counts = [], [], [], None, {}
        exit_line = next((n for n, m in commands if m["kind"] == "#exit"), None)
        for index, (line, match) in enumerate(commands):
            kind, rest = match["kind"], match["rest"].strip()
            if kind == "import":
                if exit_line is None or line < exit_line:
                    imports.extend(re.findall(hooks._IDENT, rest))
                continue
            if kind in {"namespace", "section", "mutual"}:
                name = re.match(hooks._IDENT, rest)
                blocks.append((kind, len(namespace), mutual))
                if kind == "namespace" and name:
                    namespace.append(name[0])
                if kind == "mutual":
                    mutual = "mutual-" + hooks.digest([path, line])[:16]
                continue
            if kind == "end":
                if blocks:
                    _, length, mutual = blocks.pop()
                    namespace = namespace[:length]
                continue
            if kind not in hooks._DECL:
                continue
            name_match = re.match(hooks._IDENT, rest)
            name = name_match[0] if name_match else ""
            if kind in {"example", "initialize"} or (kind == "instance" and (not name or rest.startswith(("[", "(", ":")))):
                name = "<anonymous-" + kind + ">"
            if not name:
                name = "<unparsed-" + kind + ">"
            qualified = ".".join([*namespace, name])
            counts[qualified] = counts.get(qualified, 0) + 1
            key = "chunk-" + hooks.digest([path, qualified, counts[qualified]])[:20]
            end_line = commands[index + 1][0] - 1 if index + 1 < len(commands) else len(lines)
            inventory["chunks"][key] = {"chunk_id": key, "path": path, "name": qualified,
                "kind": kind, "start_line": line, "end_line": max(line, end_line),
                "group_id": mutual, "after_exit": exit_line is not None and line > exit_line,
                "source_sha256": hashlib.sha256("\n".join(source.splitlines()[line - 1:end_line]).encode()).hexdigest(),
                "status": after_exit if exit_line is not None and line > exit_line else initial}
        inventory["files"][path] = {"sha256": hashlib.sha256(source.encode()).hexdigest(),
                                    "imports": sorted(set(imports)), "exit_line": exit_line}
    return inventory
