"""Read Lake workspace data and check Lean module ownership."""

from __future__ import annotations

import json
from pathlib import Path

from . import native


def run(jobs, root: Path, command: list[str]):
    """Run the workspace inspector with the build lock."""
    return native.run(jobs, root, command, name="workspace",
                      error="Lake workspace inspection failed: ")


def _checked_files(root: Path, files: list[str]) -> list[str]:
    """Check each path and remove duplicate paths."""
    checked = []
    for name in files:
        if not isinstance(name, str) or not name or "\x00" in name:
            raise ValueError("invalid project source path")
        path = Path(name)
        if (path.is_absolute() or ".." in path.parts or path.suffix != ".lean"
                or path.as_posix() != name):
            raise ValueError(f"invalid project source path: {name}")
        source = root / path
        if (any(part.is_symlink() for part in (source, *source.parents))
                or not source.is_file() or source.resolve() != source):
            raise ValueError(f"project source is missing or noncanonical: {name}")
        if name not in checked:
            checked.append(name)
    return checked


def _read_json(result, action: str):
    """Read the last line of output as JSON."""
    try:
        return json.loads(result.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError) as exc:
        raise ValueError(f"Lake workspace {action} did not return JSON") from exc


def _report(result, *, action: str) -> dict:
    """Read the report and reject the first set of reported problems."""
    report = _read_json(result, action)
    if not isinstance(report, dict) or not isinstance(report.get("issues"), list):
        raise ValueError(f"Lake workspace {action} returned an incomplete report")
    if report["issues"]:
        raise ValueError(f"Lake workspace {action} failed: " + "; ".join(map(str, report["issues"])))
    return report


def discover(run_command, root: Path, files: list[str], executable: Path, *,
             lake_args=(), report_reader=None) -> dict:
    """Read the module map. Check ownership only for projects that report it."""
    options = [part for arg in lake_args for part in ("--lake-option", *arg[2:].split("=", 1))]
    result = run_command(root, ["lake", *lake_args, "env", str(executable), *options, *files])
    if report_reader is None:
        # The original inspectors check the report structure before the issues.
        report = _read_json(result, "inspector")
    else:
        report = report_reader(result, action="inspector")
    if (not isinstance(report, dict) or not isinstance(report.get("modules"), dict)
            or not isinstance(report.get("traces"), dict)
            or not isinstance(report.get("build_dir"), str)
            or not isinstance(report.get("source_roots"), list)
            or not isinstance(report.get("unmatched"), list)
            or not isinstance(report.get("issues"), list)):
        raise ValueError("Lake workspace inspector returned an incomplete report")
    if report_reader is None:
        if report["issues"]:
            raise ValueError("Lake workspace inspection failed: " + "; ".join(map(str, report["issues"])))
    else:
        _check_ownership(report)
    return report


def _check_ownership(report: dict) -> None:
    """Check each owner and the optional list of default build targets."""
    if not isinstance(report.get("module_owners"), dict) or not isinstance(report.get("libraries"), list):
        raise ValueError("Lake workspace inspector returned an incomplete report")
    if (any(not isinstance(name, str) or not name for name in report["libraries"])
            or len(set(report["libraries"])) != len(report["libraries"])
            or set(report["module_owners"]) != set(report["modules"])):
        raise ValueError("Lake workspace inspector returned inconsistent ownership")
    for name, owners in report["module_owners"].items():
        if (not isinstance(owners, dict) or set(owners) != {"libraries", "executables"}
                or any(not isinstance(owners[key], list)
                       or any(not isinstance(value, str) or not value for value in owners[key])
                       or len(set(owners[key])) != len(owners[key])
                       for key in ("libraries", "executables"))
                or not (owners["libraries"] or owners["executables"])
                or not set(owners["libraries"]).issubset(report["libraries"])):
            raise ValueError(f"Lake workspace inspector returned invalid ownership for {name}")
    # Legacy fixtures may omit these fields; the changes policy requires them
    # explicitly before making any default-build coverage claim.
    if "default_modules" in report or "unknown_default_targets" in report:
        defaults = report.get("default_modules")
        unknown = report.get("unknown_default_targets")
        if (not isinstance(defaults, dict)
                or any(not isinstance(p, str) or not isinstance(m, str) or not m
                       for p, m in defaults.items())
                or not isinstance(unknown, list)
                or any(not isinstance(t, str) or not t for t in unknown)):
            raise ValueError("Lake workspace inspector returned invalid default-target coverage")


def read_imports(run_command, report_reader, root: Path, files: list[str], executable: Path, *,
                 lake_args=()) -> dict[str, list[str]]:
    """Read direct imports from each Lean header. Check each list of names."""
    result = run_command(root, ["lake", *lake_args, "env", str(executable), "--imports", *files])
    report = report_reader(result, action="import reader")
    imports = report.get("imports")
    if (not isinstance(imports, dict) or set(imports) != set(files)
            or any(not isinstance(names, list)
                   or any(not isinstance(name, str) or not name for name in names)
                   or len(set(names)) != len(names) for names in imports.values())):
        raise ValueError("Lake workspace import reader returned an incomplete import report")
    return imports
