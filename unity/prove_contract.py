"""Check the source and the kernel data for Prove targets."""

from __future__ import annotations

import bisect
import difflib
import hashlib
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

_FORBIDDEN = re.compile(r'(sorry|admit|axiom|native_decide)')
_RAW_START = re.compile(r'r(#+)?"')
_CHAR = re.compile(r"'(?:[^'\\\n]|\\(?:x[0-9a-fA-F]{2}|u[0-9a-fA-F]{4}|U[0-9a-fA-F]{8}|.))'")
_DIRECT_INTERPOLATION = re.compile(
    r'\b(?:dbg_trace|throwNamedError(?:At)?|logNamed(?:Error|Warning)(?:At)?)\b|Macro\.trace\b'
)


class SourceScanError(ValueError):
    """Source cannot be safely classified; candidate review must fail closed."""


def _identifier_char(char: str) -> bool:
    r"""Lean 4.28 `isIdRest`; Python's Unicode `\w` is not equivalent."""
    if not char:
        return False
    cp = ord(char)
    return (
        'a' <= char <= 'z' or 'A' <= char <= 'Z' or '0' <= char <= '9'
        or char in "_'!?"
        or (0x3B1 <= cp <= 0x3C9 and cp != 0x3BB)
        or (0x391 <= cp <= 0x3A9 and cp not in (0x3A0, 0x3A3))
        or 0x3CA <= cp <= 0x3FB or 0x1F00 <= cp <= 0x1FFE
        or 0x2100 <= cp <= 0x214F or 0x1D49C <= cp <= 0x1D59F
        or (0xC0 <= cp <= 0xFF and cp not in (0xD7, 0xF7))
        or 0x100 <= cp <= 0x17F or 0x2080 <= cp <= 0x2089
        or 0x2090 <= cp <= 0x209C or 0x1D62 <= cp <= 0x1D6A or cp == 0x2C7C
    )


def _identifier_first(char: str) -> bool:
    if not char:
        return False
    cp = ord(char)
    return _identifier_char(char) and not (
        '0' <= char <= '9' or char in "'!?" or 0x2080 <= cp <= 0x2089
        or 0x2090 <= cp <= 0x209C or 0x1D62 <= cp <= 0x1D6A or cp == 0x2C7C
    )


def _forbidden_matches(text: str):
    for match in _FORBIDDEN.finditer(text):
        before = text[match.start() - 1] if match.start() else ''
        after = text[match.end()] if match.end() < len(text) else ''
        before_dot_ident = (before == '.' and match.start() >= 2
                            and (_identifier_char(text[match.start() - 2])
                                 or text[match.start() - 2] == '»'))
        after_dot_ident = (after == '.' and match.end() + 1 < len(text)
                           and (_identifier_first(text[match.end() + 1])
                                or text[match.end() + 1] == '«'))
        if not (_identifier_char(before) or _identifier_char(after) or before_dot_ident or after_dot_ident):
            yield match


def _code_mask(source: str) -> bytearray:
    """Return one for executable source characters and zero for lexical trivia.

    Interpolated string expressions and quotation code are recursively scanned.
    Ambiguous custom interpolated-string contexts containing a forbidden token
    fail closed rather than treating a possible expression as ordinary text.
    """
    mask = bytearray(b'\1') * len(source)
    n = len(source)

    def hide(start: int, end: int) -> None:
        mask[start:end] = b'\0' * (end - start)

    def block(i: int) -> int:
        start = i
        depth = 1
        i += 2
        while i < n and depth:
            pair = source[i:i + 2]
            if pair == '/-':
                depth += 1; i += 2
            elif pair == '-/':
                depth -= 1; i += 2
            else:
                i += 1
        if depth:
            raise SourceScanError('unterminated Lean block comment')
        hide(start, i)
        return i

    def interp_prefix(i: int) -> bool:
        # Bound lookback; an unknown long-distance custom interpolation with a
        # forbidden token is rejected by the ambiguous-string check below.
        prefix = source[max(0, i - 512):i].rstrip()
        if prefix.endswith('!'):
            return True
        # These built-in commands accept a bare interpolated string argument.
        return bool(_DIRECT_INTERPOLATION.search(prefix.rsplit('\n', 1)[-1]))

    def string(i: int, interpolated: bool) -> int:
        start = i
        i += 1
        chunk = i
        while i < n:
            if source[i] == '\\':
                if i + 1 >= n:
                    raise SourceScanError('unterminated Lean string escape')
                i += 2
            elif source[i] == '"':
                hide(chunk, i + 1)
                if not interpolated:
                    literal = source[start + 1:i]
                    # A parser extension can use even a bare string as an
                    # interpolated string. Its grammar is not available to this
                    # lexical pass, so ambiguous forbidden-token splices fail closed.
                    cursor = 0
                    while cursor < len(literal):
                        if literal[cursor] == '\\':
                            cursor += 2
                        elif literal[cursor] == '{':
                            if any(match.start() > cursor for match in _forbidden_matches(literal)):
                                raise SourceScanError('ambiguous interpolated string containing a forbidden token')
                            cursor += 1
                        else:
                            cursor += 1
                return i + 1
            elif source[i] == '{' and interpolated:
                hide(chunk, i + 1)
                i = code(i + 1, interpolation=True)
                chunk = i
            else:
                i += 1
        raise SourceScanError('unterminated Lean string')

    def code(i: int, interpolation: bool = False) -> int:
        braces = 0
        while i < n:
            pair = source[i:i + 2]
            ch = source[i]
            if pair == '/-':
                i = block(i)
            elif pair == '--':
                end = source.find('\n', i)
                end = n if end < 0 else end
                hide(i, end); i = end
            elif pair == '-/':
                raise SourceScanError('unmatched Lean block comment terminator')
            elif ch == '«':
                end = source.find('»', i + 1)
                if end < 0:
                    raise SourceScanError('unterminated escaped Lean identifier')
                hide(i, end + 1); i = end + 1
            elif ch == 'r' and (i == 0 or not _identifier_char(source[i - 1])):
                raw = _RAW_START.match(source, i)
                if raw:
                    terminator = '"' + (raw.group(1) or '')
                    end = source.find(terminator, raw.end())
                    if end < 0:
                        raise SourceScanError('unterminated Lean raw string')
                    end += len(terminator)
                    hide(i, end); i = end
                else:
                    i += 1
            elif ch == "'" and (i == 0 or not _identifier_char(source[i - 1])):
                char = _CHAR.match(source, i)
                if char:
                    hide(i, char.end()); i = char.end()
                elif i + 1 < n and (source[i + 1] == '\\' or source[i + 1].isalnum()):
                    raise SourceScanError('unsupported or malformed Lean character literal')
                else:
                    # Apostrophes also occur in syntax quotations and identifiers.
                    # Keep unclassified cases visible to the forbidden-token scan.
                    i += 1
            elif ch == '"':
                hide(i, i + 1)
                i = string(i, interp_prefix(i))
            elif interpolation and ch == '{':
                braces += 1; i += 1
            elif interpolation and ch == '}':
                if braces == 0:
                    hide(i, i + 1)
                    return i + 1
                braces -= 1; i += 1
            else:
                i += 1
        if interpolation:
            raise SourceScanError('unterminated Lean string interpolation')
        return i

    code(0)
    return mask


def newly_forbidden(old: str, new: str) -> set[str]:
    """Find candidate tokens not mapped to unchanged executable base spans."""
    old_mask = _code_mask(old)
    new_mask = _code_mask(new)
    matches = [match for match in _forbidden_matches(new)
               if all(new_mask[match.start():match.end()])]
    if not matches:
        return set()
    # Only whole unchanged lines qualify for reuse. This is conservative for
    # edited lines and detects comment-delimiter edits exposing later lines.
    # The default popular-line cutoff bounds repeated-line matching work.
    old_lines, new_lines = old.splitlines(keepends=True), new.splitlines(keepends=True)
    old_offsets, new_offsets = [], []
    offset = 0
    for line in old_lines:
        old_offsets.append(offset); offset += len(line)
    offset = 0
    for line in new_lines:
        new_offsets.append(offset); offset += len(line)
    mapping = {}
    # A complete unchanged old file embedded in the new file is common when
    # headers/footers are added. Locate it in linear time even if every line is
    # identical, avoiding quadratic matching or popular-line false positives.
    embedded = new.find(old) if old else -1
    if embedded >= 0:
        first = bisect.bisect_left(new_offsets, embedded)
        if first < len(new_offsets) and new_offsets[first] == embedded:
            for index, line in enumerate(old_lines):
                if first + index >= len(new_lines) or new_lines[first + index] != line:
                    break
                mapping[first + index] = index
    prefix = 0
    while prefix < min(len(old_lines), len(new_lines)) and old_lines[prefix] == new_lines[prefix]:
        mapping[prefix] = prefix
        prefix += 1
    old_end, new_end = len(old_lines), len(new_lines)
    while old_end > prefix and new_end > prefix and old_lines[old_end - 1] == new_lines[new_end - 1]:
        old_end -= 1; new_end -= 1
        mapping[new_end] = old_end
    for kind, old_start, old_stop, new_start, _ in difflib.SequenceMatcher(
            None, old_lines[prefix:old_end], new_lines[prefix:new_end]).get_opcodes():
        if kind == 'equal':
            mapping.update((prefix + new_start + index, prefix + old_start + index)
                           for index in range(old_stop - old_start))
    found = set()
    for match in matches:
        start, end = match.span()
        line = bisect.bisect_right(new_offsets, start) - 1
        unchanged = False
        if line in mapping and end <= new_offsets[line] + len(new_lines[line]):
            prior = old_offsets[mapping[line]] + start - new_offsets[line]
            unchanged = all(old_mask[prior:prior + end - start])
        if not unchanged:
            found.add(match.group(1))
    return found


def _git_blobs(root: Path, specs: list[str]) -> list[str | None]:
    if any('\n' in spec or '\r' in spec for spec in specs):
        raise SourceScanError('unsupported newline in Lean file path')
    try:
        result = subprocess.run(['git', '-C', str(root), 'cat-file', '--batch'],
                                input=('\n'.join(specs) + '\n').encode(), capture_output=True, check=True)
        data = result.stdout
        pos = 0
        blobs = []
        for _ in specs:
            end = data.index(b'\n', pos)
            header = data[pos:end]; pos = end + 1
            if header.endswith(b' missing'):
                blobs.append(None); continue
            fields = header.split()
            if len(fields) != 3 or fields[1] != b'blob':
                raise SourceScanError('Lean path does not reference a Git blob')
            size = int(fields[2])
            content = data[pos:pos + size]
            if len(content) != size or data[pos + size:pos + size + 1] != b'\n':
                raise SourceScanError('invalid Git blob stream')
            blobs.append(content.decode('utf-8'))
            pos += size + 1
        return blobs
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError, IndexError) as exc:
        if isinstance(exc, SourceScanError):
            raise
        raise SourceScanError(f'cannot read exact Lean source: {type(exc).__name__}') from exc


def scan_git_sources(root: Path, base: str, candidate: str | None = None) -> list[str]:
    """Scan staged Lean files, or an immutable candidate commit for audit tests."""
    command = ['git', '-C', str(root), 'diff', '--name-only', '-z', '--no-renames', '--diff-filter=AM']
    command += ['--cached', base] if candidate is None else [base, candidate]
    try:
        raw = subprocess.check_output(command)
        paths = [part.decode('utf-8') for part in raw.split(b'\0') if part and part.endswith(b'.lean')]
    except (OSError, subprocess.SubprocessError, UnicodeError) as exc:
        raise SourceScanError(f'cannot enumerate changed Lean source: {type(exc).__name__}') from exc
    if not paths:
        return []
    # A Git symlink blob contains a path, not the Lean bytes that the build
    # follows. Refuse such changed sources rather than inspecting the wrong text.
    try:
        base_tree = subprocess.check_output(['git', '-C', str(root), 'ls-tree', '-r', '-z', base])
        if candidate is None:
            candidate_tree = subprocess.check_output(['git', '-C', str(root), 'ls-files', '--stage', '-z'])
        else:
            candidate_tree = subprocess.check_output(['git', '-C', str(root), 'ls-tree', '-r', '-z', candidate])
        def modes(data: bytes) -> dict[str, str]:
            result = {}
            for entry in data.split(b'\0'):
                if entry:
                    metadata, name = entry.split(b'\t', 1)
                    result[name.decode('utf-8')] = metadata.split()[0].decode('ascii')
            return result
        old_modes, new_modes = modes(base_tree), modes(candidate_tree)
        for path in paths:
            if new_modes.get(path) not in {'100644', '100755'} or old_modes.get(path, '100644') not in {'100644', '100755'}:
                raise SourceScanError(f'Lean source is not a regular Git file: {path}')
    except (OSError, subprocess.SubprocessError, UnicodeError, ValueError) as exc:
        if isinstance(exc, SourceScanError):
            raise
        raise SourceScanError(f'cannot inspect Lean file modes: {type(exc).__name__}') from exc
    specs = []
    for path in paths:
        specs += [f'{base}:{path}', f'{candidate}:{path}' if candidate else f':{path}']
    blobs = _git_blobs(root, specs)
    forbidden = set()
    for index, path in enumerate(paths):
        old, new = blobs[index * 2:index * 2 + 2]
        if new is None:
            raise SourceScanError(f'changed Lean file is missing from candidate: {path}')
        try:
            forbidden.update(newly_forbidden(old or '', new))
        except SourceScanError as exc:
            raise SourceScanError(f'{path}: {exc}') from exc
    return sorted(forbidden)


_LEGACY_FIELDS = {'decl', 'level_params', 'type'}
_MODULE_FIELDS = _LEGACY_FIELDS | {'module', 'origins'}


def _digest(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(',', ':'),
                                     ensure_ascii=False).encode()).hexdigest()


def _valid_name(value: object) -> bool:
    """Validate the existing Lean Name encoding without interpreting a type."""
    pending = [value]
    while pending:
        node = pending.pop()
        if not isinstance(node, list) or not node:
            return False
        if node[0] == 'anonymous':
            if len(node) != 1:
                return False
        elif node[0] == 'str':
            if len(node) != 3 or not isinstance(node[2], str):
                return False
            pending.append(node[1])
        elif node[0] == 'num':
            if len(node) != 3 or type(node[2]) is not int or node[2] < 0:
                return False
            pending.append(node[1])
        else:
            return False
    return True


def _payload(value: dict, decl: str) -> dict:
    if not isinstance(value, dict) or set(value) not in (_LEGACY_FIELDS, _MODULE_FIELDS):
        raise ValueError('invalid structural prove target contract')
    if (not isinstance(decl, str) or not decl or value['decl'] != decl
            or not isinstance(value['level_params'], list) or not isinstance(value['type'], list)):
        raise ValueError('structural prove target contract does not match declaration')
    if 'module' in value:
        if not isinstance(value['module'], str) or not value['module'].strip():
            raise ValueError('invalid owning module in structural prove target contract')
        if not isinstance(value['origins'], list):
            raise ValueError('invalid constant origins in structural prove target contract')
        seen = set()
        for origin in value['origins']:
            if (not isinstance(origin, dict) or set(origin) != {'name', 'module'}
                    or not _valid_name(origin['name']) or origin['name'] == ['anonymous']
                    or (origin['module'] is not None and (
                        not isinstance(origin['module'], str) or not origin['module'].strip()))):
                raise ValueError('invalid constant origin in structural prove target contract')
            identity = json.dumps(origin['name'], separators=(',', ':'), ensure_ascii=False)
            if identity in seen:
                raise ValueError('duplicate constant origin in structural prove target contract')
            seen.add(identity)
    return dict(value)


def freeze_contract(value: dict, decl: str) -> dict:
    payload = _payload(value, decl)
    return {**payload, 'sha256': _digest(payload)}


def _validate(contract: dict, decl: str) -> dict:
    if (not isinstance(contract, dict)
            or set(contract) not in (_LEGACY_FIELDS | {'sha256'}, _MODULE_FIELDS | {'sha256'})):
        raise ValueError('missing or malformed structural prove target contract')
    payload = _payload({key: value for key, value in contract.items() if key != 'sha256'}, decl)
    if not isinstance(contract['sha256'], str) or contract['sha256'] != _digest(payload):
        raise ValueError('structural prove target contract digest mismatch')
    return payload


def _merge_rows(rows: list, modules: list[str]) -> tuple[dict, dict[str, list[str]]]:
    """Keep owning-module identities and resolve edges in their original environments."""
    inventory = set(modules)
    owned = {}
    owners: dict[str, list[str]] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('invalid declaration metadata row')
        name, module = row.get('name'), row.get('module')
        if not isinstance(name, str) or not name or not isinstance(module, str) or module not in inventory:
            raise ValueError('invalid declaration name or owning module')
        identity = (module, name)
        if identity in owned:
            raise ValueError(f'duplicate declaration metadata for {module}:{name}')
        deps, dependency_modules = row.get('deps'), row.get('dependency_modules')
        if (not isinstance(deps, list) or any(not isinstance(dep, str) or not dep for dep in deps)
                or len(deps) != len(set(deps)) or not isinstance(dependency_modules, dict)
                or set(dependency_modules) != set(deps)):
            raise ValueError(f'invalid dependency metadata for {module}:{name}')
        if 'contract' in row:
            contract = _payload(row['contract'], name)
            if contract.get('module', module) != module:
                raise ValueError(f'contract owner does not match declaration {module}:{name}')
        owned[identity] = row
        owners.setdefault(name, []).append(module)
    duplicates = {name: sorted(values) for name, values in owners.items() if len(values) > 1}
    identities = {identity: (f'{identity[0]}:{identity[1]}' if identity[1] in duplicates else identity[1])
                  for identity in owned}
    if len(set(identities.values())) != len(identities):
        raise ValueError('module-qualified declaration key collision')
    kernel = {}
    for identity, row in owned.items():
        deps = []
        for name in row['deps']:
            module = row['dependency_modules'][name]
            if not isinstance(module, str) or (module, name) not in identities:
                raise ValueError(f'unresolved dependency {module}:{name} from {identity[0]}:{identity[1]}')
            deps.append(identities[(module, name)])
        kernel[identities[identity]] = {**row, 'deps': deps}
    return kernel, duplicates


def _validate_owned_names(value: object, modules: list[str], kernel: dict) -> dict[str, list[str]]:
    """Validate all owned constants, including names omitted from target metadata."""
    if not isinstance(value, list):
        raise ValueError('invalid complete owned-name inventory')
    inventory = set(modules)
    pairs = set()
    owners: dict[str, list[str]] = {}
    for item in value:
        if not isinstance(item, dict) or set(item) != {'name', 'module'}:
            raise ValueError('invalid complete owned-name inventory entry')
        name, module = item['name'], item['module']
        if not isinstance(name, str) or not name or not isinstance(module, str) or module not in inventory:
            raise ValueError('invalid constant name or module in complete owned-name inventory')
        pair = (module, name)
        if pair in pairs:
            raise ValueError(f'duplicate owned-name inventory entry for {module}:{name}')
        pairs.add(pair)
        owners.setdefault(name, []).append(module)
    for row in kernel.values():
        if (row['module'], row['name']) not in pairs:
            raise ValueError(f'declaration is missing from owned-name inventory: {row["module"]}:{row["name"]}')
    return {name: sorted(values) for name, values in owners.items() if len(values) > 1}


def inspect(project_root: Path, *, decl: str | None = None, contract: dict | None = None) -> tuple[dict, dict | None]:
    """Extract project kernel metadata, optionally checking a frozen exact target contract.

    Returns (declarations, check). check is None for discovery, otherwise a dict
    with boolean ``passed``. Failures to inspect raise ValueError and never fall
    back to source or printed types. Build exactly the complete module inventory
    that the inspector imports, including modules outside default Lake targets.
    """
    from . import blueprint
    root = Path(project_root)
    modules = ['.'.join(path.relative_to(root).with_suffix('').parts)
               for path in blueprint._project_lean_files(root)]
    if not modules:
        raise ValueError('no Lean modules found for prove contract inspection')
    if (decl is None) != (contract is None):
        raise ValueError('declaration and contract must be provided together')
    payload = _validate(contract, decl) if decl is not None else None
    script = Path(__file__).with_suffix('.lean')
    environment = dict(os.environ)
    environment['PATH'] = environment.get('PATH', '') + os.pathsep + str(Path.home() / '.elan' / 'bin')
    try:
        # A plain `lake build` only covers default targets and their imports.
        # Keep nondefault/unreferenced project modules in the inspection scope,
        # and refresh their oleans instead of importing missing or stale output.
        build = subprocess.run(
            ['lake', 'build', *(f'+{module}:olean' for module in modules)],
            cwd=root, capture_output=True, text=True, env=environment,
        )
        if build.returncode != 0:
            output = '\n'.join(part for part in (build.stdout, build.stderr) if part)
            raise ValueError('Lean prove inspection module build failed: ' + output[-4000:])
        with tempfile.TemporaryDirectory(prefix='unity-prove-contract-') as temp:
            args = ['lake', 'env', 'lean', '--run', str(script), *modules]
            if payload is not None:
                input_path = Path(temp) / 'contract.json'
                input_path.write_text(json.dumps(payload, ensure_ascii=False))
                args += ['--', str(input_path)]
            result = subprocess.run(args, cwd=root, capture_output=True, text=True, timeout=300, env=environment)
        if result.returncode != 0:
            raise ValueError('Lean prove contract inspector failed: ' + result.stderr[-2000:])
        data = json.loads(result.stdout.strip().splitlines()[-1])
        rows = data['declarations']
        if not isinstance(rows, list):
            raise ValueError('invalid declaration metadata')
        kernel, _ = _merge_rows(rows, modules)
        duplicates = _validate_owned_names(data['owned_names'], modules, kernel)
        if payload is not None and 'module' not in payload and duplicates:
            detail = '; '.join(f'{name} ({", ".join(owners)})' for name, owners in sorted(duplicates.items()))
            raise ValueError('legacy prove contract requires a collision-free project: ' + detail)
        check = data.get('signature_check')
        if decl is not None and (not isinstance(check, dict) or not isinstance(check.get('passed'), bool)):
            raise ValueError('invalid kernel signature check result')
        if decl is not None and check.get('passed') is True:
            matches = [row for row in kernel.values() if row['name'] == decl
                       and ('module' not in payload or row['module'] == payload['module'])]
            if len(matches) != 1 or (check.get('module') is not None and check['module'] != matches[0]['module']):
                raise ValueError('kernel signature check does not identify the exact owning module')
        return kernel, check
    except (OSError, subprocess.TimeoutExpired, IndexError, KeyError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f'Lean prove contract inspection failed: {type(exc).__name__}') from exc


def check_signature(project_root: Path, decl: str, contract: dict) -> dict:
    """Return a kernel assignment check for an exact target and frozen contract."""
    _, check = inspect(project_root, decl=decl, contract=contract)
    return check
