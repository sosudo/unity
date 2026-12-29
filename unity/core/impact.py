"""Predict which checks a change affects. Never use a prediction to approve a result."""

import json
import re
from contextlib import suppress

from . import validation
from .integration import consumers_of, digest, downstream
from .workflow import _COMMAND, mask_source, module_inputs


def _lean_inputs(path, sha):
    """Separate simple Lean headers and bodies. Keep other syntax in the elaboration context."""
    raw = validation._read(path)
    if validation._digest(raw) != sha:
        raise ValueError("The Lean source changed during measurement")
    text = raw.decode()
    parts = dict(statement=[], proof=[], computation=[], elaboration=[])
    body = None
    for line, masked in zip(text.splitlines(True), mask_source(text).splitlines(True), strict=True):
        command = _COMMAND.match(masked)
        if command or (masked.strip() and not masked[0].isspace()):
            body = None
        if command and command["kind"] in {"theorem", "lemma", "def", "abbrev", "opaque"}:
            split = masked.find(":=", command.start("rest"))
            # A binder default can also contain ":=". Keep ambiguous boundaries together.
            header = masked[:split]
            if (split >= 0 and masked.count(":=") == 1 and "@[" not in header
                    and all(header.count(a) == header.count(b) for a, b in ("()", "[]", "{}"))):
                body = "proof" if command["kind"] in {"theorem", "lemma"} else "computation"
                parts["elaboration"].append([command["kind"]])
                parts["statement"].append(line[:split])
                parts[body].append(line[split:])
                continue
        parts[body or "elaboration"].append(line)
    return dict(content=sha, **{key: digest(value) for key, value in parts.items()})


def _tasks(command, state, target):
    """Read task inputs from the controller that made the decision."""
    if command == "prove":
        for name, row in state["declarations"].items():
            files = row.get("dependency_files")
            yield name, row.get("dependencies"), files, {
                "statement": [row.get("type_contract"), row.get("type_dependencies"), row.get("statement"),
                              row.get("kernel_type_repr"), row.get("declaration_kind")],
                "proof": row.get("accepted_candidate"),
            }
    elif command in validation._WORKFLOWS:
        for name, row in state.get("tasks", {}).items():
            if row.get("status") != "grouped":
                yield name, row.get("dependencies"), row.get("files"), {
                    "statement": [row.get("revision"), row.get("chunk_ids")],
                    "proof": row.get("kind"),
                }
    elif command in {"create", "verify"}:
        graph = validation._record(target / ".unity/dag.json")
        for row in graph["chunks"]:
            # These reviews cover the whole project. There is no per-file machine receipt.
            yield row["id"], row.get("dependencies"), None, {
                "source": row, "statement": row.get("statement"),
            }
    else:
        formal = state.get("formalization", {})
        contract = formal.get("contract") or {}
        bindings = contract.get("bindings", {})
        owners = {out["declaration"]: key for key, rows in bindings.items() for out in rows}
        reviews = (formal.get("review_snapshot") or {}).get("representation_reviews", {})
        requirements = {}
        for ledger in (formal, contract):
            for item in ledger.get("requirements", []):
                for owner in item.get("tasks", []):
                    requirements.setdefault(owner, []).append(item)
        for name, row in state.get("formal_tasks", {}).items():
            outputs = bindings.get(name, [])
            targets = [contract["targets"][out["declaration"]] for out in outputs]
            dependencies = set(row.get("dependencies") or ())
            for key in ("statement_dependencies", "proof_dependencies"):
                dependencies.update(row.get(key, []))
            for item in targets:
                for key in ("meaning_dependencies", "verification_dependencies"):
                    dependencies.update(owners[dep] for dep in item[key] if dep in owners)
            review = reviews.get(name) or {}
            yield name, dependencies if isinstance(row.get("dependencies"), list) else None, [out["file"] for out in outputs], {
                "statement": [row.get("revision"), outputs, row.get("informal_statement"),
                              row.get("statement_dependencies"), row.get("proposed_formal_statement"),
                              [[t.get("target_kind"), t.get("module"), t.get("fingerprint")] for t in targets]],
                "computation": [t["meaning_dependencies"] for t in targets],
                "proof": [row.get("accepted_candidate"), row.get("informal_proof"), row.get("proof_dependencies"),
                          [t["verification_dependencies"] for t in targets]],
                "source": [row.get("source_components"), row.get("requirements"), row.get("anchor_ids"),
                           row.get("requirement_ids"), requirements.get(name)],
                "review": [review, state.get("representation_reviews", {}).get(review.get("input_sha256"))],
            }


def _imports(state, files, target):
    """Resolve local imports through the complete file inventory, including files without tasks."""
    inventory = state.get("files", {})
    scope = (state.get("config") or {}).get("scope") or state.get("scope") or {}
    if any(inventory.get(path, {}).get("sha256") != sha for path, sha in files.items()):
        return None
    mapped = {path: name for name, path in scope.get("selected_modules", {}).items()}
    snapshot = (state.get("review") or {}).get("snapshot") or {}
    mapped.update((snapshot.get("build") or {}).get("selected_modules", {}))
    graph, unknown = module_inputs(inventory, mapped, target)
    return None if unknown else graph


def _observations(command, target, snapshot, state):
    """Read task results from the original machine review."""
    if command in validation._WORKFLOWS:
        results = {}
        if snapshot.get("passed") is not True:
            return results
        for name, task in state["tasks"].items():
            if command == "bump":
                paths = set(task["files"])
                if paths and paths <= set(snapshot["checked_files"]):
                    results[digest(["task", name])] = digest(
                        [d for d in snapshot["diagnostics"] if d.get("path") in paths])
            elif snapshot.get("final") and task.get("chunk_ids"):
                scores = snapshot["measurements"]
                if all(cid in scores for cid in task["chunk_ids"]):
                    results[digest(["task", name])] = digest(
                        {cid: scores[cid]["raw_value"] for cid in task["chunk_ids"]})
        return results
    if not snapshot.get("artifact_id"):
        return {}
    name = snapshot["artifact_id"]
    if not re.fullmatch("artifact-[0-9a-f]{12}", name):
        raise ValueError("Invalid machine review")
    directory = target / ".unity/artifacts"
    meta = validation._record(directory / "records" / (name + ".json"))
    sha = meta["sha256"]
    if (not re.fullmatch("[0-9a-f]{64}", sha) or meta["artifact_id"] != name
            or meta["kind"] != f"{command}_machine_review" or meta["producer"] != "Unity"):
        raise ValueError("Invalid machine review record")
    raw = validation._read(directory / "blobs" / sha)
    review = json.loads(raw, object_pairs_hook=validation._object)
    if (validation._digest(raw) != sha or review["passed"] is not True
            or any(review[k] != v for k, v in snapshot.items() if k != "artifact_id")):
        raise ValueError("Changed machine review")
    results = {}
    for decl, task in review["declarations"].items():
        results.setdefault(digest(["task", task]), {})[decl] = review["targets"][decl]
    return {key: digest(rows) for key, rows in results.items()}


def capture(final, evidence, *, state, target, prove_check=None):
    """Hash the inputs and the separate observations for a single verification decision."""
    command = final["command"]
    files, auxiliary = {}, {}
    if validation._tree(target, project=True, files=files, auxiliary=auxiliary) != final["files_sha256"]:
        raise ValueError("The verification inputs changed during measurement")
    build = {p: files.pop(p) for p in list(files) if not p.endswith(".lean") or p == "lakefile.lean"}
    formal = state.get("formalization", {})
    contract = formal.get("contract") or {}
    workflow = command in validation._WORKFLOWS
    snapshot = ((state.get("review") or {}).get("snapshot") if workflow else formal.get("review_snapshot")) or {}
    fields = {
        "build": [build, auxiliary, evidence["implementation_sha256"], state.get("config"), state.get("scope"),
                  state.get("dependencies"), contract.get("environment")],
        "source": [evidence["requirement_sha256"], final["goal_sha256"], final["source_sha256"],
                   final["bump"], formal.get("solution_sha256"), formal.get("spec"), state.get("source_repairs")],
        "computation": [contract.get("external_declarations"), contract.get("prerequisite_declarations")],
        "review": [evidence["review_sha256"],
                   None if snapshot.get("representation_reviews") else state.get("representation_reviews")],
    }
    if command == "optimize":
        fields["measurement"] = [state.get("metric"), final.get("metrics_sha256"),
                                 final["revision"], final["files_sha256"], state.get("baseline")]
    graph, tasks = {}, []
    imports = _imports(state, files, target) if workflow else {}
    complete = bool(final["toolchain_sha256"] and evidence["implementation_sha256"] and imports is not None)
    if command == "prove" and state.get("dependency_base") != final["revision"]:
        complete = False
    for path, value in files.items():
        graph[digest(["file", path])] = dict(**_lean_inputs(target / path, value), requires=sorted(
            digest(["file", dep]) for dep in (imports or {}).get(path, ())))
    # A formal task can use instances outside the proof graph. Share the full file list.
    project = digest(["project"])
    if not workflow and command != "prove":
        graph[project] = dict(requires=sorted(graph))
    for name, deps, paths, inputs in _tasks(command, state, target):
        key = digest(["task", name])
        tasks.append(key)
        if key in graph or not isinstance(deps, (list, set)) or not paths or not set(paths) <= files.keys():
            complete = False
        if command == "prove" and (state["declarations"][name].get("file") not in (paths or [])
                                   or not inputs["statement"][0]):
            complete = False
        links = {project} if project in graph else {digest(["file", p]) for p in paths or ()}
        links.update(digest(["task", d.get("chunk_id") if isinstance(d, dict) else d]) for d in deps or ())
        graph[key] = dict(requires=sorted(links), **{k: digest(v) for k, v in inputs.items()})
    if any(set(row["requires"]) - graph.keys() for row in graph.values()):
        complete = False
    observations = _observations(command, target, snapshot, state)
    receipt = snapshot.get("snapshot_id")
    if command == "prove" and prove_check:
        identity, results = prove_check
        if all(final[k] == v for k, v in identity.items()) and set(results) == set(tasks):
            observations, receipt = results, evidence["measurements"]["invocation_id"]
    record = dict(schema=1, command=command, evidence=evidence["sha256"], revision=final["revision"],
                  inputs={k: digest(v) for k, v in fields.items()}, complete=bool(complete and tasks),
                  graph=graph, tasks=sorted(tasks), observations=observations,
                  receipt=digest(receipt) if receipt else None)
    return {**record, "sha256": digest(record)}


def saved(row):
    """Require the original invocation and its intact evidence. A stopped run is insufficient."""
    data, evidence = row["dependencies"], row["evidence"]
    for value in (data, evidence):
        if value["sha256"] != digest({k: v for k, v in value.items() if k != "sha256"}):
            raise ValueError("Damaged verification inputs")
    if (data["schema"] != 1 or data["evidence"] != evidence["sha256"]
            or data["command"] != row["command"] or evidence["command"] != row["command"]
            or data["revision"] != row["final"]["revision"]
            or evidence["candidate_inputs_sha256"] != digest(row["final"])
            or evidence["measurements"] != {k: row[k] for k in ("run_id", "invocation_id")}
            or row["outcome"] != "completed" or evidence["outcome"] != "completed"
            or evidence["decision"]["approved"] is not True):
        raise ValueError("No completed verification for this invocation")
    return data


_LEAN = {"statement", "computation", "proof", "elaboration", "build", "review", "measurement"}
_CHECKS = {
    "proof": {"proof", "build", "review", "measurement"},
    "statement": _LEAN,
    "computation": _LEAN,
    "elaboration": _LEAN,
    "requires": _LEAN,
    "build": _LEAN,
    "revision": {"review"},
    "review": {"review"},
    "measurement": {"measurement", "review"},
}


def _applicable(command):
    """Include score checks only for Optimize."""
    return (_LEAN | {"source"}) - (set() if command == "optimize" else {"measurement"})


def full(row, reason):
    """Require all checks. List only the tasks from an intact, approved record."""
    tasks = []
    with suppress(Exception):
        tasks = sorted(set(saved(row)["tasks"]))
    checks = {task: {key: [reason] for key in sorted(_applicable(row["command"]))} for task in tasks}
    return dict(scope="full", reasons=[reason], affected=tasks, unaffected=[], checks=checks)


def predict(before, after):
    """Follow both graphs. A removed edge can still affect its former consumer."""
    if before["command"] != after["command"]:
        raise ValueError("Different commands")
    old, new = before["graph"], after["graph"]
    global_changes = {k for k in before["inputs"].keys() | after["inputs"].keys()
                      if before["inputs"].get(k) != after["inputs"].get(k)}
    if old.keys() != new.keys():
        global_changes.add("inventory")
    if not before["complete"] or not after["complete"]:
        global_changes.add("incomplete")
    if before["revision"] != after["revision"]:
        global_changes.add("revision")
    full = bool(global_changes - {"measurement", "review", "revision"})
    links, seeds = {}, {}
    for name in old.keys() | new.keys():
        a, b = old.get(name, {}), new.get(name, {})
        links[name] = set(a.get("requires", [])) | set(b.get("requires", []))
        if a != b:
            changed = {k for k in a.keys() | b.keys() if a.get(k) != b.get(k)} - {"content"}
            for reason in changed or {"elaboration"}:
                seeds.setdefault(reason, set()).add(name)
    tasks = set(before["tasks"]) | set(after["tasks"])
    checks = {task: {} for task in sorted(tasks)}
    applicable = _applicable(before["command"])

    def mark(task, reason, inherited=False):
        cause = ("dependency." if inherited else "") + reason
        for check in sorted(applicable & _CHECKS.get(reason, applicable)):
            reasons = checks[task].setdefault(check, [])
            if cause not in reasons:
                reasons.append(cause)

    for reason in sorted(global_changes):
        for task in tasks:
            mark(task, reason)
    # Keep machine comparisons separate from changes to the review or the score context.
    invalid = set(tasks) if full else set()
    consumers = consumers_of(links)
    for reason, direct in sorted(seeds.items()):
        impacted = tasks & downstream(consumers, direct)
        invalid.update(impacted)
        for task in impacted:
            mark(task, reason, task not in direct)
    reasons = sorted(global_changes | seeds.keys())
    return dict(scope="full" if full else "affected" if reasons else "unchanged",
                reasons=reasons, affected=sorted(invalid), unaffected=sorted(tasks - invalid), checks=checks)


def compare(previous, current):
    """Compare only predictions that have fresh, task-specific machine observations."""
    result = {"scope": "full", "comparison": "unavailable", "invocation_id": current["invocation_id"]}
    with suppress(Exception):
        before, after = saved(previous), saved(current)
        result.update(predict(before, after))
        if (after["receipt"] and after["receipt"] != before["receipt"] and before["receipt"]
                and (after["command"] == "prove" or current["initial"] != current["final"])
                and "measurement" not in result["reasons"]):
            checked = set(result["unaffected"]) & before["observations"].keys() & after["observations"].keys()
            if checked:
                changed = sorted(k for k in checked if before["observations"][k] != after["observations"][k])
                result.update(comparison="disagreement" if changed else "match",
                              compared=len(checked), disagreements=changed)
    if "checks" not in result:
        result.update(full(current, "unknown"))
    return result
