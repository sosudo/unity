"""Identify run inputs and outputs. Ask an explicit external checker for a separate result."""

import hashlib
import json
import re
import subprocess
from pathlib import Path

_COMMANDS = {"prove", "create", "verify", "formalize", "autoformalize", "solve", "bump", "optimize"}
_WORKFLOWS = {"bump", "optimize"}
_REVISION = re.compile(r"[a-f0-9]{40}|[a-f0-9]{64}")


def _encode(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _digest(data):
    return hashlib.sha256(data).hexdigest()


def implementation_sha256():
    """Identify the installed Unity code and prompts, including local changes."""
    package = Path(__file__).resolve().parents[1]
    files = {str(p.relative_to(package)): _digest(p.read_bytes())
             for p in package.rglob("*") if p.suffix in {".py", ".lean", ".md"} and p.is_file()}
    return _digest(_encode(files))


def _object(pairs):
    """Reject ambiguous JSON objects."""
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key")
    return result


def _open(path):
    if path.resolve() != path or not path.is_file():
        raise ValueError("Missing or redirected input")
    return path.open("rb")


def _read(path):
    with _open(path) as stream:
        return stream.read()


def _record(path):
    value = json.loads(_read(path), object_pairs_hook=_object)
    if not isinstance(value, dict):
        raise ValueError("Missing record")
    return value


def _tree(root, *, project=False, files=None, auxiliary=None):
    """Include ignored and untracked Lean inputs. Exclude runtime data and build products."""
    if files is None:
        files = {}

    def visit(directory):
        for path in directory.iterdir():
            if project and path.name in {".git", ".unity", ".lake", ".worktrees", "lake-packages", "build"}:
                continue
            if path.is_symlink():
                raise ValueError("Redirected project input")
            if path.is_dir():
                visit(path)
            elif not project or path.suffix == ".lean" or path.name in {"lakefile.toml", "lean-toolchain", "lake-manifest.json"}:
                with _open(path) as stream:
                    files[str(path.relative_to(root))] = hashlib.file_digest(stream, "sha256").hexdigest()
            elif auxiliary is not None:
                # A build script or Lean macro can read other project files.
                with _open(path) as stream:
                    auxiliary[str(path.relative_to(root))] = hashlib.file_digest(stream, "sha256").hexdigest()

    if root.resolve() != root:
        raise ValueError("Redirected input directory")
    if root.exists():
        visit(root)
        return _digest(_encode(files))


def _identity(root):
    top, revision = subprocess.check_output(
        ["git", "--no-optional-locks", "rev-parse", "--show-toplevel", "HEAD"],
        cwd=root, stderr=subprocess.DEVNULL, text=True,
    ).splitlines()
    if Path(top).resolve() != root or not _REVISION.fullmatch(revision):
        raise ValueError("Missing Git revision")
    toolchain, goal = root / "lean-toolchain", root / ".unity/UNITY.md"
    return {"revision": revision, "files_sha256": _tree(root, project=True),
            "toolchain_sha256": _digest(_read(toolchain)) if toolchain.exists() else None,
            "goal_sha256": _digest(_read(goal)) if goal.exists() else None,
            "source_sha256": _tree(root / ".unity/source")}


def _bump(root, pointer):
    """Read the owned migration workspace without resuming the migration."""
    from .spec import digest

    if "request" in pointer or "request_sha256" in pointer:
        raise ValueError("The Bump target is not yet available.")
    run = pointer["run_id"]
    if not re.fullmatch("bump-[0-9a-f]{12}", run) or pointer["status"] not in {"preparing", "ready"}:
        raise ValueError("Invalid migration identifier")
    target = root / ".unity/bump" / run / "target"
    origin = _record(target / ".unity/bump-origin.json")
    expected = {"run_id": run, "project_root": str(root), "source_root": str(root), "target_path": str(target)}
    if any(row.get(k) != v for row in (pointer, origin) for k, v in expected.items()):
        raise ValueError("Migration owner mismatch")
    migration = _record(target / ".unity/bump/migration.json")
    if (migration.get("target_root") != str(target) or any(migration.get(k) != v for k, v in expected.items())
            or "migration_sha256" in pointer and digest(migration) != pointer["migration_sha256"]):
        raise ValueError("Migration target mismatch")
    return target, {"run_id": run, "source": _identity(root),
                    "ownership_sha256": _digest(_encode([pointer, origin, migration]))}


def _report(directory, command, state, revision):
    """Read the exact report bytes. Do not initialize an artifact store."""
    workflow = command in _WORKFLOWS
    ref = state["final_report"]
    if workflow:
        ref = ref["final_report"]
    name, sha = ref["artifact_id"], ref["sha256"]
    if not re.fullmatch("artifact-[a-f0-9]{12}", name) or not re.fullmatch("[a-f0-9]{64}", sha):
        raise ValueError("Invalid artifact reference")
    record = _record(directory / "records" / (name + ".json"))
    raw = _read(directory / "blobs" / sha)
    report = json.loads(raw, object_pairs_hook=_object)
    kind = "final_report" if workflow else "completion_report"
    if (record["artifact_id"] != name or record["sha256"] != sha or _digest(raw) != sha
            or record["kind"] != f"{command}_{kind}" or record["producer"] != "Unity"
            or report["pipeline"] != command or not state["run_id"] or report["run_id"] != state["run_id"]
            or report["phase"] != state["phase"]):
        raise ValueError("Report mismatch")
    status = report["status"]
    if status not in {"accepted", "incomplete", "no_improvement_found", "blocked", "stopped", "exhausted"}:
        raise ValueError("Invalid report status")
    if status == "accepted":
        source = report["project_changes"] if workflow else report
        current = state if workflow else state["formalization"]
        if state["phase"] != "complete" or source["main_sha"] != revision or current["main_sha"] != revision:
            raise ValueError("Stale report")
        if workflow:
            review = state["review"]["snapshot"]
            if report["snapshot_id"] != review["snapshot_id"] or report["snapshot_sha256"] != review["sha256"]:
                raise ValueError("Stale workflow review")
        elif (ref["run_id"] != state["run_id"] or ref["status"] != status or ref["main_sha"] != revision
              or report["machine_review"] != current["review_snapshot"]
              or ref["snapshot_id"] != report["machine_review"]["snapshot_id"]
              or ref["verdict_id"] != report["critic_verdict"]["verdict_id"]):
            raise ValueError("Stale formalization review")
    return status, record, report


def _result(root, command, identity, marker, details=None, context=None):
    """Record the pipeline decision and a digest of its evidence."""
    unity = root / ".unity"
    evidence = [marker]
    complete = marker["phase"] == ("complete" if command == "optimize" else "done")
    if marker["command"] != command:
        return None
    if command in {"prove", "create", "verify"}:
        critic = _record(unity / "critic.json")
        review = critic
        evidence.append(critic)
        status = critic["verdict"]
        approved = critic["approved"] is True
        if command == "prove":
            state = _record(unity / "forum/prove-state.json")
            evidence.append(state)
            record = unity / "prove-targets.json"
            if "targets_sha256" in state or record.exists() or record.is_symlink():
                from ..prove import _original_targets

                evidence.append(_original_targets(unity, state=state))
            declarations = state["declarations"]
            inputs = declarations
            approved &= (status == "proven" and critic["reopen"] == [] and bool(declarations)
                         and state["main_sha"] == identity["revision"]
                         and all(row["status"] == "solved" for row in declarations.values()))
        else:
            from ..config import Paths
            from ..orchestrator import completed_graph, review_identity
            receipt = _record(unity / f"{command}-approval.json")
            state = {}
            mechanical = None
            inputs = receipt
            evidence.append(receipt)
            if (unity / f"{command}-transition.json").exists():
                approved = False
            if "history" in receipt or (unity / f"{command}-graph.json").exists():
                approved &= receipt.get("history") == completed_graph(Paths.from_unity_dir(unity), command)
            approved &= (status == ("created" if command == "create" else "verified")
                         and receipt["identity"] == review_identity(Paths.from_unity_dir(unity), command, critic))
        if status not in {"created", "verified", "proven", "advanced", "stalled"}:
            return None
    else:
        forum = unity / "forum" / ("" if command == "solve" else command)
        kind = "workflow" if command in _WORKFLOWS else "state"
        state = _record(forum / f"{command}-{kind}.json")
        if command == "bump" and state["run_id"] != identity["bump"]["run_id"]:
            return None
        status, record, report = _report(unity / "artifacts", command, state, identity["revision"])
        evidence.extend([state, record])
        approved = status == "accepted"
        if details is not None and command in _WORKFLOWS:
            mechanical = (state.get("review") or {}).get("snapshot")
            changes = report.get("project_changes") or {}
            review = changes.get("review") or changes.get("critic") or (state.get("review") or {}).get("verdict")
            inputs = [state.get(k) for k in ("config", "scope", "baseline", "metric", "dependencies")]
        elif details is not None:
            mechanical = report.get("machine_review")
            review = report.get("critic_verdict")
            inputs = [(state.get("formalization") or {}).get("contract"), report.get("prerequisites"), report.get("coverage")]
    if details is not None:
        from .integration import artifact_identities, digest

        candidates = {}
        if command not in {"create", "verify"}:
            for name, row in (state.get("formal_candidates") or state.get("candidates") or {}).items():
                if row.get("status") == "merged":
                    artifacts = artifact_identities(root, {"verification": row.get("verification"),
                                                           "build": row.get("merge_build") or row.get("build")})
                    candidates[name] = dict(commit=row.get("commit_sha"), sha256=digest(row), artifacts=artifacts)
        if command == "prove":
            mechanical = {name: row.get("verification") for name, row in state.get("candidates", {}).items()
                          if name in candidates and row.get("verification")}
        details.update(dependencies_sha256=digest(inputs), candidates_sha256=digest(candidates),
                       mechanical_sha256=digest(mechanical) if mechanical else None,
                       review_sha256=digest(review) if review else None,
                       report_sha256=record["sha256"] if command not in {"prove", "create", "verify"} else None)
    if context is not None:
        context.update(state=state, target=root)
    return {"status": status, "approved": complete and approved, "evidence_sha256": _digest(_encode(evidence))}


def evidence(root, command, first, invocation, final, *, context=None):
    """Bind the command decision to its original inputs, candidate, checks and measurement record."""
    if not final or not final["result"]:
        return None
    from .integration import digest

    target = root
    if final["bump"]:
        target = root / ".unity/bump" / final["bump"]["run_id"] / "target"
    details = {}
    decision = _result(target, command, final, _record(root / ".unity/state.json"), details, context)
    if decision != final["result"]:
        raise ValueError("Decision changed during evidence collection")
    initial = first.get("initial") if not first["continued"] else None
    source = initial or {}
    manifest = target / "lake-manifest.json"
    record = dict(schema_version=1, command=command, outcome=invocation["outcome"], **details,
                  requirement_sha256=digest([first["selection"], source.get("goal_sha256"), source.get("source_sha256")]),
                  original_revision=source.get("revision"), original_inputs_sha256=digest(initial) if initial else None,
                  source_sha256=final["source_sha256"], candidate_revision=final["revision"],
                  candidate_inputs_sha256=digest(final), toolchain_sha256=final["toolchain_sha256"],
                  packages_sha256=_digest(_read(manifest)) if manifest.exists() else None,
                  implementation_sha256=invocation["unity"]["files_sha256"],
                  measurements={"run_id": invocation["run_id"], "invocation_id": invocation["invocation_id"]},
                  decision=decision)
    return {**record, "sha256": digest(record)}


def snapshot(root: Path, command: str) -> dict:
    """Return hashes and recorded decisions only. Do not copy file contents into measurements."""
    if command not in _COMMANDS:
        raise ValueError("Unknown pipeline")
    source = root = root.resolve()
    bump = None
    active = root / ".unity/bump/active.json"
    if command == "bump" and (active.exists() or active.is_symlink()):
        pointer = _record(active)
        root, bump = _bump(root, pointer)
    result = {**_identity(root), "command": command, "bump": bump}
    if command == "optimize":
        result["metrics_sha256"] = _tree(root / ".unity/metrics")
    try:
        result["result"] = (_result(root, command, result, _record(source / ".unity/state.json"))
                            if command != "bump" or bump and pointer["status"] == "ready" else None)
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        result["result"] = None
    return result


def item_status(items, required):
    """Require each planned observation once. Keep reviewer calibration separate."""
    if type(items) is not list or len(items) != len(required):
        raise ValueError("Missing benchmark items")
    remaining = {r["id"]: r for r in required}
    statuses = set()
    for item in items:
        spec = remaining.pop(item["id"])
        if spec["kind"] == "review_pair":
            if (item != dict(spec, original=item["original"], changed=item["changed"])
                    or any(item[k] not in ("pass", "fail", "unknown") for k in ("original", "changed"))):
                raise ValueError("Invalid paired review")
            continue
        status = item["status"]
        if item["kind"] != spec["kind"] or status not in ("pass", "fail", "unknown"):
            raise ValueError("Unexpected benchmark item")
        if item["kind"] == "review":
            if item != dict(spec, actual=status, status=status):
                raise ValueError("Invalid reviewer result")
        else:
            if item != dict(spec, status=status):
                raise ValueError("Unexpected benchmark fields")
            statuses.add(status)
    if not statuses or remaining:
        raise ValueError("Incomplete benchmark check")
    return "fail" if "fail" in statuses else "unknown" if "unknown" in statuses else "pass"


def validate(root: Path, request: dict, checker: list[str], *, required=None) -> dict:
    """Check a completed invocation. Require the checker to identify its scope and exact request."""
    unknown = {"status": "unknown", "reason": "missing_evidence"}
    try:
        command, initial, final = request["command"], request["initial"], request["final"]
        if (request["outcome"] != "completed" or not isinstance(request["selection"], dict)
                or not all(isinstance(request[k], str) and request[k].strip() for k in ("run_id", "invocation_id"))
                or initial["command"] != command or not _REVISION.fullmatch(initial["revision"])
                or not re.fullmatch("[a-f0-9]{64}", initial["files_sha256"])
                or final["result"]["approved"] is not True or not isinstance(checker, list)
                or not checker or not all(isinstance(arg, str) for arg in checker)):
            return unknown
        data = _encode(request)
        unknown.update(request_sha256=_digest(data), reason="stale_snapshot")
        if snapshot(root, command) != final:
            return unknown
        unknown["reason"] = "checker_error"
        check = subprocess.run(checker, cwd=root, input=data, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        unknown["reason"] = "changed_snapshot"
        if snapshot(root, command) != final:
            return unknown
        unknown["reason"] = "invalid_response"
        response = json.loads(check.stdout, object_pairs_hook=_object)
        fields = {"status", "request_sha256", "scope"}
        if required is not None:
            fields.add("items")
            if item_status(response["items"], required) != response["status"]:
                return unknown
        if (check.returncode or set(response) != fields
                or response["request_sha256"] != unknown["request_sha256"]
                or response["status"] not in {"pass", "fail", "unknown"}
                or not isinstance(response["scope"], str) or not response["scope"].strip()
                or len(response["scope"]) > 160 or not response["scope"].isprintable()):
            return unknown
        return {**response, "reason": "checker_result"}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, subprocess.SubprocessError):
        return unknown
