"""Read Lean source ranges, run jobs and collect evidence for Bump and Optimize."""

import asyncio
import hashlib
import json
import os
import re
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath

from .. import artifacts
from . import integration, trial


def now() -> 'str':
    """Return the current time in UTC."""
    return datetime.now(timezone.utc).isoformat()


def relative_path(value: 'str') -> 'str':
    """Check the project path and reject internal directories."""
    path = PurePosixPath(value)
    if not value or path.is_absolute() or ".." in path.parts or "." == str(path):
        raise ValueError("expected a project-relative path")
    if any(part in {".git", ".unity", ".lake"} for part in path.parts):
        raise ValueError("internal project paths cannot be assigned")
    return path.as_posix()


def mask_source(source: 'str') -> 'str':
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


_PART = r"(?:«[^»\n]+»|[\w\u0080-\uffff][\w\u0080-\uffff']*)"
_IDENT = rf"{_PART}(?:\.{_PART})*"
MODIFIERS = r"(?:(?:public|meta|private|protected|noncomputable|unsafe|partial|local|scoped)\s+)*"
_COMMAND = re.compile(
    r"^\s*(?:@\[[^\n]*?\]\s*)*" + MODIFIERS +
    r"(?P<kind>theorem|lemma|def|abbrev|opaque|axiom|constant|instance|inductive|structure|class|example|"
    r"namespace|section|end|mutual|import|open|variable|universe|set_option|attribute|export|"
    r"syntax|macro_rules|macro|elab_rules|elab|notation|infixl|infixr|infix|prefix|postfix|initialize|#exit)"
    r"(?=\s|$|\[|\(|:)(?P<rest>.*)$")
DECLARATIONS = frozenset({"theorem", "lemma", "def", "abbrev", "opaque", "axiom", "constant", "instance",
         "inductive", "structure", "class", "example", "initialize"})


def _uncertain_imports(lines):
    """Detect imports that the single-line declaration scanner cannot resolve."""
    after_import = False
    for line in lines:
        if not line.strip():
            continue
        if re.search(r"\bimport\b", line):
            if not re.fullmatch(r"\s*import\s+[\w'.]+(?:\s+[\w'.]+)*\s*", line):
                return True
            after_import = True
        elif after_import:
            if not _COMMAND.match(line):
                return True
            after_import = False
    return False


def module_inputs(inventory, mapped, root=None):
    """Resolve imports to project files. Mark missing or ambiguous ownership for a full check."""
    modules = {}
    for path in inventory:
        # A project can have more than one source root.
        parts = Path(path).with_suffix("").parts
        names = [mapped[path]] if path in mapped else [".".join(parts[i:]) for i in range(len(parts))]
        for name in names:
            modules.setdefault(name, set()).add(path)
    imports, unknown = {}, set()
    for path, row in inventory.items():
        sources = imports[path] = set()
        if root is not None:
            try:
                source = Path(root) / relative_path(path)
                if source.resolve() != source or not source.is_file():
                    raise ValueError("Missing or redirected input")
                text = source.read_text()
                if (hashlib.sha256(text.encode()).hexdigest() != row.get("sha256")
                        or _uncertain_imports(mask_source(text).splitlines())):
                    unknown.add(path)
            except (OSError, ValueError):
                unknown.add(path)
        if not isinstance(row.get("imports"), list):
            unknown.add(path)
            continue
        for name in row["imports"]:
            owners = modules.get(name, set())
            if len(owners) != 1:
                unknown.add(path)
            sources.update(owners)
    return imports, unknown


def scan_sources(hooks, root: 'Path', files, *, limitation, initial, after_exit) -> 'dict':
    """List the declarations and their source ranges for task assignment."""
    root = Path(root).resolve()
    inventory = {"files": {}, "chunks": {}, "limitations": [limitation]}
    for value in sorted(files):
        path = hooks.relative_path(str(value))
        source_path = root / path
        if not source_path.resolve().is_relative_to(root):
            raise ValueError("source symlink escapes project")
        source = source_path.read_text()
        original = source.splitlines()
        lines = hooks.mask_source(source).splitlines()
        commands = hooks._commands(lines)
        imports, namespace, blocks, mutual, counts = [], [], [], None, {}
        exit_line = next((n for n, m in commands if m["kind"] == "#exit"), None)
        for index, (line, match) in enumerate(commands):
            kind, rest = match["kind"], match["rest"].strip()
            if kind == "import":
                if exit_line is None or line < exit_line:
                    imports.extend(re.findall(hooks._IDENT, re.sub(r"^all\s+", "", rest)))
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
                "source_sha256": hashlib.sha256("\n".join(original[line - 1:end_line]).encode()).hexdigest(),
                "status": after_exit if exit_line is not None and line > exit_line else initial}
        inventory["files"][path] = {"sha256": hashlib.sha256(source.encode()).hexdigest(),
                                    "imports": sorted(set(imports)), "exit_line": exit_line}
    return inventory


def write_json(path, value):
    """Write the complete workflow record as one file replacement."""
    artifacts._atomic_write(Path(path), (json.dumps(value, sort_keys=True, indent=2) + "\n").encode())


def _binding(state, row):
    """Identify the run and the assigned files across a state update."""
    task = state["tasks"][row["task_id"]]
    return {"run": state["run_id"], "base": state["base_sha"], "root": state["root"],
            "version": state.get("target_version"), "metric": state.get("metric"),
            "baseline": state.get("baseline", {}).get("sha256"), "files": task["files"]}


def _candidate(state, op, command):
    """Check the saved assignment before publication and again during recovery."""
    row = state["candidates"].get(op["candidate_id"])
    if not row or row.get("task_id") not in state["tasks"] or state["main_sha"] not in {op["before"], op["after"]}:
        raise ValueError("Integration journal conflicts with checkpoint")
    if "phase" in op:
        integration.require(op, command, row, _binding(state, row))
        if command == "bump":
            task = state["tasks"][row["task_id"]]
            released = row["status"] == "merged" and task.get("owner") is None
            held = {path: lease for path, lease in state["leases"].items() if lease["task_id"] == row["task_id"]}
            lease = {key: row[key] for key in ("task_id", "author", "task_revision")}
            if (task["revision"] != row["task_revision"] or not released and task.get("owner") != row["author"]
                    or held != ({} if released else dict.fromkeys(task["files"], lease))):
                raise ValueError("File leases changed during Bump integration")
        if row.get("status") == "merged":
            key = "merged_sha" if command == "bump" else "integrated_sha"
            if row.get(key) != op["after"] or state["main_sha"] != op["after"]:
                raise ValueError("Merged candidate differs from the saved integration")
        elif (row.get("status") != ("submitted" if command == "bump" else "selected")
              or state["main_sha"] != op["before"] or op["phase"] == "recorded"
              or state["tasks"][row["task_id"]]["revision"] != row["task_revision"]
              or state["config"]["revision"] != row["config_revision"]):
            raise ValueError("Candidate no longer matches the saved assignment")
    return row


def publish(controller, workflow, jobs, command, candidate, state, after, verification, **extra):
    """Record the checked private commit before the fast-forward. Keep the merge lock."""
    root = controller.paths.project_root
    path = controller.paths.forum / "integration.json"
    op = integration.prepare(root, path, command, state["main_sha"], candidate, after=after,
                             task_id=candidate["task_id"], binding=_binding(state, candidate),
                             writer=workflow.write_json, **extra)
    integration.advance(path, op, "verified", verification=verification, writer=workflow.write_json)
    row = _candidate(controller.state(), op, command)
    if row["status"] == "merged" or integration.load(path) != op or integration.position(root, op) != "before":
        raise ValueError("Project changed during integration verification")
    integration.check_new_paths(root, op["before"], op["tree"])
    workflow.git(root, "merge", "--ff-only", after, "--no-overwrite-ignore")
    with jobs.cancellation_disabled(), trial.publication():
        controller.recover_integration()


def recover(controller, workflow, command, record):
    """Reconcile a fast-forward. Only an identified commit can update the checkpoint."""
    root = controller.paths.project_root
    path = controller.paths.forum / "integration.json"
    op = integration.load(path)
    if op is None:
        return
    with trial.observe("recovery"):
        _recover_pending(controller, workflow, command, record, root, path, op)


def _recover_pending(controller, workflow, command, record, root, path, op):
    """Restore or finish the operation in the pending journal."""
    state = controller.state()
    phase = op.get("phase")
    row = _candidate(state, op, command)
    if phase is None:
        # Older controllers recorded both commits without the intermediate phases.
        head = workflow.git(root, "rev-parse", "HEAD")
        if head == op["before"] and state["main_sha"] == head:
            workflow.write_json(path, {**op, "status": "complete", "outcome": "restored"})
            return
        if head != op["after"]:
            raise ValueError("Project is on neither side of the saved integration journal")
        record(op, state, row)
        workflow.write_json(path, {**op, "status": "complete"})
        return
    position = integration.position(root, op)
    if position != "after":
        if (phase not in {"prepared", "verified"} or row["status"] == "merged"
                or position == "applied" and phase != "verified"):
            raise ValueError("Interrupted publication no longer matches the checkout")
        if position == "applied":
            integration.restore(root, op)
        integration.advance(path, op, "restored", writer=workflow.write_json)
        return
    integration.verify_artifacts(root, op)
    if phase == "verified":
        integration.advance(path, op, "applied", writer=workflow.write_json)
    if op["phase"] == "applied":
        record(op, state, row)
        integration.advance(path, op, "recorded", writer=workflow.write_json)
    if op["phase"] != "recorded":
        raise ValueError("Missing verification for the interrupted publication")
    integration.advance(path, op, "complete", writer=workflow.write_json)


def stopped(paths):
    """Check for a request to stop the workflow."""
    return (paths.unity / "stop-requested").exists()


def mcp_servers(paths, profile, forum_module: str):
    """Set the Forum profile and add the servers that have credentials."""
    servers = {
        "unity-forum": {"command": sys.executable, "args": [
            "-m", forum_module, "--forum-dir", str(paths.forum),
            "--project-root", str(paths.project_root), "--profile", profile]},
        "lean-lsp": {"command": "uvx", "args": ["lean-lsp-mcp"]},
    }
    if os.environ.get("AXLE_API_KEY"):
        servers["axle"] = {"command": "uvx", "args": ["--from", "axiom-axle-mcp", "axle-mcp-server"],
                           "env": {"AXLE_API_KEY": os.environ["AXLE_API_KEY"]}}
    if os.environ.get("ARISTOTLE_API_KEY"):
        servers["aristotle"] = {"command": sys.executable, "args": ["-m", "unity.aristotle"],
                                "env": {"ARISTOTLE_API_KEY": os.environ["ARISTOTLE_API_KEY"]}}
    return servers


def task_worktree(worktree, paths, author):
    """Create a separate worktree and connect it to the project cache."""
    safe = re.sub(r"[^A-Za-z0-9_-]", "_", author)
    name = safe + "-" + uuid.uuid4().hex[:12]
    tree = worktree.create_worktree(name, paths.project_root)
    worktree.symlink_lake_cache(tree, paths.project_root)
    return tree


async def checked_job(controller, jobs, stop_requested, function, args, kwargs):
    """Check for a stop request while the job runs. Wait for cleanup on cancellation."""
    def execute():
        """Run this job with the cancellation token of its controller."""
        with jobs.cancellation_scope(controller.build_cancel):
            return function(*args, **kwargs)
    job = asyncio.create_task(asyncio.to_thread(execute))
    try:
        while not job.done():
            if stop_requested():
                controller.build_cancel.set()
            await asyncio.wait({job}, timeout=0.1)
        return await job
    except asyncio.CancelledError:
        controller.build_cancel.set()
        await asyncio.shield(job)
        raise


def file_hashes(root, build_dir, *, git, relative, runtime_dirs) -> dict[str, str]:
    """Hash the project files that Git lists. For a symbolic link, hash the link text."""
    files = {}
    names = git(root, "ls-files", "--cached", "--others", "--exclude-standard", "-z", binary=True)
    for raw in names.split(b"\x00"):
        if not raw:
            continue
        rel = raw.decode()
        if any(part in runtime_dirs for part in Path(rel).parts) or rel.startswith(build_dir.rstrip("/") + "/"):
            continue
        path = relative(root, rel)
        if path.is_symlink():
            files[rel] = "symlink:" + hashlib.sha256(os.readlink(path).encode()).hexdigest()
        elif path.is_file():
            files[rel] = hashlib.sha256(path.read_bytes()).hexdigest()
    return dict(sorted(files.items()))


def store_report(paths, report, pipeline: str) -> dict:
    """Save the project changes, the workflow changes, and the complete report."""
    root = Path(paths.project_root) if hasattr(paths, "project_root") else Path(paths)
    directory = Path(getattr(paths, "artifacts", getattr(paths, "artifacts_dir", root / ".unity" / "artifacts")))
    refs = {}
    for kind in ("project_changes", "workflow_changes"):
        refs[kind] = artifacts.store_text(directory, json.dumps(report[kind], indent=2, sort_keys=True) + "\n",
                                         kind=f"{pipeline}_" + kind, producer="Unity")
    refs["final_report"] = artifacts.store_text(directory, json.dumps(report, indent=2, sort_keys=True) + "\n",
                                               kind=f"{pipeline}_final_report", producer="Unity")
    return {"report": report, "artifacts": refs, "status": report["status"]}
