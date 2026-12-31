#!/usr/bin/env python3
"""CI workflow policy checks. Does not call GitHub.

The benchmark-alert test runs that step under pwsh with the Actions runner
wrapper. It does not dispatch a workflow.
"""

from __future__ import annotations

import inspect
import json
import os
import posixpath
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import mutation_ai_outcomes  # noqa: E402

CONCURRENCY_GROUP = "group: ${{ github.workflow }}-${{ github.ref }}"
CONCURRENCY_CANCEL = "cancel-in-progress: ${{ github.event_name == 'pull_request' }}"

POLICY_ACTIONS = (
    "actions/checkout",
    "actions/upload-artifact",
    "actions/download-artifact",
    "actions/cache",
    "actions/github-script",
)
EXPECTED_POLICY_ACTIONS = frozenset(
    {
        "actions/checkout",
        "actions/upload-artifact",
        "actions/download-artifact",
        "actions/cache",
        "actions/github-script",
    }
)
ACTION_MAJOR_FLOORS: dict[str, int] = {
    "actions/checkout": 7,
    "actions/upload-artifact": 4,
    "actions/download-artifact": 4,
    "actions/cache": 4,
    "actions/github-script": 7,
}
PINNED_ACTION_MAJOR_FLOORS: dict[str, int] = {
    "actions/checkout": 7,
    "actions/upload-artifact": 4,
    "actions/download-artifact": 4,
    "actions/cache": 4,
    "actions/github-script": 7,
}
# Hardcoded refs one major below each pinned floor (not derived from ACTION_MAJOR_FLOORS).
BELOW_FLOOR_MAJOR_TAG_BY_ACTION: dict[str, str] = {
    "actions/checkout": "v6",
    "actions/upload-artifact": "v3",
    "actions/download-artifact": "v3",
    "actions/cache": "v3",
    "actions/github-script": "v6",
}
AT_FLOOR_MAJOR_TAG_BY_ACTION: dict[str, str] = {
    "actions/checkout": "v7",
    "actions/upload-artifact": "v4",
    "actions/download-artifact": "v4",
    "actions/cache": "v4",
    "actions/github-script": "v7",
}
_POLICY_ACTION_PATTERN = "|".join(re.escape(action) for action in POLICY_ACTIONS)
ACTION_USES_RE = re.compile(
    rf"uses:\s*(?P<action>{_POLICY_ACTION_PATTERN})@(?P<ref>[^\s#]+)"
)
UNPINNED_BRANCH_REFS = frozenset({"main", "master", "HEAD", "latest", "release"})
UNPINNED_REF_MSG = "unpinned action ref"
NON_SHA_TAG_MSG = "must be a 40-char SHA or major tag vN"
BELOW_FLOOR_MSG = "below major floor"

SCCACHE_ACTION_OWNER = "mozilla-actions"
SCCACHE_ACTION_REPO = "sccache-action"
PINNED_SCCACHE_VERSION = "v0.19.0"
EXPECTED_SCCACHE_ACTION_STEPS = 10
# Reviewed names the pinned setup writes. A run script, env value, with
# input, shell, matrix value, input default, container, service, or invoked
# script may spell these. RUSTC_WRAPPER may equal sccache. Any other literal
# sccache is a violation. The stats line is the one command the workflows run.
_PINNED_REPO = "mozilla-actions/sccache-action"
_PINNED_REF = "v0.0.11"
# v0.0.11 is an annotated tag. uses: needs the commit, not the tag object.
_PINNED_SCCACHE_SHA = "fc920bf0ec8de6ee65d409111f7ec508035751ba"
_PINNED_REFS = frozenset({_PINNED_REF, _PINNED_SCCACHE_SHA})
_FOLLOW_MAX = 2
_SCRIPT_STEPS = 32
BENIGN_ENV_NAMES = {
    "SCCACHE_GHA_ENABLED",
    "SCCACHE_CACHE_SIZE",
    "SCCACHE_IDLE_TIMEOUT",
    "SCCACHE_GHA_RW_MODE",
}
_STATS_LINE = re.compile(r"(?i)\s*sccache\s+--show-stats\s*(?:\|\|\s*true\s*)?")
_WRAPPER_ASSIGN = re.compile(
    r"(?i)(?<![A-Za-z0-9_])rustc_wrapper\s*=\s*(?:([\"'])sccache\1|sccache(?![A-Za-z0-9_]))"
)
_LITERAL = re.compile(r"(?i)sccache")
_SCRIPT_EXTS = (".sh", ".ps1", ".py")
_NODE_JS = re.compile(r"(?i)(?<![A-Za-z0-9_])node(?:js)?(?![A-Za-z0-9_])")
_NODE_JS_ARG = re.compile(
    r"(?i)(?:--[A-Za-z0-9][A-Za-z0-9-]*=)?(?P<path>[^\s\"'`;&|<>()$]*\.js)(?![A-Za-z0-9_])"
)
_DIR_CHANGE_WORDS = ("cd", "pushd", "set-location", "push-location")
_DIR_CHANGE = re.compile(
    "(?i)(?<![A-Za-z0-9_])(?:" + "|".join(_DIR_CHANGE_WORDS) + ")(?![A-Za-z0-9_])"
)


class _Seen(set[Path]):
    """Paths already opened. dir_changed holds those with a directory-change word."""

    def __new__(cls) -> _Seen:
        seen = set.__new__(cls)
        seen.dir_changed = set()
        return seen


def _note_dir_change(seen: _Seen, candidate: Path, body: str) -> bool:
    """Remember that candidate's text has a directory-change word."""
    if _DIR_CHANGE.search(body) is None:
        return False
    seen.dir_changed.add(candidate)
    return True


def _bare_entry_outside(root: Path, name: str) -> bool:
    """True when one bare directory entry resolves outside root."""
    folded = name.casefold()
    children = list(root.iterdir())
    exact = [child for child in children if child.name == name]
    if exact:
        chosen = exact[0]
    else:
        folded_matches = [child for child in children if child.name.casefold() == folded]
        if len(folded_matches) != 1:
            return False
        chosen = folded_matches[0]
    try:
        chosen.resolve().relative_to(root.resolve())
    except ValueError:
        return True
    return False


def _literal_left(text: object) -> bool:
    """True when text still spells sccache after the reviewed allowlist."""
    if not isinstance(text, str):
        return False
    lines_in = text.splitlines()
    if not lines_in:
        lines_in = [text]
    kept: list[str] = []
    for line in lines_in:
        if _STATS_LINE.fullmatch(line):
            kept.append("")
        else:
            kept.append(line)
    masked = "\n".join(kept)
    masked = _WRAPPER_ASSIGN.sub(" ", masked)
    for name in BENIGN_ENV_NAMES:
        masked = re.sub(
            rf"(?i)(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])",
            " ",
            masked,
        )
    return _LITERAL.search(masked) is not None


def _node_js_paths(text: str) -> list[str]:
    found: list[str] = []
    cursor = 0
    while True:
        match = _NODE_JS.search(text, cursor)
        if match is None:
            break
        rest_start = match.end()
        stop = re.search(r"[\"'`;&|<>()$]", text[rest_start:])
        rest_end = len(text) if stop is None else rest_start + stop.start()
        for raw in text[rest_start:rest_end].split():
            arg = _NODE_JS_ARG.match(raw)
            if arg is None:
                continue
            found.append(arg.group("path").replace("\\", "/"))
        cursor = rest_end
    return found


def _casefold_file(root: Path, rel: str) -> Path | None:
    """File at rel, or the one directory entry whose name casefolds to a bare miss."""
    normalized = rel.replace("\\", "/")
    candidate = _sccache_inside(root, normalized)
    if not isinstance(candidate, Path):
        return None
    if candidate.is_file():
        return candidate
    _parent, _sep, base = normalized.rpartition("/")
    folded = base.casefold()
    matches: list[Path] = []
    try:
        children = list(candidate.parent.iterdir())
    except OSError:
        return None
    for child in children:
        if child.is_file() and child.name.casefold() == folded:
            matches.append(child)
    if len(matches) != 1:
        return None
    chosen = matches[0]
    try:
        chosen.resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return chosen


def _take_casefold(root: Path, rel: str) -> Path | None:
    found = _casefold_file(root, rel)
    if isinstance(found, Path) or found is None:
        return found
    raise TypeError(type(found).__name__)


def _script_tokens(text: object) -> list[str]:
    if not isinstance(text, str):
        return []
    found: list[str] = []
    for raw in re.split(r"[\s\"'`;&|<>()$]+", text):
        if raw == "":
            continue
        lowered = raw.replace("\\", "/").casefold()
        if lowered.endswith(_SCRIPT_EXTS):
            found.append(raw.replace("\\", "/"))
    found.extend(_node_js_paths(text))
    return found


def _sccache_inside(root: Path, rel: str) -> Path | None:
    root_real = root.resolve()
    candidate = (root / rel).resolve()
    try:
        candidate.relative_to(root_real)
    except ValueError:
        return None
    return candidate


def _read_text(candidate: Path | None) -> str | None:
    if not isinstance(candidate, Path):
        return None
    try:
        return candidate.read_text(encoding="utf-8")
    except OSError:
        return None


def _load_doc(text: str, path: str, violations: list[str]) -> object:
    doc = None
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        violations.append(f"{path}: YAML parse error: {exc}")
        doc = None
    return doc


def _note(violations: list[str], path: str, where: str, reason: str) -> None:
    violations.append(f"{path}: {where}: {reason}")


def _collect_literals(value: object, path: str, where: str, problems: list[str]) -> None:
    if isinstance(value, str):
        if _literal_left(value):
            problems.append(f"{path}: {where}: literal sccache")
    elif isinstance(value, list):
        for item in value:
            _collect_literals(item, path, where, problems)
    elif isinstance(value, dict):
        for key, item in value.items():
            if isinstance(key, str):
                if _literal_left(key):
                    problems.append(f"{path}: {where}: literal sccache")
            else:
                problems.append(f"{path}: {where}: env key is not a string")
            _collect_literals(item, path, where, problems)


def _env_problems(env: object, path: str, where: str) -> list[str]:
    if not isinstance(env, dict):
        return [f"{path}: {where}: env value is not a mapping"]
    problems: list[str] = []
    allowed = {name.casefold() for name in BENIGN_ENV_NAMES}
    for key, value in env.items():
        if not isinstance(key, str):
            problems.append(f"{path}: {where}: env key is not a string")
            continue
        folded = key.casefold()
        if folded == "rustc_wrapper":
            if isinstance(value, str):
                if value.casefold() == "sccache":
                    continue
                _collect_literals(value, path, where, problems)
            else:
                _collect_literals(value, path, where, problems)
            continue
        if folded in allowed:
            _collect_literals(value, path, where, problems)
            continue
        if _LITERAL.search(key) is not None:
            problems.append(f"{path}: {where}: literal sccache")
        _collect_literals(value, path, where, problems)
    return problems


def _pin_problems(step: dict, path: str, where: str) -> list[str]:
    data = step.get("with")
    if not isinstance(data, dict):
        return [f"{path}: {where}: unpinned sccache action"]
    folded: list[str] = []
    for key in data:
        if isinstance(key, str) and key.casefold() == "version":
            folded.append(key)
    if folded != ["version"]:
        return [f"{path}: {where}: unpinned sccache action"]
    version = data.get("version")
    if not isinstance(version, str):
        return [f"{path}: {where}: unpinned sccache action"]
    if version != PINNED_SCCACHE_VERSION:
        return [f"{path}: {where}: unpinned sccache action"]
    return []


def _with_problems(step: dict, path: str, where: str) -> list[str]:
    if "with" not in step:
        return []
    data = step.get("with")
    if not isinstance(data, dict):
        if isinstance(data, str):
            if _literal_left(data):
                return [f"{path}: {where}: literal sccache"]
        return [f"{path}: {where}: with value is not a mapping"]
    problems: list[str] = []
    for key, value in data.items():
        if not isinstance(key, str):
            problems.append(f"{path}: {where}: with key is not a string")
            continue
        if _literal_left(key):
            problems.append(f"{path}: {where}: literal sccache")
        _collect_literals(value, path, where, problems)
    return problems


def _split_action(text: str) -> tuple[str, str] | None:
    if "@" not in text:
        return None
    repo, ref = text.rsplit("@", 1)
    if repo.count("/") != 1:
        return None
    return repo.casefold(), ref


def _is_local(text: str) -> bool:
    if text.startswith("./"):
        return True
    return text.startswith("../")


def _dir_spec(value: object) -> tuple[str, bool]:
    """Relative directory, and whether an expression left it unresolved."""
    if not isinstance(value, str):
        return "", False
    text = value.replace("\\", "/")
    if "${{" in text:
        return "", True
    return text, False


def _run_defaults(node: dict) -> tuple[str, bool, object]:
    defaults = node.get("defaults")
    if isinstance(defaults, dict):
        run = defaults.get("run")
        if isinstance(run, dict):
            directory, unresolved = _dir_spec(run.get("working-directory"))
            return directory, unresolved, run.get("shell")
    return "", False, None


def _note_literal(value: object, path: str, where: str, violations: list[str]) -> None:
    if _literal_left(value):
        _note(violations, path, where, "literal sccache")


def _follow_default(
    value: object,
    path: str,
    where: str,
    root: Path | None,
    seen: set[Path],
    violations: list[str],
) -> None:
    _note_literal(value, path, where, violations)
    if isinstance(value, str):
        _follow_scripts(value, path, where, root, seen, violations, "")


def _scan_dispatch_inputs(
    doc: dict,
    path: str,
    violations: list[str],
    root: Path | None,
    seen: set[Path],
) -> None:
    event = doc.get("on")
    if not isinstance(event, dict):
        event = doc.get(True)
    if not isinstance(event, dict):
        return
    for event_name in ("workflow_dispatch", "workflow_call"):
        block = event.get(event_name)
        if not isinstance(block, dict):
            continue
        inputs = block.get("inputs")
        if not isinstance(inputs, dict):
            continue
        for name, spec in inputs.items():
            if isinstance(spec, dict):
                _follow_default(
                    spec.get("default"),
                    path,
                    f"on.{event_name}.inputs.{name}.default",
                    root,
                    seen,
                    violations,
                )


def _scan_action_inputs(
    doc: dict,
    path: str,
    violations: list[str],
    root: Path | None,
    seen: set[Path],
) -> None:
    inputs = doc.get("inputs")
    if not isinstance(inputs, dict):
        return
    for name, spec in inputs.items():
        if isinstance(spec, dict):
            _follow_default(
                spec.get("default"),
                path,
                f"inputs.{name}.default",
                root,
                seen,
                violations,
            )


def _scan_matrix(job: dict, path: str, where: str, violations: list[str]) -> None:
    strategy = job.get("strategy")
    if not isinstance(strategy, dict):
        return
    matrix = strategy.get("matrix")
    if matrix is None:
        return
    problems: list[str] = []
    _collect_literals(matrix, path, f"{where}.strategy.matrix", problems)
    violations.extend(problems)


def _scan_container(
    value: object,
    path: str,
    where: str,
    violations: list[str],
    root: Path | None,
    seen: set[Path],
) -> None:
    if isinstance(value, str):
        _note_literal(value, path, where, violations)
        return
    if not isinstance(value, dict):
        return
    _note_literal(value.get("image"), path, f"{where}.image", violations)
    options = value.get("options")
    _note_literal(options, path, f"{where}.options", violations)
    if isinstance(options, str):
        _follow_scripts(options, path, f"{where}.options", root, seen, violations, "")
    if "env" in value:
        violations.extend(_env_problems(value.get("env"), path, f"{where}.env"))


def _scan_services(
    job: dict,
    path: str,
    where: str,
    violations: list[str],
    root: Path | None,
    seen: set[Path],
) -> None:
    services = job.get("services")
    if not isinstance(services, dict):
        return
    for name, spec in services.items():
        service_where = f"{where}.services.{name}"
        if isinstance(name, str):
            _note_literal(name, path, service_where, violations)
        _scan_container(spec, path, service_where, violations, root, seen)


def _action_base(path: str) -> str:
    prefix, _sep, name = path.rpartition("/")
    if name.casefold() == "action.yml" or name.casefold() == "action.yaml":
        return prefix
    return ""


def _join_action(base: str, rel: str) -> str:
    token = rel.replace("\\", "/")
    if base != "":
        token = base + "/" + token
    return posixpath.normpath(token)


def _open_script(
    token: str,
    path: str,
    where: str,
    root: Path | None,
    seen: set[Path],
    violations: list[str],
) -> None:
    if root is None:
        _note(violations, path, where, f"script was not loaded: {token}")
        return
    candidate = _sccache_inside(root, token)
    body = _read_text(candidate)
    if isinstance(body, str):
        if candidate in seen:
            return
        seen.add(candidate)
        rel = str(candidate.relative_to(root.resolve())).replace("\\", "/")
        if _literal_left(body):
            violations.append(f"{rel}: script: literal sccache")
        _note_dir_change(seen, candidate, body)
        parent = candidate.parent
        try:
            opened_dir = str(parent.relative_to(root.resolve())).replace("\\", "/")
        except ValueError:
            opened_dir = ""
        if opened_dir == ".":
            opened_dir = ""
        _follow_scripts(body, rel, "script", root, seen, violations, opened_dir)
        return
    _note(violations, path, where, f"script was not loaded: {token}")


def _follow_node(runs: dict, path: str, root: Path | None, seen: set[Path], violations: list[str]) -> None:
    using = runs.get("using")
    if not isinstance(using, str):
        return
    if not using.casefold().startswith("node"):
        return
    base = _action_base(path)
    for key in ("main", "pre", "post"):
        rel = runs.get(key)
        if not isinstance(rel, str):
            continue
        token = rel.replace("\\", "/")
        if base != "":
            token = base + "/" + token
        _open_script(token, path, f"runs.{key}", root, seen, violations)


def _follow_docker(runs: dict, path: str, root: Path | None, seen: set[Path], violations: list[str]) -> None:
    using = runs.get("using")
    if not isinstance(using, str):
        return
    if using.casefold() != "docker":
        return
    base = _action_base(path)
    image = runs.get("image")
    if isinstance(image, str) and "://" not in image:
        _open_script(_join_action(base, image), path, "runs.image", root, seen, violations)
    for key in ("entrypoint", "pre-entrypoint", "post-entrypoint"):
        rel = runs.get(key)
        if not isinstance(rel, str) or "://" in rel:
            continue
        lowered = rel.replace("\\", "/").casefold()
        if lowered.endswith(_SCRIPT_EXTS) or "/" in lowered or lowered.startswith("."):
            _open_script(_join_action(base, rel), path, f"runs.{key}", root, seen, violations)


def _follow_scripts(
    script: str,
    path: str,
    where: str,
    root: Path | None,
    seen: set[Path],
    violations: list[str],
    workdir: str,
    unresolved: bool = False,
) -> None:
    if not isinstance(script, str):
        raise TypeError(type(script).__name__)
    pending: list[tuple[str, str, str]] = [(script, path, where)]
    steps_left = _SCRIPT_STEPS
    while pending:
        current, cur_path, cur_step = pending.pop()
        dir_changed = _DIR_CHANGE.search(current) is not None
        for token in _script_tokens(current):
            if steps_left <= 0:
                _note(violations, path, where, "script follow stopped before every script was read")
                return
            steps_left -= 1
            bare_name = "/" not in token and not token.startswith(".")
            if unresolved or dir_changed:
                _note(violations, cur_path, cur_step, f"script was not loaded: {token}")
                continue
            load_as = token
            if workdir != "":
                load_as = posixpath.normpath(posixpath.join(workdir, token))
            if root is None:
                if bare_name and workdir == "":
                    continue
                _note(violations, cur_path, cur_step, f"script was not loaded: {token}")
                continue
            if bare_name:
                candidate = _take_casefold(root, load_as)
            else:
                candidate = _sccache_inside(root, load_as)
            body = _read_text(candidate)
            if isinstance(body, str):
                if isinstance(candidate, Path):
                    if candidate in seen:
                        if candidate in seen.dir_changed:
                            dir_changed = True
                        continue
                    seen.add(candidate)
                    rel = str(candidate.relative_to(root.resolve())).replace("\\", "/")
                    if _literal_left(body):
                        violations.append(f"{rel}: script: literal sccache")
                    if _note_dir_change(seen, candidate, body) is True:
                        dir_changed = True
                    pending.append((body, rel, "script"))
                    continue
            if bare_name and workdir == "":
                if _bare_entry_outside(root, load_as) is not True:
                    continue
            _note(violations, cur_path, cur_step, f"script was not loaded: {load_as}")


def _follow_local(
    uses: str,
    path: str,
    where: str,
    root: Path | None,
    seen: set[Path],
    violations: list[str],
    sites: list[str] | None,
    depth: int,
) -> None:
    if root is None:
        _note(violations, path, where, "local action was not loaded")
        return
    target = _sccache_inside(root, uses)
    chosen: Path | None = None
    if isinstance(target, Path):
        if target.is_dir():
            yml = target / "action.yml"
            if yml.is_file():
                chosen = yml
            else:
                yaml_file = target / "action.yaml"
                if yaml_file.is_file():
                    chosen = yaml_file
        elif target.is_file():
            chosen = target
    if isinstance(chosen, Path):
        rel = str(chosen.relative_to(root.resolve())).replace("\\", "/")
        body = _read_text(chosen)
        if isinstance(body, str):
            violations.extend(
                sccache_pin_violations(
                    body,
                    path=rel,
                    root=root,
                    seen=seen,
                    sites=sites,
                    depth=depth + 1,
                )
            )
            return
    if ".." in uses.split("/"):
        _note(violations, path, where, "local action path escapes the repo")
        return
    _note(violations, path, where, "local action file is missing")


def _check_uses(
    uses: object,
    step: dict,
    path: str,
    where: str,
    root: Path | None,
    seen: set[Path],
    violations: list[str],
    sites: list[str] | None,
    depth: int,
) -> None:
    if not isinstance(uses, str):
        _note(violations, path, where, "uses value is not a string")
        return
    text = uses.strip()
    if _is_local(text):
        _follow_local(text, path, where, root, seen, violations, sites, depth)
        violations.extend(_with_problems(step, path, where))
        return
    parsed = _split_action(text)
    repo = ""
    ref = ""
    if isinstance(parsed, tuple):
        try:
            if len(parsed) == 2:
                if isinstance(parsed[0], str):
                    repo = parsed[0]
                if isinstance(parsed[1], str):
                    ref = parsed[1]
        except TypeError:
            repo = ""
            ref = ""
    if repo == _PINNED_REPO:
        if sites is not None:
            sites.append(f"{path}: {where}")
        if ref not in _PINNED_REFS:
            _note(violations, path, where, "unpinned sccache action")
        else:
            violations.extend(_pin_problems(step, path, where))
        violations.extend(_with_problems(step, path, where))
        return
    if _literal_left(text):
        _note(violations, path, where, "literal sccache")
    violations.extend(_with_problems(step, path, where))


def _check_step(
    step: object,
    path: str,
    where: str,
    root: Path | None,
    seen: set[Path],
    violations: list[str],
    sites: list[str] | None,
    depth: int,
    workdir: str,
    unresolved: bool,
) -> None:
    if not isinstance(step, dict):
        if isinstance(step, str):
            if _literal_left(step):
                _note(violations, path, where, "literal sccache")
        return
    step_dir = workdir
    step_unresolved = unresolved
    local, local_unresolved = _dir_spec(step.get("working-directory"))
    if local_unresolved:
        step_dir = ""
        step_unresolved = True
    elif local != "":
        step_dir = local
        step_unresolved = False
    shell = step.get("shell")
    _note_literal(shell, path, f"{where}.shell", violations)
    if isinstance(shell, str):
        _follow_scripts(
            shell, path, f"{where}.shell", root, seen, violations, step_dir, step_unresolved
        )
    if "env" in step:
        violations.extend(_env_problems(step.get("env"), path, f"{where}.env"))
    if "uses" in step:
        _check_uses(
            step.get("uses"),
            step,
            path,
            where,
            root,
            seen,
            violations,
            sites,
            depth,
        )
    if "run" in step:
        run = step.get("run")
        if not isinstance(run, str):
            _note(violations, path, where, "run value is not a string")
        else:
            if _literal_left(run):
                _note(violations, path, where, "literal sccache")
            _follow_scripts(run, path, where, root, seen, violations, step_dir, step_unresolved)
    data = step.get("with")
    if isinstance(data, dict):
        entry = data.get("entrypoint")
        if isinstance(entry, str):
            _follow_scripts(entry, path, f"{where}.with.entrypoint", root, seen, violations, "")
    if "uses" not in step:
        violations.extend(_with_problems(step, path, where))


def _check_steps(
    steps: object,
    path: str,
    prefix: str,
    root: Path | None,
    seen: set[Path],
    violations: list[str],
    sites: list[str] | None,
    depth: int,
    workdir: str,
    unresolved: bool,
) -> None:
    if not isinstance(steps, list):
        _note(violations, path, prefix, "steps value is not a list")
        return
    for index, step in enumerate(steps):
        _check_step(
            step,
            path,
            f"{prefix}.steps[{index}]",
            root,
            seen,
            violations,
            sites,
            depth,
            workdir,
            unresolved,
        )


def _walk(
    doc: object,
    path: str,
    root: Path | None,
    seen: set[Path],
    violations: list[str],
    sites: list[str] | None,
    depth: int,
) -> None:
    if isinstance(doc, list):
        for item in doc:
            _walk(item, path, root, seen, violations, sites, depth)
        return
    if not isinstance(doc, dict):
        violations.append(f"{path}: unparseable document")
        return
    doc_dir, doc_unresolved, doc_shell = _run_defaults(doc)
    _note_literal(doc_shell, path, "defaults.run.shell", violations)
    if isinstance(doc_shell, str):
        _follow_scripts(
            doc_shell,
            path,
            "defaults.run.shell",
            root,
            seen,
            violations,
            doc_dir,
            doc_unresolved,
        )
    _scan_dispatch_inputs(doc, path, violations, root, seen)
    _scan_action_inputs(doc, path, violations, root, seen)
    if "env" in doc:
        violations.extend(_env_problems(doc.get("env"), path, "env"))
    if "jobs" in doc:
        jobs = doc.get("jobs")
        if not isinstance(jobs, dict):
            _note(violations, path, "jobs", "jobs value is not a mapping")
        else:
            for job_id, job in jobs.items():
                job_where = f"jobs.{job_id}"
                if not isinstance(job, dict):
                    _note(violations, path, job_where, "job value is not a mapping")
                    continue
                job_dir, job_unresolved, job_shell = _run_defaults(job)
                if job_dir == "" and not job_unresolved:
                    job_dir = doc_dir
                    job_unresolved = doc_unresolved
                _note_literal(job_shell, path, f"{job_where}.defaults.run.shell", violations)
                if isinstance(job_shell, str):
                    _follow_scripts(
                        job_shell,
                        path,
                        f"{job_where}.defaults.run.shell",
                        root,
                        seen,
                        violations,
                        job_dir,
                        job_unresolved,
                    )
                if "env" in job:
                    violations.extend(_env_problems(job.get("env"), path, f"{job_where}.env"))
                if "container" in job:
                    _scan_container(
                        job.get("container"),
                        path,
                        f"{job_where}.container",
                        violations,
                        root,
                        seen,
                    )
                if "services" in job:
                    _scan_services(job, path, job_where, violations, root, seen)
                _scan_matrix(job, path, job_where, violations)
                if "uses" in job:
                    _check_uses(
                        job.get("uses"),
                        job,
                        path,
                        job_where,
                        root,
                        seen,
                        violations,
                        sites,
                        depth,
                    )
                if "steps" in job:
                    _check_steps(
                        job.get("steps"),
                        path,
                        job_where,
                        root,
                        seen,
                        violations,
                        sites,
                        depth,
                        job_dir,
                        job_unresolved,
                    )
    runs = doc.get("runs")
    if isinstance(runs, dict):
        using = runs.get("using")
        folded = ""
        if isinstance(using, str):
            try:
                folded = using.casefold()
            except AttributeError:
                folded = ""
        if folded == "composite":
            if "steps" in runs:
                _check_steps(
                    runs.get("steps"),
                    path,
                    "runs",
                    root,
                    seen,
                    violations,
                    sites,
                    depth,
                    doc_dir,
                    doc_unresolved,
                )
        _follow_node(runs, path, root, seen, violations)
        _follow_docker(runs, path, root, seen, violations)


def sccache_pin_violations(
    text: str,
    *,
    path: str,
    root: Path | None = None,
    seen: set[Path] | None = None,
    sites: list[str] | None = None,
    depth: int = 0,
) -> list[str]:
    """Lint literal sccache mentions in the fields the fixtures cover.

    The scanned fields are a workflow run script, a step, job, or workflow
    env value, a with input including version, a step shell, workflow and job
    defaults.run.shell, a script named by those shell strings, strategy.matrix
    values, workflow_dispatch and workflow_call input defaults, composite
    action input defaults, a job container (string, image, options, env, and
    a script named by options), a job services entry (name, image, options,
    env, and a script named by options), a with key entrypoint, and a script
    those workflows invoke. Invoked scripts are shell, PowerShell, and Python
    files written with a path or a dot prefix, .js arguments of a
    whole-word node or nodejs command matched case-insensitively, read until
    the first quote or $, including a later argument and the value of a long
    option written as --name=path before that stop,
    a bare script name under a step, workflow, or job working-directory, a
    bare script name at the repo root when that file exists, main, pre, and
    post of a local JavaScript action, a local Docker action's image file
    when the image value is a string that does not contain ://, and that
    action's entrypoint, pre-entrypoint, or post-entrypoint when the value
    is a string that does not contain :// and it has a slash, starts with a
    dot, or ends in .sh, .ps1, or .py. Script tokens in an opened action
    image, entrypoint, pre-entrypoint, post-entrypoint, or JavaScript main,
    pre, or post file are followed from that file's directory. A Dockerfile
    WORKDIR is not applied to later RUN tokens. A
    workflow_dispatch, workflow_call, or composite action input default that
    names a script is followed. A bare script name is matched
    case-insensitively when the directory it is loaded from has exactly one
    file whose name casefolds to the token and the exact name is absent. An
    expression working-directory is not a directory prefix, and a script
    token on that step is reported as a script that was not loaded. A cd,
    pushd, Set-Location, or Push-Location command word in a run script or a
    followed script reports every script token in that text as a script that
    was not loaded. A cd, pushd, Set-Location, or Push-Location command word
    in a followed script reports every later script token in the caller as a
    script that was not loaded. The directory named by the command is not
    read. A missing invoked file is reported for a path, a dot prefix, or a
    bare name under a working-directory. A bare name with no working-directory
    and no file is left unread. A bare directory entry that resolves outside
    the root is reported as a script that was not loaded. The pinned
    mozilla-actions/sccache-action sites and the reviewed benign env names are
    the allowlist. One exact version key must be the pin. Untested classes:
    computed strings, downloaded scripts, base64, ANSI-C quotes,
    percent-encoded text, quote-split names, variable-built command words,
    eval command words, shell quoting or escaping that splits a literal,
    glob-shaped package names, module invocations, extensionless scripts,
    make, just, and cargo xtask recipes, shell startup files named by an env
    value, a node path after the first quote or $, a Dockerfile WORKDIR, a
    caller with value that names a script, a directory change by a command
    other than cd, pushd, Set-Location, or Push-Location, including the
    PowerShell alias sl and a Python os.chdir call, and a directory change
    that appears only in a script reached through another followed script.
    """
    result: list[str] = []
    try:
        result = _sccache_pin_violations(
            text,
            path=path,
            root=root,
            seen=seen,
            sites=sites,
            depth=depth,
        )
    except Exception as exc:
        result = [f"{path}: checker error: {exc.__class__.__name__}"]
    return result


def _sccache_pin_violations(
    text: str,
    *,
    path: str,
    root: Path | None = None,
    seen: set[Path] | None = None,
    sites: list[str] | None = None,
    depth: int = 0,
) -> list[str]:
    if depth > _FOLLOW_MAX:
        return [f"{path}: script follow stopped before every script was read"]
    violations: list[str] = []
    if seen is None:
        seen = _Seen()
    if root is not None:
        marker = (root / path).resolve()
        if marker in seen:
            return []
        seen.add(marker)
    doc = _load_doc(text, path, violations)
    if violations:
        return violations
    if doc is None:
        return [f"{path}: empty document"]
    _walk(doc, path, root, seen, violations, sites, depth)
    return violations


def github_policy_yaml_paths(root: Path = ROOT) -> list[Path]:
    paths: set[Path] = set()
    workflows = root / ".github" / "workflows"
    if workflows.is_dir():
        paths.update(workflows.glob("*.yml"))
        paths.update(workflows.glob("*.yaml"))
    for name in ("action.yml", "action.yaml"):
        paths.update(root.glob(f"**/{name}"))
    return sorted(paths)


def _policy_documents(root: Path) -> list[tuple[str, str]]:
    documents: list[tuple[str, str]] = []
    for yaml_path in github_policy_yaml_paths(root):
        if isinstance(yaml_path, Path):
            documents.append(
                (
                    str(yaml_path.relative_to(root)).replace("\\", "/"),
                    yaml_path.read_text(encoding="utf-8"),
                )
            )
    return documents


def _scan_policy(root: Path, sites: list[str] | None) -> list[str]:
    violations: list[str] = []
    seen: set[Path] = _Seen()
    documents = _policy_documents(root)
    if isinstance(documents, list):
        for item in documents:
            rel = None
            body = None
            if isinstance(item, tuple):
                try:
                    if len(item) == 2:
                        if isinstance(item[0], str):
                            rel = item[0]
                        if isinstance(item[1], str):
                            body = item[1]
                except TypeError:
                    rel = None
            if isinstance(rel, str):
                if isinstance(body, str):
                    violations.extend(
                        sccache_pin_violations(
                            body, path=rel, root=root, seen=seen, sites=sites
                        )
                    )
    return violations


def repo_sccache_pin_violations(root: Path = ROOT) -> list[str]:
    return _scan_policy(root, None)


def repo_sccache_action_sites(root: Path = ROOT) -> list[str]:
    sites: list[str] = []
    _scan_policy(root, sites)
    return sites


def sccache_mutation_checks() -> None:
    """Root-backed allowlist cases. Workflow fixtures do not carry a checkout."""
    with tempfile.TemporaryDirectory(prefix="sccache-mutation-") as raw:
        root = Path(raw)
        tools = root / "tools"
        tools.mkdir()
        (tools / "ok.sh").write_text("echo ok\n", encoding="utf-8")
        (tools / "bad.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (tools / "other.sh").write_text("gem install sccache\n", encoding="utf-8")
        repeated = (
            "name: repeated\n"
            "on: workflow_dispatch\n"
            "jobs:\n"
            "  check:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: bash tools/ok.sh && bash tools/ok.sh && bash tools/bad.sh\n"
        )
        repeated_hits = sccache_pin_violations(repeated, path="repeated.yml", root=root)
        literal_hits = [item for item in repeated_hits if item.endswith("literal sccache")]
        if literal_hits != ["tools/bad.sh: script: literal sccache"]:
            raise AssertionError(repeated_hits)
        escaped = sccache_pin_violations(
            "name: escape\n"
            "on: workflow_dispatch\n"
            "jobs:\n"
            "  check:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: bash ../outside.sh\n",
            path="escape.yml",
            root=root,
        )
        if escaped != ["escape.yml: jobs.check.steps[0]: script was not loaded: ../outside.sh"]:
            raise AssertionError(escaped)
        if _sccache_inside(root, "../outside.sh") is not None:
            raise AssertionError(escaped)
        link = tools / "bad-link.sh"
        link.symlink_to(tools / "bad.sh")
        linked = sccache_pin_violations(
            "name: link\n"
            "on: workflow_dispatch\n"
            "jobs:\n"
            "  check:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: bash tools/bad-link.sh && bash tools/bad.sh && bash tools/other.sh\n",
            path="link.yml",
            root=root,
        )
        if linked != [
            "tools/bad.sh: script: literal sccache",
            "tools/other.sh: script: literal sccache",
        ]:
            raise AssertionError(linked)
        if _sccache_inside(root, "tools/bad-link.sh") != (tools / "bad.sh").resolve():
            raise AssertionError("symlink resolve")
        real = root / "real-root"
        real.mkdir()
        (real / "file.sh").write_text("echo ok\n", encoding="utf-8")
        alias = root / "alias-root"
        alias.symlink_to(real, target_is_directory=True)
        if _sccache_inside(alias, "file.sh") is None:
            raise AssertionError("root resolve")
        action = root / "custom" / "tool"
        action.mkdir(parents=True)
        (action / "action.yml").write_text(
            "name: ok\nruns:\n  using: composite\n  steps:\n    - run: echo ok\n",
            encoding="utf-8",
        )
        (action / "action.yaml").write_text(
            "name: bad\nruns:\n  using: composite\n  steps:\n"
            "    - uses: mozilla-actions/sccache-action@v0.0.11\n",
            encoding="utf-8",
        )
        both = sccache_pin_violations(
            "name: caller\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./custom/tool\n",
            path="caller.yml",
            root=root,
        )
        if both != []:
            raise AssertionError(both)
        yaml_only = root / "yaml-only"
        yaml_only.mkdir()
        (yaml_only / "action.yaml").write_text(
            "name: yaml-only\nruns:\n  using: composite\n  steps:\n    - run: echo ok\n",
            encoding="utf-8",
        )
        yaml_hits = sccache_pin_violations(
            "name: yaml-caller\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./yaml-only\n",
            path="yaml.yml",
            root=root,
        )
        if yaml_hits != []:
            raise AssertionError(yaml_hits)
        orphan = root / "orphan"
        orphan.mkdir()
        (orphan / "action.yml").write_text(
            "name: orphan\nruns:\n  using: composite\n  steps:\n"
            "    - uses: mozilla-actions/sccache-action@v0.0.11\n",
            encoding="utf-8",
        )
        orphan_hits = repo_sccache_pin_violations(root)
        if not any(item.endswith("unpinned sccache action") and "orphan/action.yml" in item for item in orphan_hits):
            raise AssertionError(orphan_hits)
        linked_action = root / "linked-action"
        linked_action.mkdir()
        (linked_action / "action.yml").symlink_to(orphan / "action.yml")
        linked_hits = [
            item
            for item in repo_sccache_pin_violations(root)
            if item.endswith("unpinned sccache action")
            and ("orphan/action.yml" in item or "linked-action/action.yml" in item)
        ]
        if len(linked_hits) != 1:
            raise AssertionError(linked_hits)
        (tools / "also.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (tools / "bad.sh").write_text("bash tools/also.sh\n", encoding="utf-8")
        nested = sccache_pin_violations(
            "name: nest\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash tools/bad.sh\n",
            path="nest.yml",
            root=root,
        )
        if nested != ["tools/also.sh: script: literal sccache"]:
            raise AssertionError(nested)
        empty_dir = root / "empty-action"
        empty_dir.mkdir()
        empty_hits = sccache_pin_violations(
            "name: empty\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./empty-action\n",
            path="empty.yml",
            root=root,
        )
        if empty_hits != ["empty.yml: jobs.check.steps[0]: local action file is missing"]:
            raise AssertionError(empty_hits)
        gone_hits = sccache_pin_violations(
            "name: gone\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./custom/missing-action\n",
            path="gone.yml",
            root=root,
        )
        if gone_hits != ["gone.yml: jobs.check.steps[0]: local action file is missing"]:
            raise AssertionError(gone_hits)
        local_escape = sccache_pin_violations(
            "name: out\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./../../outside\n",
            path="out.yml",
            root=root,
        )
        if local_escape != ["out.yml: jobs.check.steps[0]: local action path escapes the repo"]:
            raise AssertionError(local_escape)
        parent = sccache_pin_violations(
            "name: parent\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ../outside\n",
            path="parent.yml",
            root=root,
        )
        if parent != ["parent.yml: jobs.check.steps[0]: local action path escapes the repo"]:
            raise AssertionError(parent)
        names = " && ".join(f"bash tools/m{index}.sh" for index in range(_SCRIPT_STEPS + 1))
        bounded = sccache_pin_violations(
            "name: bound\non: workflow_dispatch\njobs:\n  check:\n"
            f"    runs-on: ubuntu-latest\n    steps:\n      - run: {names}\n",
            path="bound.yml",
            root=root,
        )
        loaded = [item for item in bounded if "script was not loaded:" in item]
        stopped = [item for item in bounded if item.endswith("script follow stopped before every script was read")]
        if len(loaded) != _SCRIPT_STEPS or len(stopped) != 1:
            raise AssertionError(bounded)
        chain = root / "chain"
        chain.mkdir()
        (chain / "a.yml").write_text(
            "name: a\non: workflow_dispatch\njobs:\n  call:\n    uses: ./chain/c.yml\n",
            encoding="utf-8",
        )
        (chain / "c.yml").write_text(
            "name: c\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: cargo install sccache\n",
            encoding="utf-8",
        )
        deep = sccache_pin_violations(
            "name: top\non: workflow_dispatch\njobs:\n  call:\n    uses: ./chain/a.yml\n",
            path="top.yml",
            root=root,
        )
        if deep != ["chain/c.yml: jobs.check.steps[0]: literal sccache"]:
            raise AssertionError(deep)
        (chain / "b.yml").write_text(
            "name: b\non: workflow_dispatch\njobs:\n  call:\n    uses: ./chain/stop.yml\n",
            encoding="utf-8",
        )
        (chain / "d.yml").write_text(
            "name: d\non: workflow_dispatch\njobs:\n  call:\n    uses: ./chain/b.yml\n",
            encoding="utf-8",
        )
        (chain / "stop.yml").write_text(
            "name: stop\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: cargo install sccache\n",
            encoding="utf-8",
        )
        stopped_deep = sccache_pin_violations(
            "name: deeper\non: workflow_dispatch\njobs:\n  call:\n    uses: ./chain/d.yml\n",
            path="deeper.yml",
            root=root,
        )
        if stopped_deep != ["chain/stop.yml: script follow stopped before every script was read"]:
            raise AssertionError(stopped_deep)
        (tools / "win.sh").write_text("cargo install sccache\n", encoding="utf-8")
        backslash = sccache_pin_violations(
            "name: slash\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash tools\\\\win.sh\n",
            path="slash.yml",
            root=root,
        )
        if not any("win.sh" in item and "literal sccache" in item for item in backslash):
            raise AssertionError(backslash)
        leading = sccache_pin_violations(
            "name: lead\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: ' && bash tools/win.sh'\n",
            path="lead.yml",
            root=root,
        )
        if leading != ["tools/win.sh: script: literal sccache"]:
            raise AssertionError(leading)
        (real / "file.sh").write_text("cargo install sccache\n", encoding="utf-8")
        alias_script = sccache_pin_violations(
            "name: alias\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash ./file.sh\n",
            path="alias.yml",
            root=alias,
        )
        if alias_script != ["file.sh: script: literal sccache"]:
            raise AssertionError(alias_script)
        alias_action = real / "act"
        alias_action.mkdir()
        (alias_action / "action.yml").write_text(
            "name: act\nruns:\n  using: composite\n  steps:\n"
            "    - run: cargo install sccache\n",
            encoding="utf-8",
        )
        alias_local = sccache_pin_violations(
            "name: alias-local\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./act\n",
            path="alias-local.yml",
            root=alias,
        )
        if alias_local != ["act/action.yml: runs.steps[0]: literal sccache"]:
            raise AssertionError(alias_local)
        (tools / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (tools / "install.py").write_text("cargo install sccache\n", encoding="utf-8")
        wd = sccache_pin_violations(
            "name: wd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: tools\n        run: bash install.sh\n",
            path="wd.yml",
            root=root,
        )
        if wd != ["tools/install.sh: script: literal sccache"]:
            raise AssertionError(wd)
        dot_wd = sccache_pin_violations(
            "name: dotwd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: tools\n        run: bash ./install.sh\n",
            path="dotwd.yml",
            root=root,
        )
        if dot_wd != ["tools/install.sh: script: literal sccache"]:
            raise AssertionError(dot_wd)
        defaults_wd = sccache_pin_violations(
            "name: dwd\non: workflow_dispatch\ndefaults:\n  run:\n"
            "    working-directory: tools\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash install.sh\n",
            path="dwd.yml",
            root=root,
        )
        if defaults_wd != ["tools/install.sh: script: literal sccache"]:
            raise AssertionError(defaults_wd)
        job_wd = sccache_pin_violations(
            "name: jwd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    defaults:\n      run:\n"
            "        working-directory: tools\n    steps:\n      - run: bash install.sh\n",
            path="jwd.yml",
            root=root,
        )
        if job_wd != ["tools/install.sh: script: literal sccache"]:
            raise AssertionError(job_wd)
        py = sccache_pin_violations(
            "name: py\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: python3 tools/install.py\n",
            path="py.yml",
            root=root,
        )
        if py != ["tools/install.py: script: literal sccache"]:
            raise AssertionError(py)
        (root / "expr-tools").mkdir()
        (root / "expr-tools" / "bad.sh").write_text("cargo install sccache\n", encoding="utf-8")
        expr = sccache_pin_violations(
            "name: expr\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    defaults:\n      run:\n"
            "        working-directory: ${{ matrix.dir }}\n"
            "    steps:\n      - run: bash expr-tools/bad.sh\n",
            path="expr.yml",
            root=root,
        )
        if expr != ["expr.yml: jobs.check.steps[0]: script was not loaded: expr-tools/bad.sh"]:
            raise AssertionError(expr)
        node_dir = root / "jsact"
        node_dir.mkdir()
        (node_dir / "index.js").write_text("cargo install sccache\n", encoding="utf-8")
        (node_dir / "pre.js").write_text("echo ok\n", encoding="utf-8")
        (node_dir / "post.js").write_text("echo ok\n", encoding="utf-8")
        (node_dir / "action.yml").write_text(
            "name: js\nruns:\n  using: node20\n  main: index.js\n",
            encoding="utf-8",
        )
        node_hits = sccache_pin_violations(
            "name: call\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./jsact\n",
            path="call-js.yml",
            root=root,
        )
        if node_hits != ["jsact/index.js: script: literal sccache"]:
            raise AssertionError(node_hits)
        yaml_node = root / "jsyaml"
        yaml_node.mkdir()
        (yaml_node / "index.js").write_text("cargo install sccache\n", encoding="utf-8")
        (yaml_node / "action.yaml").write_text(
            "name: js\nruns:\n  using: node20\n  main: index.js\n",
            encoding="utf-8",
        )
        yaml_hits = sccache_pin_violations(
            "name: cally\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./jsyaml\n",
            path="call-yaml.yml",
            root=root,
        )
        if yaml_hits != ["jsyaml/index.js: script: literal sccache"]:
            raise AssertionError(yaml_hits)
        pre_dir = root / "jspre"
        pre_dir.mkdir()
        (pre_dir / "pre.js").write_text("cargo install sccache\n", encoding="utf-8")
        (pre_dir / "action.yml").write_text(
            "name: pre\nruns:\n  using: node20\n  pre: pre.js\n",
            encoding="utf-8",
        )
        pre_hits = sccache_pin_violations(
            "name: pre\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./jspre\n",
            path="call-pre.yml",
            root=root,
        )
        if pre_hits != ["jspre/pre.js: script: literal sccache"]:
            raise AssertionError(pre_hits)
        post_dir = root / "jspost"
        post_dir.mkdir()
        (post_dir / "post.js").write_text("cargo install sccache\n", encoding="utf-8")
        (post_dir / "action.yml").write_text(
            "name: post\nruns:\n  using: node20\n  post: post.js\n",
            encoding="utf-8",
        )
        post_hits = sccache_pin_violations(
            "name: post\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./jspost\n",
            path="call-post.yml",
            root=root,
        )
        if post_hits != ["jspost/post.js: script: literal sccache"]:
            raise AssertionError(post_hits)
        both_dir = root / "jsboth"
        both_dir.mkdir()
        (both_dir / "index.js").write_text("cargo install sccache\n", encoding="utf-8")
        (both_dir / "action.yml").write_text(
            "name: both\nruns:\n  using: node20\n  main: index.js\n  pre: index.js\n",
            encoding="utf-8",
        )
        both_hits = sccache_pin_violations(
            "name: both\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./jsboth\n",
            path="call-both.yml",
            root=root,
        )
        if both_hits != ["jsboth/index.js: script: literal sccache"]:
            raise AssertionError(both_hits)
        alias_js = real / "jsalias"
        alias_js.mkdir()
        (alias_js / "index.js").write_text("cargo install sccache\n", encoding="utf-8")
        (alias_js / "action.yml").write_text(
            "name: js\nruns:\n  using: node20\n  main: index.js\n",
            encoding="utf-8",
        )
        alias_js_hits = sccache_pin_violations(
            "name: alias-js\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./jsalias\n",
            path="alias-js.yml",
            root=alias,
        )
        if alias_js_hits != ["jsalias/index.js: script: literal sccache"]:
            raise AssertionError(alias_js_hits)
        miss_dir = root / "jsmiss"
        miss_dir.mkdir()
        (miss_dir / "action.yml").write_text(
            "name: miss\nruns:\n  using: node20\n  main: gone.js\n",
            encoding="utf-8",
        )
        miss_hits = sccache_pin_violations(
            "name: miss\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./jsmiss\n",
            path="call-miss.yml",
            root=root,
        )
        if miss_hits != [
            "jsmiss/action.yml: runs.main: script was not loaded: jsmiss/gone.js"
        ]:
            raise AssertionError(miss_hits)
        comp = root / "compjs"
        comp.mkdir()
        (comp / "main.js").write_text("cargo install sccache\n", encoding="utf-8")
        (comp / "action.yml").write_text(
            "name: c\nruns:\n  using: composite\n  main: main.js\n  steps:\n    - run: echo ok\n",
            encoding="utf-8",
        )
        comp_hits = sccache_pin_violations(
            "name: comp\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./compjs\n",
            path="call-comp.yml",
            root=root,
        )
        if comp_hits != []:
            raise AssertionError(comp_hits)
        (root / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        bare_root = sccache_pin_violations(
            "name: bare\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash install.sh\n",
            path="bare.yml",
            root=root,
        )
        if bare_root != ["install.sh: script: literal sccache"]:
            raise AssertionError(bare_root)
        bare_missing = sccache_pin_violations(
            "name: missing-bare\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: echo notes.sh\n",
            path="missing-bare.yml",
            root=root,
        )
        if bare_missing != []:
            raise AssertionError(bare_missing)
        (root / "a.sh").write_text("bash b.sh\n", encoding="utf-8")
        (root / "b.sh").write_text("cargo install sccache\n", encoding="utf-8")
        sibling = sccache_pin_violations(
            "name: sibling\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash a.sh\n",
            path="sibling.yml",
            root=root,
        )
        if sibling != ["b.sh: script: literal sccache"]:
            raise AssertionError(sibling)
        clean = root / "clean"
        clean.mkdir()
        (clean / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        expr_step = sccache_pin_violations(
            "name: exprstep\non: workflow_dispatch\n"
            "defaults:\n  run:\n    working-directory: clean\n"
            "jobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: ${{ github.workspace }}/tools\n"
            "        run: bash install.sh\n",
            path="exprstep.yml",
            root=root,
        )
        if expr_step != ["exprstep.yml: jobs.check.steps[0]: script was not loaded: install.sh"]:
            raise AssertionError(expr_step)
        expr_only = sccache_pin_violations(
            "name: expronly\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: ${{ github.workspace }}/tools\n"
            "        run: bash install.sh\n",
            path="expronly.yml",
            root=root,
        )
        if expr_only != ["expronly.yml: jobs.check.steps[0]: script was not loaded: install.sh"]:
            raise AssertionError(expr_only)
        (root / ".bad.sh").write_text("cargo install sccache\n", encoding="utf-8")
        dot_expr = sccache_pin_violations(
            "name: dotexpr\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: ${{ github.workspace }}/tools\n"
            "        run: bash .bad.sh\n",
            path="dotexpr.yml",
            root=root,
        )
        if dot_expr != ["dotexpr.yml: jobs.check.steps[0]: script was not loaded: .bad.sh"]:
            raise AssertionError(dot_expr)
        (root / "tools" / "bad.sh").write_text("cargo install sccache\n", encoding="utf-8")
        two_tokens = sccache_pin_violations(
            "name: twotokens\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: ${{ github.workspace }}/tools\n"
            "        run: bash install.sh tools/bad.sh\n",
            path="twotokens.yml",
            root=root,
        )
        if two_tokens != [
            "twotokens.yml: jobs.check.steps[0]: script was not loaded: install.sh",
            "twotokens.yml: jobs.check.steps[0]: script was not loaded: tools/bad.sh",
        ]:
            raise AssertionError(two_tokens)
        job_expr = sccache_pin_violations(
            "name: jobexpr\non: workflow_dispatch\n"
            "defaults:\n  run:\n    working-directory: clean\n"
            "jobs:\n  check:\n    runs-on: ubuntu-latest\n"
            "    defaults:\n      run:\n        working-directory: ${{ github.workspace }}\n"
            "    steps:\n      - run: bash install.sh\n",
            path="jobexpr.yml",
            root=root,
        )
        if job_expr != ["jobexpr.yml: jobs.check.steps[0]: script was not loaded: install.sh"]:
            raise AssertionError(job_expr)
        (root / "tools" / "hook.sh").write_text("cargo install sccache\n", encoding="utf-8")
        shell_hit = sccache_pin_violations(
            "name: shell\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - shell: bash tools/hook.sh {0}\n        run: echo ok\n",
            path="shell.yml",
            root=root,
        )
        if shell_hit != ["tools/hook.sh: script: literal sccache"]:
            raise AssertionError(shell_hit)
        shell_wd = sccache_pin_violations(
            "name: shellwd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: tools\n        shell: bash hook.sh {0}\n"
            "        run: echo ok\n",
            path="shellwd.yml",
            root=root,
        )
        if shell_wd != ["tools/hook.sh: script: literal sccache"]:
            raise AssertionError(shell_wd)
        (root / "tools" / "install.js").write_text("cargo install sccache\n", encoding="utf-8")
        node_run = sccache_pin_violations(
            "name: noderun\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: node tools/install.js\n",
            path="noderun.yml",
            root=root,
        )
        if node_run != ["tools/install.js: script: literal sccache"]:
            raise AssertionError(node_run)
        node_wd = sccache_pin_violations(
            "name: nodewd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: tools\n        run: node install.js\n",
            path="nodewd.yml",
            root=root,
        )
        if node_wd != ["tools/install.js: script: literal sccache"]:
            raise AssertionError(node_wd)
        (root / "install.js").write_text("cargo install sccache\n", encoding="utf-8")
        node_bare = sccache_pin_violations(
            "name: nodebare\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: node install.js\n",
            path="nodebare.yml",
            root=root,
        )
        if node_bare != ["install.js: script: literal sccache"]:
            raise AssertionError(node_bare)
        veract = root / "veract"
        veract.mkdir()
        (veract / "action.yml").write_text(
            "name: act\nruns:\n  using: composite\n  steps:\n    - run: echo ok\n",
            encoding="utf-8",
        )
        local_version = sccache_pin_violations(
            "name: ver\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - uses: ./veract\n        with:\n"
            "          version: cargo install sccache --locked\n",
            path="ver.yml",
            root=root,
        )
        if local_version != ["ver.yml: jobs.check.steps[0]: literal sccache"]:
            raise AssertionError(local_version)
        called = root / "called"
        called.mkdir()
        (called / "called.yml").write_text(
            "name: called\non:\n  workflow_call:\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: echo ok\n",
            encoding="utf-8",
        )
        reused = sccache_pin_violations(
            "name: reuse\non: workflow_dispatch\njobs:\n  call:\n"
            "    uses: ./called/called.yml\n    with:\n"
            "      version: cargo install sccache --locked\n",
            path="reuse.yml",
            root=root,
        )
        if reused != ["reuse.yml: jobs.call: literal sccache"]:
            raise AssertionError(reused)
        dock = root / "dock"
        dock.mkdir()
        (dock / "Dockerfile").write_text("RUN cargo install sccache --locked\n", encoding="utf-8")
        (dock / "action.yml").write_text(
            "name: d\nruns:\n  using: docker\n  image: Dockerfile\n",
            encoding="utf-8",
        )
        dock_hits = sccache_pin_violations(
            "name: dock\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./dock\n",
            path="call-dock.yml",
            root=root,
        )
        if dock_hits != ["dock/Dockerfile: script: literal sccache"]:
            raise AssertionError(dock_hits)
        dock_entry = root / "dockentry"
        dock_entry.mkdir()
        (dock_entry / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (dock_entry / "action.yml").write_text(
            "name: d\nruns:\n  using: docker\n  image: docker://ubuntu:24.04\n"
            "  entrypoint: install.sh\n",
            encoding="utf-8",
        )
        entry_hits = sccache_pin_violations(
            "name: entry\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./dockentry\n",
            path="call-entry.yml",
            root=root,
        )
        if entry_hits != ["dockentry/install.sh: script: literal sccache"]:
            raise AssertionError(entry_hits)
        (root / "install.sh").write_text("echo clean\n", encoding="utf-8")
        (tools / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        expr_dot = sccache_pin_violations(
            "name: exprdot\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: ${{ github.workspace }}/tools\n"
            "        run: bash ./install.sh\n",
            path="exprdot.yml",
            root=root,
        )
        if expr_dot != ["exprdot.yml: jobs.check.steps[0]: script was not loaded: ./install.sh"]:
            raise AssertionError(expr_dot)
        sub = root / "subdir" / "tools"
        sub.mkdir(parents=True)
        (sub / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (tools / "install.sh").write_text("echo clean\n", encoding="utf-8")
        expr_path = sccache_pin_violations(
            "name: exprpath\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: ${{ github.workspace }}/subdir\n"
            "        run: bash tools/install.sh\n",
            path="exprpath.yml",
            root=root,
        )
        if expr_path != ["exprpath.yml: jobs.check.steps[0]: script was not loaded: tools/install.sh"]:
            raise AssertionError(expr_path)
        expr_job_dot = sccache_pin_violations(
            "name: exprjobdot\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    defaults:\n      run:\n"
            "        working-directory: ${{ github.workspace }}/tools\n"
            "    steps:\n      - run: bash ./install.sh\n",
            path="exprjobdot.yml",
            root=root,
        )
        if expr_job_dot != [
            "exprjobdot.yml: jobs.check.steps[0]: script was not loaded: ./install.sh"
        ]:
            raise AssertionError(expr_job_dot)
        (tools / "clean.js").write_text("echo clean\n", encoding="utf-8")
        (tools / "app.js").write_text("echo clean\n", encoding="utf-8")
        (tools / "install.js").write_text("execSync('cargo install sccache --locked')\n", encoding="utf-8")
        node_later = sccache_pin_violations(
            "name: nodelater\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: node tools/clean.js tools/install.js\n",
            path="nodelater.yml",
            root=root,
        )
        if node_later != ["tools/install.js: script: literal sccache"]:
            raise AssertionError(node_later)
        node_require = sccache_pin_violations(
            "name: noderequire\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: node --require=tools/install.js tools/app.js\n",
            path="noderequire.yml",
            root=root,
        )
        if node_require != ["tools/install.js: script: literal sccache"]:
            raise AssertionError(node_require)
        (tools / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        cd_and = sccache_pin_violations(
            "name: cdand\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: cd tools && bash install.sh\n",
            path="cdand.yml",
            root=root,
        )
        if cd_and != ["cdand.yml: jobs.check.steps[0]: script was not loaded: install.sh"]:
            raise AssertionError(cd_and)
        cd_lines = sccache_pin_violations(
            "name: cdlines\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: |\n          cd tools\n          bash install.sh\n",
            path="cdlines.yml",
            root=root,
        )
        if cd_lines != ["cdlines.yml: jobs.check.steps[0]: script was not loaded: install.sh"]:
            raise AssertionError(cd_lines)
        pushd_run = sccache_pin_violations(
            "name: pushd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: pushd tools; sh install.sh\n",
            path="pushd.yml",
            root=root,
        )
        if pushd_run != ["pushd.yml: jobs.check.steps[0]: script was not loaded: install.sh"]:
            raise AssertionError(pushd_run)
        (tools / "a.sh").write_text("cd tools\nbash install.sh\n", encoding="utf-8")
        cd_followed = sccache_pin_violations(
            "name: cdfollow\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash tools/a.sh\n",
            path="cdfollow.yml",
            root=root,
        )
        if cd_followed != ["tools/a.sh: script: script was not loaded: install.sh"]:
            raise AssertionError(cd_followed)
        (root / "install.sh").write_text("echo clean\n", encoding="utf-8")
        (tools / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        dot_cd = sccache_pin_violations(
            "name: dotcd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: cd tools && bash ./install.sh\n"
            "      - run: pushd tools && bash ./install.sh\n"
            "      - run: (cd tools && bash ./install.sh)\n"
            '      - run: cd "$DIR" && bash ./install.sh\n',
            path="dotcd.yml",
            root=root,
        )
        if dot_cd != [
            "dotcd.yml: jobs.check.steps[0]: script was not loaded: ./install.sh",
            "dotcd.yml: jobs.check.steps[1]: script was not loaded: ./install.sh",
            "dotcd.yml: jobs.check.steps[2]: script was not loaded: ./install.sh",
            "dotcd.yml: jobs.check.steps[3]: script was not loaded: ./install.sh",
        ]:
            raise AssertionError(dot_cd)
        (tools / "install.sh").write_text("echo clean\n", encoding="utf-8")
        other = root / "other" / "tools"
        other.mkdir(parents=True)
        (other / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        other_cd = sccache_pin_violations(
            "name: othercd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: cd other && bash tools/install.sh\n",
            path="othercd.yml",
            root=root,
        )
        if other_cd != ["othercd.yml: jobs.check.steps[0]: script was not loaded: tools/install.sh"]:
            raise AssertionError(other_cd)
        (root / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        wd_cd = sccache_pin_violations(
            "name: wdcd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: tools\n        run: cd .. && bash ./install.sh\n",
            path="wdcd.yml",
            root=root,
        )
        if wd_cd != ["wdcd.yml: jobs.check.steps[0]: script was not loaded: ./install.sh"]:
            raise AssertionError(wd_cd)
        (root / "install.sh").write_text("echo clean\n", encoding="utf-8")
        (tools / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (tools / "outer.sh").write_text("cd tools && bash ./install.sh\n", encoding="utf-8")
        outer_cd = sccache_pin_violations(
            "name: outercd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash tools/outer.sh\n",
            path="outercd.yml",
            root=root,
        )
        if outer_cd != ["tools/outer.sh: script: script was not loaded: ./install.sh"]:
            raise AssertionError(outer_cd)
        (tools / "setup.sh").write_text("cd tools\n", encoding="utf-8")
        source_cd = sccache_pin_violations(
            "name: sourcecd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: source tools/setup.sh && bash ./install.sh\n",
            path="sourcecd.yml",
            root=root,
        )
        if source_cd != ["sourcecd.yml: jobs.check.steps[0]: script was not loaded: ./install.sh"]:
            raise AssertionError(source_cd)

        def _call_is(label: str, fn: object, expected: object) -> None:
            try:
                got = fn()  # type: ignore[operator]
            except Exception as exc:
                raise AssertionError((label, exc.__class__.__name__))
            if got is not expected:
                raise AssertionError((label, got))

        note_seen = _Seen()
        note_path = (tools / "setup.sh").resolve()
        _call_is(
            "dir-change not at start",
            lambda: _note_dir_change(note_seen, note_path, "echo ok\ncd tools\n"),
            True,
        )
        _call_is(
            "no dir-change",
            lambda: _note_dir_change(note_seen, note_path, "echo ok\n"),
            False,
        )
        _call_is(
            "set-location not at start",
            lambda: _note_dir_change(note_seen, note_path, "echo ok\nSet-Location tools\n"),
            True,
        )
        _call_is(
            "push-location not at start",
            lambda: _note_dir_change(note_seen, note_path, "echo ok\nPush-Location tools\n"),
            True,
        )
        _call_is(
            "set-location glued",
            lambda: _note_dir_change(note_seen, note_path, "Set-LocationX\n"),
            False,
        )
        _call_is(
            "set-location prefixed",
            lambda: _note_dir_change(note_seen, note_path, "myset-location\n"),
            False,
        )
        (tools / "late.sh").write_text("echo ok\ncd tools\n", encoding="utf-8")
        late_cd = sccache_pin_violations(
            "name: late\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: bash tools/late.sh && bash ./install.sh\n",
            path="late.yml",
            root=root,
        )
        if late_cd != ["late.yml: jobs.check.steps[0]: script was not loaded: ./install.sh"]:
            raise AssertionError(late_cd)
        payload = root / "payload.sh"
        if payload.exists():
            payload.unlink()
        (tools / "payload.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (tools / "outer.sh").write_text("cd tools\n", encoding="utf-8")
        bare_after = sccache_pin_violations(
            "name: bareafter\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: bash tools/outer.sh && bash payload.sh\n",
            path="bareafter.yml",
            root=root,
        )
        if bare_after != ["bareafter.yml: jobs.check.steps[0]: script was not loaded: payload.sh"]:
            raise AssertionError(bare_after)
        (tools / "late.sh").write_text("echo ok\ncd tools\n", encoding="utf-8")
        bare_late = sccache_pin_violations(
            "name: barelate\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: bash tools/late.sh && bash payload.sh\n",
            path="barelate.yml",
            root=root,
        )
        if bare_late != ["barelate.yml: jobs.check.steps[0]: script was not loaded: payload.sh"]:
            raise AssertionError(bare_late)
        (tools / "setup.sh").write_text("cd tools\n", encoding="utf-8")
        seen_again = sccache_pin_violations(
            "name: again\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: bash tools/setup.sh\n"
            "      - run: source tools/setup.sh && bash ./install.sh\n",
            path="again.yml",
            root=root,
        )
        if seen_again != ["again.yml: jobs.check.steps[1]: script was not loaded: ./install.sh"]:
            raise AssertionError(seen_again)
        shared = _Seen()
        opened = sccache_pin_violations(
            "name: opened\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: bash tools/setup.sh\n",
            path="opened.yml",
            root=root,
            seen=shared,
        )
        if opened != []:
            raise AssertionError(opened)
        reopened = sccache_pin_violations(
            "name: reopened\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: source tools/setup.sh && bash ./install.sh\n",
            path="reopened.yml",
            root=root,
            seen=shared,
        )
        if reopened != ["reopened.yml: jobs.check.steps[0]: script was not loaded: ./install.sh"]:
            raise AssertionError(reopened)
        (tools / "ok.sh").write_text("echo ok\n", encoding="utf-8")
        seen_clean = sccache_pin_violations(
            "name: cleantwice\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: bash tools/ok.sh\n"
            "      - run: source tools/ok.sh && bash ./install.sh\n",
            path="cleantwice.yml",
            root=root,
        )
        if seen_clean != []:
            raise AssertionError(seen_clean)
        (tools / "loop.sh").write_text("bash tools/loop.sh\n", encoding="utf-8")
        loop_hits = sccache_pin_violations(
            "name: loop\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash tools/loop.sh\n",
            path="loop.yml",
            root=root,
        )
        if loop_hits != []:
            raise AssertionError(loop_hits)
        (root / "install.ps1").write_text("echo clean\n", encoding="utf-8")
        (tools / "install.ps1").write_text("cargo install sccache\n", encoding="utf-8")
        (tools / "move.ps1").write_text("echo ok\nSet-Location tools\n", encoding="utf-8")
        set_loc = sccache_pin_violations(
            "name: setloc\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: pwsh tools/move.ps1; ./install.ps1\n",
            path="setloc.yml",
            root=root,
        )
        if set_loc != ["setloc.yml: jobs.check.steps[0]: script was not loaded: ./install.ps1"]:
            raise AssertionError(set_loc)
        (tools / "push.ps1").write_text("echo ok\nPush-Location tools\n", encoding="utf-8")
        push_loc = sccache_pin_violations(
            "name: pushloc\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: pwsh tools/push.ps1; ./install.ps1\n",
            path="pushloc.yml",
            root=root,
        )
        if push_loc != ["pushloc.yml: jobs.check.steps[0]: script was not loaded: ./install.ps1"]:
            raise AssertionError(push_loc)
        with tempfile.TemporaryDirectory(prefix="sccache-outside-") as outside_raw:
            outside_file = Path(outside_raw) / "secret.sh"
            outside_file.write_text("cargo install sccache\n", encoding="utf-8")
            link = root / "link.sh"
            link.symlink_to(outside_file)
            link_hits = sccache_pin_violations(
                "name: linkout\non: workflow_dispatch\njobs:\n  check:\n"
                "    runs-on: ubuntu-latest\n    steps:\n"
                "      - run: bash link.sh\n"
                "      - run: bash ./link.sh\n",
                path="linkout.yml",
                root=root,
            )
            if link_hits != [
                "linkout.yml: jobs.check.steps[0]: script was not loaded: link.sh",
                "linkout.yml: jobs.check.steps[1]: script was not loaded: ./link.sh",
            ]:
                raise AssertionError(link_hits)
            _call_is("bare outside", lambda: _bare_entry_outside(root, "link.sh"), True)
            outer_name = root / "Outer.sh"
            outer_name.symlink_to(outside_file)
            (root / "outer.sh").write_text("echo ok\n", encoding="utf-8")
            _call_is("exact outside", lambda: _bare_entry_outside(root, "Outer.sh"), True)
            _call_is("exact inside", lambda: _bare_entry_outside(root, "outer.sh"), False)
            only = root / "Only.sh"
            only.symlink_to(outside_file)
            _call_is("casefold outside", lambda: _bare_entry_outside(root, "only.sh"), True)
            (root / "inside.sh").write_text("echo ok\n", encoding="utf-8")
            _call_is("inside file", lambda: _bare_entry_outside(root, "inside.sh"), False)
            _call_is("missing bare", lambda: _bare_entry_outside(root, "notes.sh"), False)
            real_entry = root / "real-entry"
            real_entry.mkdir()
            (real_entry / "inside.sh").write_text("echo ok\n", encoding="utf-8")
            alias_entry = root / "alias-entry"
            alias_entry.symlink_to(real_entry, target_is_directory=True)
            _call_is(
                "symlink root",
                lambda: _bare_entry_outside(alias_entry, "inside.sh"),
                False,
            )
            link.unlink()
            outer_name.unlink()
            only.unlink()
        dock_bit = root / "dockbit"
        dock_bit.mkdir()
        (dock_bit / "entry.sh").write_text("echo ok\ncd tools\n", encoding="utf-8")
        (dock_bit / "action.yml").write_text(
            "name: d\nruns:\n  using: docker\n  image: entry.sh\n",
            encoding="utf-8",
        )
        dock_seen = _Seen()
        dock_first = sccache_pin_violations(
            "name: dockbit\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./dockbit\n",
            path="dockbit.yml",
            root=root,
            seen=dock_seen,
        )
        if dock_first != []:
            raise AssertionError(dock_first)
        dock_second = sccache_pin_violations(
            "name: dockbit2\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: bash dockbit/entry.sh && bash ./install.sh\n",
            path="dockbit2.yml",
            root=root,
            seen=dock_seen,
        )
        if dock_second != ["dockbit2.yml: jobs.check.steps[0]: script was not loaded: ./install.sh"]:
            raise AssertionError(dock_second)
        dock_cd = root / "dockcd"
        dock_cd.mkdir()
        (dock_cd / "install.sh").write_text("echo ok\n", encoding="utf-8")
        (dock_cd / "tools").mkdir()
        (dock_cd / "tools" / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (dock_cd / "Dockerfile").write_text("RUN cd tools && bash ./install.sh\n", encoding="utf-8")
        (dock_cd / "action.yml").write_text(
            "name: d\nruns:\n  using: docker\n  image: Dockerfile\n",
            encoding="utf-8",
        )
        docker_cd = sccache_pin_violations(
            "name: dockcd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./dockcd\n",
            path="call-dockcd.yml",
            root=root,
        )
        if docker_cd != ["dockcd/Dockerfile: script: script was not loaded: ./install.sh"]:
            raise AssertionError(docker_cd)
        (tools / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (root / "Setup.ps1").write_text("cargo install sccache\n", encoding="utf-8")
        case_ps1 = sccache_pin_violations(
            "name: caseps\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: pwsh -File setup.ps1\n",
            path="caseps.yml",
            root=root,
        )
        if case_ps1 != ["Setup.ps1: script: literal sccache"]:
            raise AssertionError(case_ps1)
        (root / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        case_sh = sccache_pin_violations(
            "name: casesh\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash INSTALL.sh\n",
            path="casesh.yml",
            root=root,
        )
        if case_sh != ["install.sh: script: literal sccache"]:
            raise AssertionError(case_sh)
        (root / "Twin.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (root / "twin.sh").write_text("echo ok\n", encoding="utf-8")
        case_exact = sccache_pin_violations(
            "name: caseexact\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash Twin.sh\n",
            path="caseexact.yml",
            root=root,
        )
        if case_exact != ["Twin.sh: script: literal sccache"]:
            raise AssertionError(case_exact)
        (tools / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        case_path = sccache_pin_violations(
            "name: casepath\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash Tools/install.sh\n",
            path="casepath.yml",
            root=root,
        )
        if case_path != ["casepath.yml: jobs.check.steps[0]: script was not loaded: Tools/install.sh"]:
            raise AssertionError(case_path)
        call_dir = root / "callscript"
        call_dir.mkdir()
        (call_dir / "called.yml").write_text(
            "name: called\non:\n  workflow_call:\n    inputs:\n      cmd:\n"
            "        type: string\n        default: bash tools/install.sh\n"
            "jobs:\n  check:\n    runs-on: ubuntu-latest\n    steps:\n"
            "      - run: ${{ inputs.cmd }}\n",
            encoding="utf-8",
        )
        call_default = sccache_pin_violations(
            (call_dir / "called.yml").read_text(encoding="utf-8"),
            path="callscript/called.yml",
            root=root,
        )
        if call_default != ["tools/install.sh: script: literal sccache"]:
            raise AssertionError(call_default)
        call_omit = sccache_pin_violations(
            "name: omit\non: workflow_dispatch\njobs:\n  call:\n"
            "    uses: ./callscript/called.yml\n",
            path="omit.yml",
            root=root,
        )
        if call_omit != ["tools/install.sh: script: literal sccache"]:
            raise AssertionError(call_omit)
        act_dir = root / "actdefault"
        act_dir.mkdir()
        (act_dir / "action.yml").write_text(
            "name: act\ninputs:\n  cmd:\n    default: bash tools/install.sh\n"
            "runs:\n  using: composite\n  steps:\n    - run: echo ok\n",
            encoding="utf-8",
        )
        act_default = sccache_pin_violations(
            (act_dir / "action.yml").read_text(encoding="utf-8"),
            path="actdefault/action.yml",
            root=root,
        )
        if act_default != ["tools/install.sh: script: literal sccache"]:
            raise AssertionError(act_default)
        nest_dock = root / "nestdock"
        nest_dock.mkdir()
        (nest_dock / "Dockerfile").write_text("RUN bash install.sh\n", encoding="utf-8")
        (nest_dock / "install.sh").write_text("cargo install sccache --locked\n", encoding="utf-8")
        (nest_dock / "action.yml").write_text(
            "name: d\nruns:\n  using: docker\n  image: Dockerfile\n",
            encoding="utf-8",
        )
        nest_dock_hits = sccache_pin_violations(
            "name: nestdock\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./nestdock\n",
            path="call-nestdock.yml",
            root=root,
        )
        if nest_dock_hits != ["nestdock/install.sh: script: literal sccache"]:
            raise AssertionError(nest_dock_hits)
        nest_entry = root / "nestentry"
        nest_entry.mkdir()
        (nest_entry / "install.sh").write_text("bash other.sh\n", encoding="utf-8")
        (nest_entry / "other.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (nest_entry / "action.yml").write_text(
            "name: d\nruns:\n  using: docker\n  image: docker://ubuntu:24.04\n"
            "  entrypoint: install.sh\n",
            encoding="utf-8",
        )
        nest_entry_hits = sccache_pin_violations(
            "name: nestentry\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./nestentry\n",
            path="call-nestentry.yml",
            root=root,
        )
        if nest_entry_hits != ["nestentry/other.sh: script: literal sccache"]:
            raise AssertionError(nest_entry_hits)
        nest_js = root / "nestjs"
        (nest_js / "tools").mkdir(parents=True)
        (nest_js / "index.js").write_text("execSync('bash tools/hook.sh')\n", encoding="utf-8")
        (nest_js / "tools" / "hook.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (nest_js / "action.yml").write_text(
            "name: js\nruns:\n  using: node20\n  main: index.js\n",
            encoding="utf-8",
        )
        nest_js_hits = sccache_pin_violations(
            "name: nestjs\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./nestjs\n",
            path="call-nestjs.yml",
            root=root,
        )
        if nest_js_hits != ["nestjs/tools/hook.sh: script: literal sccache"]:
            raise AssertionError(nest_js_hits)
        shape = root / "shape"
        shape.mkdir()
        (shape / "action.yml").write_text(
            "name: d\nruns:\n  using: docker\n  image: Dockerfile\n  entrypoint: install\n",
            encoding="utf-8",
        )
        shape_hits = sccache_pin_violations(
            "name: shape\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./shape\n",
            path="call-shape.yml",
            root=root,
        )
        if shape_hits != [
            "shape/action.yml: runs.image: script was not loaded: shape/Dockerfile"
        ]:
            raise AssertionError(shape_hits)
        (tools / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        case_path_last = sccache_pin_violations(
            "name: caselast\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash tools/INSTALL.sh\n",
            path="caselast.yml",
            root=root,
        )
        if case_path_last != [
            "caselast.yml: jobs.check.steps[0]: script was not loaded: tools/INSTALL.sh"
        ]:
            raise AssertionError(case_path_last)
        if (root / ".Bad.sh").exists():
            (root / ".Bad.sh").unlink()
        (root / ".bad.sh").write_text("cargo install sccache\n", encoding="utf-8")
        dot_case = sccache_pin_violations(
            "name: dotcase\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash .Bad.sh\n",
            path="dotcase.yml",
            root=root,
        )
        if dot_case != ["dotcase.yml: jobs.check.steps[0]: script was not loaded: .Bad.sh"]:
            raise AssertionError(dot_case)
        (root / "dir.sh").mkdir()
        (root / "Dir.sh").write_text("cargo install sccache\n", encoding="utf-8")
        dir_case = sccache_pin_violations(
            "name: dircase\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash dir.sh\n",
            path="dircase.yml",
            root=root,
        )
        if dir_case != ["Dir.sh: script: literal sccache"]:
            raise AssertionError(dir_case)
        missing_parent = sccache_pin_violations(
            "name: missdir\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: missing-dir\n        run: bash install.sh\n",
            path="missdir.yml",
            root=root,
        )
        if missing_parent != [
            "missdir.yml: jobs.check.steps[0]: script was not loaded: missing-dir/install.sh"
        ]:
            raise AssertionError(missing_parent)
        escaped_wd = sccache_pin_violations(
            "name: escwd\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n"
            "      - working-directory: ../../outside\n        run: bash install.sh\n",
            path="escwd.yml",
            root=root,
        )
        if escaped_wd != [
            "escwd.yml: jobs.check.steps[0]: script was not loaded: ../../outside/install.sh"
        ]:
            raise AssertionError(escaped_wd)
        outside = root.parent / "sccache-case-outside.sh"
        outside.write_text("cargo install sccache\n", encoding="utf-8")
        try:
            (root / "link.sh").symlink_to(outside)
            outside_link = sccache_pin_violations(
                "name: outlink\non: workflow_dispatch\njobs:\n  check:\n"
                "    runs-on: ubuntu-latest\n    steps:\n      - run: bash LINK.sh\n",
                path="outlink.yml",
                root=root,
            )
        finally:
            outside.unlink(missing_ok=True)
            (root / "link.sh").unlink(missing_ok=True)
        if outside_link != ["outlink.yml: jobs.check.steps[0]: script was not loaded: LINK.sh"]:
            raise AssertionError(outside_link)
        (real / "Only.sh").write_text("cargo install sccache\n", encoding="utf-8")
        alias_case = sccache_pin_violations(
            "name: aliascase\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: bash only.sh\n",
            path="aliascase.yml",
            root=alias,
        )
        if alias_case != ["Only.sh: script: literal sccache"]:
            raise AssertionError(alias_case)
        alias_dock = real / "aliasdock"
        alias_dock.mkdir()
        (alias_dock / "Dockerfile").write_text("RUN bash install.sh\n", encoding="utf-8")
        (alias_dock / "install.sh").write_text("cargo install sccache\n", encoding="utf-8")
        (alias_dock / "action.yml").write_text(
            "name: d\nruns:\n  using: docker\n  image: Dockerfile\n",
            encoding="utf-8",
        )
        alias_dock_hits = sccache_pin_violations(
            "name: aliasdock\non: workflow_dispatch\njobs:\n  check:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - uses: ./aliasdock\n",
            path="call-aliasdock.yml",
            root=alias,
        )
        if alias_dock_hits != ["aliasdock/install.sh: script: literal sccache"]:
            raise AssertionError(alias_dock_hits)
    if _literal_left("echo ok") is not False:
        raise AssertionError("clean text")
    if _literal_left("") is not False:
        raise AssertionError("empty text")
    if _literal_left(None) is not False:
        raise AssertionError("non-string")
    if _literal_left("SCCACHE") is not True:
        raise AssertionError("upper literal")
    if _script_tokens(None) != []:
        raise AssertionError("non-string tokens")
    if _is_local("./custom/tool") is not True:
        raise AssertionError("dot local")
    if _is_local("../outside") is not True:
        raise AssertionError("parent local")
    if _is_local("mozilla-actions/sccache-action@v0.0.11") is not False:
        raise AssertionError("remote local")
    if _split_action("noslash") is not None:
        raise AssertionError("noslash")
    if _split_action("mozilla-actions/sccache-action") is not None:
        raise AssertionError("no at")
    if _split_action("owner/repo/extra@v1") is not None:
        raise AssertionError("extra slash")
    parsed = _split_action("  Mozilla-Actions/Sccache-Action@v0.0.11".strip())
    if parsed != ("mozilla-actions/sccache-action", "v0.0.11"):
        raise AssertionError(parsed)
    if _read_text(None) is not None:
        raise AssertionError("read none")
    if _read_text(ROOT / "scripts" / "ci" / "no-such-sccache.sh") is not None:
        raise AssertionError("read missing")
    if _sccache_inside(ROOT, "../outside.sh") is not None:
        raise AssertionError("inside escape")
def action_ref_violation(action: str, ref: str) -> str | None:
    if action not in ACTION_MAJOR_FLOORS:
        return None
    if (
        not ref
        or ref in UNPINNED_BRANCH_REFS
        or "/" in ref
        or ref.startswith("refs/")
        or ref.startswith(".")
    ):
        return f"{UNPINNED_REF_MSG} {action}@{ref!r}"
    if re.fullmatch(r"[0-9a-f]{40}", ref):
        return None
    major = re.fullmatch(r"v([0-9]+)", ref)
    if major:
        floor = ACTION_MAJOR_FLOORS[action]
        if int(major.group(1)) < floor:
            return f"{action}@{ref} {BELOW_FLOOR_MSG} v{floor}"
        return None
    return f"{action}@{ref} {NON_SHA_TAG_MSG}"


def workflow_action_pin_violations(text: str, *, path: str = "") -> list[str]:
    violations: list[str] = []
    prefix = f"{path}: " if path else ""
    for line_no, line in enumerate(text.splitlines(), start=1):
        match = ACTION_USES_RE.search(line)
        if not match:
            continue
        violation = action_ref_violation(match.group("action"), match.group("ref"))
        if violation:
            violations.append(f"{prefix}{line_no}: {violation}")
    return violations


def find_action_uses_pos(block: str, action: str) -> int:
    pos = -1
    for match in ACTION_USES_RE.finditer(block):
        if match.group("action") == action:
            pos = match.start()
    return pos


def summary_checkout_step_line(text: str) -> str:
    summary = mutation_summary_job(text)
    for line in summary.splitlines():
        if "uses: actions/checkout@" in line:
            return line
    raise AssertionError("mutants-summary missing checkout step")


def _exec_action_ref_violation_from_source(source: str):
    namespace: dict[str, object] = {
        "re": re,
        "ACTION_MAJOR_FLOORS": ACTION_MAJOR_FLOORS,
        "UNPINNED_BRANCH_REFS": UNPINNED_BRANCH_REFS,
        "UNPINNED_REF_MSG": UNPINNED_REF_MSG,
        "NON_SHA_TAG_MSG": NON_SHA_TAG_MSG,
        "BELOW_FLOOR_MSG": BELOW_FLOOR_MSG,
    }
    exec(compile(source, "<action_ref_violation>", "exec"), namespace)
    fn = namespace.get("action_ref_violation")
    if not callable(fn):
        raise RuntimeError("action_ref_violation missing after exec")
    return fn


def _broken_action_ref_violation(old: str, new: str):
    source = inspect.getsource(action_ref_violation).replace(old, new, 1)
    return _exec_action_ref_violation_from_source(source)


def workflow_texts() -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for path in sorted(WORKFLOWS.glob("*.yml"))}


def workflow_display_names() -> set[str]:
    names: set[str] = set()
    name_re = re.compile(r"^name:\s*(.+?)\s*$")
    for text in workflow_texts().values():
        for line in text.splitlines():
            match = name_re.match(line)
            if not match:
                continue
            value = match.group(1).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            names.add(value)
            break
    return names


def nightly_failure_watched_workflows(text: str) -> list[str]:
    watched: list[str] = []
    in_list = False
    for line in text.splitlines():
        if re.match(r"^\s+workflows:\s*$", line):
            in_list = True
            continue
        if not in_list:
            continue
        item = re.match(r"^\s+-\s+(.+)\s*$", line)
        if item:
            watched.append(item.group(1).strip())
            continue
        if line.strip():
            break
    return watched


def has_pull_request(text: str) -> bool:
    # Quoted "on" (scorecard) and bare on: both count.
    in_on = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped in {"on:", '"on":'}:
            in_on = True
            continue
        if in_on and line and not line.startswith(" ") and not line.startswith("#"):
            in_on = False
        if in_on and stripped.startswith("pull_request:"):
            return True
    return False


def jobs_missing_timeout(text: str) -> list[str]:
    lines = text.splitlines()
    in_jobs = False
    current = None
    has_timeout = False
    missing: list[str] = []

    def flush() -> None:
        nonlocal current, has_timeout
        if current and not has_timeout:
            missing.append(current)
        current = None
        has_timeout = False

    for line in lines:
        if line.startswith("jobs:"):
            in_jobs = True
            continue
        if not in_jobs:
            continue
        if line and not line.startswith(" ") and not line.startswith("#"):
            flush()
            break
        if (
            line.startswith("  ")
            and not line.startswith("   ")
            and line.rstrip().endswith(":")
            and not line.strip().startswith("#")
        ):
            flush()
            current = line.strip()[:-1]
            has_timeout = False
            continue
        if current and "timeout-minutes:" in line:
            has_timeout = True
    flush()
    return missing


MUTATION_TESTING = WORKFLOWS / "mutation-testing.yml"
VERIFY_BASELINE_ERROR = "baseline did not complete successfully"
VERIFY_NO_MUTANTS_ERROR = "no mutant outcomes recorded after baseline"
VERIFY_END_TIME_ERROR = "cargo-mutants did not finish (end_time is null)"
VERIFY_INCOMPLETE_ERROR = "incomplete shard:"


def mutation_testing_text() -> str:
    return MUTATION_TESTING.read_text(encoding="utf-8")


def mutation_ai_job(text: str) -> str:
    return text.split("  mutants-ai:\n", 1)[1].split("\n  mutants-behavior:\n", 1)[0]


def mutation_summary_job(text: str) -> str:
    return text.split("  mutants-summary:\n", 1)[1]


def job_step_block(job: str, step_name: str) -> str:
    marker = f"- name: {step_name}"
    start = job.find(marker)
    if start < 0:
        raise AssertionError(f"missing step {step_name!r}")
    rest = job[start + len(marker) :]
    next_step = rest.find("\n      - ")
    if next_step < 0:
        return rest
    return rest[:next_step]


def _run_script(step_block: str) -> str:
    if "run:" not in step_block:
        return ""
    return step_block.split("run:", 1)[1]


def _python_run_lines(run: str) -> list[str]:
    return [
        line
        for line in run.splitlines()
        if "python3 scripts/ci/mutation_ai_outcomes.py" in line
    ]


# actions/runner ScriptHandler.FixUpScriptContents for `shell: pwsh`, then
# `pwsh -command ". '{0}'"`. Issue #693: a bare dot-source is not that wrapper.
_RUNNER_PWSH_PREAMBLE = "$ErrorActionPreference = 'stop'\n"
_RUNNER_PWSH_EPILOGUE = (
    "if ((Test-Path -LiteralPath variable:\\LASTEXITCODE)) { exit $LASTEXITCODE }\n"
)
_STATUS_FN_RE = re.compile(r"\b(?:success|always|cancelled|failure)\s*\(")
_STATUS_GUARD_RE = re.compile(
    r"(?:!\s*cancelled|always|failure|success|cancelled)\s*\(\s*\)\s*(?:&&|\|\|)\s*"
)
_STEP_OUTPUT_RE = re.compile(
    r"steps\.([A-Za-z_][A-Za-z0-9_]*)\.outputs\.([A-Za-z_][A-Za-z0-9_]*)"
)
_ALERT_ISSUE_STEPS = (
    "Create GitHub issue for regression",
    "Upload regression report",
)


def pwsh_run_body(step_block: str) -> str:
    if "run: |" not in step_block:
        raise AssertionError("step has no literal run block")
    lines = step_block.split("run: |", 1)[1].splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    indents = [len(line) - len(line.lstrip(" ")) for line in lines if line.strip()]
    if not indents:
        raise AssertionError("empty pwsh run block")
    cut = min(indents)
    body = "\n".join(line[cut:] if line.strip() else "" for line in lines)
    return body.rstrip() + "\n"


def step_if_expression(step_block: str) -> str:
    for line in step_block.splitlines():
        stripped = line.strip()
        if not stripped.startswith("if:"):
            continue
        value = stripped[3:].strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        return value
    raise AssertionError("step is missing if:")


def github_step_if_runs(
    expr: str,
    *,
    failed: bool,
    cancelled: bool,
    outputs: dict[tuple[str, str], str],
) -> bool:
    """Evaluate a step `if:` the way Actions does, including implicit success()."""
    raw = expr.strip()
    if raw.startswith("${{") and raw.endswith("}}"):
        raw = raw[3:-2].strip()
    if _STATUS_FN_RE.search(raw) is None:
        raw = f"success() && ({raw})"

    def lookup(match: re.Match[str]) -> str:
        return repr(outputs.get((match.group(1), match.group(2)), ""))

    translated = _STEP_OUTPUT_RE.sub(lookup, raw)
    translated = translated.replace("&&", " and ").replace("||", " or ")
    translated = re.sub(r"!(?!=)", " not ", translated)
    translated = re.sub(r"\bcancelled\s*\(", "cancelled_fn(", translated)
    if not re.fullmatch(r"[A-Za-z0-9_ \t\(\)\'\"=<>!]+", translated):
        raise AssertionError(f"unsupported if expression: {expr!r} -> {translated!r}")

    def success() -> bool:
        return (not failed) and (not cancelled)

    def always() -> bool:
        return True

    def cancelled_fn() -> bool:
        return cancelled

    def failure() -> bool:
        return failed

    try:
        value = eval(  # noqa: S307 — workflow if, builtins removed
            translated,
            {"__builtins__": {}},
            {
                "success": success,
                "always": always,
                "cancelled_fn": cancelled_fn,
                "failure": failure,
                "True": True,
                "False": False,
            },
        )
    except Exception as exc:
        raise AssertionError(f"could not evaluate {expr!r}: {exc}") from exc
    if not isinstance(value, bool):
        raise AssertionError(f"if expression did not return a bool: {expr!r}")
    return value


def without_status_guard(expr: str) -> str:
    stripped = expr
    for _ in range(4):
        updated = _STATUS_GUARD_RE.sub("", stripped, count=1)
        if updated == stripped:
            break
        stripped = updated
    if stripped == expr:
        raise AssertionError(f"status guard was not removed from {expr!r}")
    return stripped


def assert_alert_followup_runs(text: str) -> None:
    """Issue and upload steps run after a failed check that set has_regressions."""
    outputs = {("regression_check", "has_regressions"): "true"}
    for name in _ALERT_ISSUE_STEPS:
        block = job_step_block(text, name)
        if "continue-on-error" in block:
            raise AssertionError(f"{name} must not use continue-on-error")
        expr = step_if_expression(block)
        runs = github_step_if_runs(
            expr, failed=True, cancelled=False, outputs=outputs
        )
        if not runs:
            raise AssertionError(
                f"{name} if-guard does not run after regression_check fails "
                "with has_regressions=true"
            )
        skipped = github_step_if_runs(
            expr,
            failed=True,
            cancelled=False,
            outputs={("regression_check", "has_regressions"): "false"},
        )
        if skipped:
            raise AssertionError(f"{name} runs when has_regressions is false")


def run_alert_check_in_runner(body: str, mode: str) -> tuple[int, str, bool]:
    """Run the check step body inside the real runner pwsh wrapper."""
    with tempfile.TemporaryDirectory(prefix="benchmark-alert-") as raw:
        workspace = Path(raw)
        scripts = workspace / "scripts"
        scripts.mkdir()
        shutil.copy(
            ROOT / "scripts" / "check_benchmark_thresholds.ps1",
            scripts / "check_benchmark_thresholds.ps1",
        )
        github = workspace / ".github"
        github.mkdir()
        (github / "benchmark_thresholds.json").write_text(
            json.dumps(
                {
                    "benchmarks": {
                        "sample": {
                            "baseline": 100,
                            "max_allowed": 150,
                            "unit": "ns",
                        }
                    }
                }
            ),
            encoding="utf-8",
        )
        results = workspace / "benchmark_results"
        results.mkdir()
        if mode == "regression":
            payload = [{"name": "sample", "value": 200, "unit": "ns"}]
        elif mode == "clean":
            payload = [{"name": "sample", "value": 100, "unit": "ns"}]
        elif mode == "checker_error":
            payload = None
        else:
            raise AssertionError(f"unknown alert fixture {mode}")
        if payload is not None:
            (results / "benchmarks.json").write_text(
                json.dumps(payload), encoding="utf-8"
            )
        script_path = workspace / "runner-step.ps1"
        contents = _RUNNER_PWSH_PREAMBLE + body + _RUNNER_PWSH_EPILOGUE
        script_path.write_text(contents, encoding="utf-8")
        github_output = workspace / "github_output.txt"
        github_output.write_text("", encoding="utf-8")
        env = os.environ.copy()
        env["GITHUB_OUTPUT"] = str(github_output)
        env["GITHUB_REF_NAME"] = "main"
        command = f". '{script_path}'"
        proc = subprocess.run(
            ["pwsh", "-command", command],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        output = github_output.read_text(encoding="utf-8")
        report = (workspace / "regression_report.md").is_file()
        if mode == "clean" and proc.returncode != 0:
            detail = (proc.stdout + "\n" + proc.stderr)[-2000:]
            raise AssertionError(f"clean check exited {proc.returncode}: {detail}")
        return proc.returncode, output, report


def assert_mutation_summary_requires_ai_success(text: str) -> None:
    summary = mutation_summary_job(text)
    report = job_step_block(summary, "Generate summary report")
    run = _run_script(report)
    if 'needs.mutants-ai.result }}" != "success"' not in run:
        raise AssertionError(
            "mutants-summary must fail when needs.mutants-ai.result is not success"
        )


def assert_mutation_ai_outcome_steps_not_softened(text: str) -> None:
    ai = mutation_ai_job(text)
    for step_name in ("Verify astraweave-ai shard outcomes", "Generate mutation report"):
        block = job_step_block(ai, step_name)
        if "continue-on-error: true" in block:
            raise AssertionError(f"{step_name} must not use continue-on-error")
        for line in _python_run_lines(_run_script(block)):
            if "|| true" in line:
                raise AssertionError(f"{step_name} must not mask failures with || true")
    summary = mutation_summary_job(text)
    report = job_step_block(summary, "Generate summary report")
    if "continue-on-error: true" in report:
        raise AssertionError("summary report must not use continue-on-error")
    for line in _python_run_lines(_run_script(report)):
        if "|| true" in line:
            raise AssertionError("summary report must not mask python failures with || true")


def assert_mutation_summary_checks_out_before_scoring(text: str) -> None:
    summary = mutation_summary_job(text)
    checkout = find_action_uses_pos(summary, "actions/checkout")
    scoring = summary.find("mutation_ai_outcomes.py")
    if checkout < 0:
        raise AssertionError("mutants-summary must checkout the repository")
    if scoring < 0:
        raise AssertionError("mutants-summary must score astraweave-ai outcomes")
    if checkout > scoring:
        raise AssertionError("checkout must precede mutation_ai_outcomes.py in mutants-summary")


def assert_mutation_ai_scoring_uses_strict_eval(text: str) -> None:
    ai = mutation_ai_job(text)
    report = job_step_block(ai, "Generate mutation report")
    run = report.split("run:", 1)[1]
    if 'eval "$(python3 scripts/ci/mutation_ai_outcomes.py' in run:
        raise AssertionError("shard report must not use unchecked eval $(python3 …)")
    if "counts=$(python3 scripts/ci/mutation_ai_outcomes.py" not in run:
        raise AssertionError("shard report must capture python output before eval")
    if ': "${DECIDED:?}"' not in run or '"${SCORE:?}"' not in run:
        raise AssertionError("shard report must require DECIDED and SCORE")
    summary = mutation_summary_job(text)
    report = job_step_block(summary, "Generate summary report")
    run = report.split("run:", 1)[1]
    if 'eval "$(python3 scripts/ci/mutation_ai_outcomes.py' in run:
        raise AssertionError("summary must not use unchecked eval $(python3 …)")
    if "counts=$(python3 scripts/ci/mutation_ai_outcomes.py" not in run:
        raise AssertionError("summary must capture python output before eval")
    if ': "${DECIDED:?}"' not in run or '"${SCORE:?}"' not in run:
        raise AssertionError("summary must require DECIDED and SCORE")


# ci.yml marketplace actions, resolved from the tag each moving ref points at.
# checkout v7 -> v7.0.1, upload-artifact v7 -> v7.0.2, download-artifact v8 -> v8.0.2.
_CI_ACTION_PINS: dict[str, tuple[str, str, int]] = {
    "actions/checkout": ("3d3c42e5aac5ba805825da76410c181273ba90b1", "v7.0.1", 15),
    "actions/upload-artifact": ("cf430e030ddbb5b0abf93d22962f4752f3646cd9", "v7.0.2", 3),
    "actions/download-artifact": ("9000827ccba6bdab643e8b6fd33ac0654aef8333", "v8.0.2", 3),
}
_CI_SHA = re.compile(r"^[0-9a-f]{40}$")
_CI_VERSION_COMMENT = re.compile(r"^v[0-9]+\.[0-9]+\.[0-9]+$")
# Twelve expressions that used to sit inside run: blocks. One concurrency line
# holds two ${{ tokens. AW_CI_EXCLUDES is not in this list: the workflow reads
# the literal EXCLUDED_PACKAGES env instead.
_CI_EXPRESSION_COUNT = 54
_CI_RUN_ENV = (
    "EVENT_NAME: ${{ github.event_name }}",
    "CHANGES_RESULT: ${{ needs.changes.result }}",
    "GATE_RESULT: ${{ needs.gate.result }}",
    "LINUX_BUILD_RESULT: ${{ needs.test-linux-build.result }}",
    "LINUX_RESULT: ${{ needs.test-linux.result }}",
    "WINDOWS_RESULT: ${{ needs.test-windows.result }}",
    "MSRV_RESULT: ${{ needs.msrv.result }}",
    "DOCS_ONLY: ${{ needs.changes.outputs.docs_only }}",
    "AW_FULL: ${{ needs.changes.outputs.full }}",
    "AW_PACKAGES: ${{ needs.changes.outputs.packages }}",
    "BUILD_RESULT: ${{ needs.test-full-windows-build.result }}",
    "PARTS_RESULT: ${{ needs.test-full-windows-part.result }}",
)


def _ci_load(text: str) -> dict:
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise AssertionError(f"ci.yml did not parse: {exc}") from exc
    if not isinstance(doc, dict):
        raise AssertionError("ci.yml did not parse to a mapping")
    return doc


def _ci_uses_line(line: str) -> tuple[str, str] | None:
    """Return (uses value, version comment) for every spelling of a uses key.

    Accepts a list-item key (`- uses:`), a quoted key (`"uses":`), a space
    before the colon (`uses :`), and a quoted value. A block scalar is left
    for the YAML walk, which fails closed when the line parse misses it.
    """
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    body = stripped[2:].strip() if stripped.startswith("- ") else stripped
    key, sep, rest = body.partition(":")
    if sep != ":":
        return None
    if key.strip().strip("\"'") != "uses":
        return None
    rest = rest.strip()
    if not rest or rest[0] in "|>":
        return None
    if rest[0] in "\"'":
        quote = rest[0]
        end = rest.find(quote, 1)
        if end < 0:
            raise AssertionError(f"unclosed uses quote: {stripped}")
        value = rest[1:end]
        tail = rest[end + 1 :].strip()
        if tail.startswith("#"):
            tail = tail[1:].strip()
        elif tail:
            raise AssertionError(f"ci.yml uses value has trailing text: {stripped}")
        return value, tail
    value, marker, comment = rest.partition(" #")
    return value.strip(), comment.strip() if marker else ""


def _ci_yaml_uses(doc: dict) -> list[str]:
    found: list[str] = []
    for job in (doc.get("jobs") or {}).values():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps") or []:
            if isinstance(step, dict) and step.get("uses") is not None:
                found.append(str(step["uses"]))
    return found


# Full-string match. Nothing is stripped. A '#' or a space means the digest
# is not this reference's own suffix.
_CI_DIGEST_REF = re.compile(r"^[^#\s]*@sha256:[0-9a-f]{64}$")
_CI_ONLY_WORKSPACE_CLAIM = "only through the workspace test runs"
_CI_RELEASE_UI_PACKAGE = "-p astraweave-ui"
_CI_SHELLS = frozenset({"bash", "sh", "dash", "zsh"})
_CI_NAME = r"[A-Za-z_][A-Za-z0-9_]*"


def _ci_third_party(uses: str) -> bool:
    return "/" in uses and not uses.startswith(("./", "docker://"))


def _ci_uses_action(uses: str, action: str) -> bool:
    """True when the owner/repo of `uses` casefolds to `action`.

    GitHub owner and repository names are case-insensitive. The ref is not
    part of this match.
    """
    if "@" not in uses:
        return False
    name, _ref = uses.rsplit("@", 1)
    return name.casefold() == action.casefold()


def _ci_uses_is(uses: str, pinned: str) -> bool:
    """Owner/repo casefolds to the pin, and the ref is exactly the pinned ref."""
    if "@" not in uses or "@" not in pinned:
        return False
    name, ref = uses.rsplit("@", 1)
    expect_name, expect_ref = pinned.rsplit("@", 1)
    return name.casefold() == expect_name.casefold() and ref == expect_ref


def _ci_pinned_action(action: str) -> str | None:
    """Canonical `_CI_ACTION_PINS` key whose owner/repo casefolds to `action`."""
    folded = action.casefold()
    for name in _CI_ACTION_PINS:
        if name.casefold() == folded:
            return name
    return None


def _ci_require_digest(ref: str, where: str) -> None:
    if _CI_DIGEST_REF.fullmatch(ref) is None:
        raise AssertionError(
            f"{where}: container ref {ref!r} is not pinned to a trailing @sha256 digest"
        )


def _ci_container_image(container: object) -> str | None:
    if isinstance(container, str):
        return container
    if isinstance(container, dict) and container.get("image") is not None:
        return str(container["image"])
    return None


def _ci_container_refs(doc: dict) -> list[tuple[str, str]]:
    """Job container: and services: images. Absent on the current ci.yml."""
    refs: list[tuple[str, str]] = []
    for job_name, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        image = _ci_container_image(job.get("container"))
        if image is not None:
            refs.append((f"{job_name} container", image))
        services = job.get("services") or {}
        if not isinstance(services, dict):
            continue
        for svc_name, svc in services.items():
            where = f"{job_name} services.{svc_name}"
            if isinstance(svc, str):
                refs.append((where, svc))
            elif isinstance(svc, dict):
                if svc.get("image") is not None:
                    refs.append((f"{where}.image", str(svc["image"])))
                nested = _ci_container_image(svc.get("container"))
                if nested is not None:
                    refs.append((f"{where}.container", nested))
    return refs


def assert_ci_action_pins(text: str) -> None:
    """Every third-party uses is a full SHA with a version comment.

    The three marketplace actions also keep the SHA and tag resolved for this
    tree, at the counts in _CI_ACTION_PINS. Local `./` actions are not pinned
    here. Quoted keys, quoted values, `- uses:`, and `uses :` all count.
    """
    doc = _ci_load(text)
    yaml_uses = _ci_yaml_uses(doc)
    line_uses: list[str] = []
    counts = {action: 0 for action in _CI_ACTION_PINS}
    for line_no, line in enumerate(text.splitlines(), 1):
        parsed = _ci_uses_line(line)
        if parsed is None:
            continue
        uses, comment = parsed
        line_uses.append(uses)
        if not _ci_third_party(uses):
            continue
        if "@" not in uses:
            raise AssertionError(f"ci.yml:{line_no}: third-party action has no ref")
        action, ref = uses.rsplit("@", 1)
        if _CI_SHA.fullmatch(ref) is None or _CI_VERSION_COMMENT.fullmatch(comment) is None:
            raise AssertionError(
                f"ci.yml:{line_no}: {uses} comment {comment!r} is not a SHA pin"
            )
        pinned = _ci_pinned_action(action)
        if pinned is not None:
            expect_sha, expect_tag, _count = _CI_ACTION_PINS[pinned]
            if ref != expect_sha or comment != expect_tag:
                raise AssertionError(
                    f"ci.yml:{line_no}: {action}@{ref} #{comment}"
                )
            counts[pinned] += 1
    if sorted(line_uses) != sorted(yaml_uses):
        raise AssertionError("ci.yml uses: line scan does not match the YAML walk")
    for action, (_sha, _tag, count) in _CI_ACTION_PINS.items():
        if counts[action] != count:
            raise AssertionError(f"{action} uses: {counts[action]}, expected {count}")
    for uses in line_uses:
        if uses.startswith("docker://"):
            _ci_require_digest(uses, "uses")
    for where, image in _ci_container_refs(doc):
        _ci_require_digest(image, where)


def assert_ci_checkouts_drop_credentials(text: str) -> None:
    doc = yaml.safe_load(text)
    count = 0
    for job_name, job in doc["jobs"].items():
        for index, step in enumerate(job.get("steps") or [], 1):
            uses = str(step.get("uses") or "")
            if not _ci_uses_action(uses, "actions/checkout"):
                continue
            count += 1
            with_ = step.get("with") or {}
            if with_.get("persist-credentials") is not False:
                raise AssertionError(f"{job_name} step {index} persists credentials")
    if count != 15:
        raise AssertionError(f"ci.yml checkouts: {count}, expected 15")
    if text.count("persist-credentials: false") != 15:
        raise AssertionError("persist-credentials: false count is not 15")


# `scripts/` as its own path segment. `/`, `$`, and `.` may precede it.
# `myscripts/` does not match.
_CI_REPO_SCRIPT = re.compile(r"(?:^|[^A-Za-z0-9_])scripts/")
_CI_CHECKOUT_USES = "actions/checkout@" + _CI_ACTION_PINS["actions/checkout"][0]
_CI_CHECKOUT_BLOCK_KEYS = frozenset(
    {
        "path",
        "repository",
        "sparse-checkout",
        "github-server-url",
        "ref",
        "token",
        "ssh-key",
        "clean",
    }
)


def _ci_step_checks_out_this_repo(step: dict) -> bool:
    """This repo, at the workspace root, unconditionally.

    `uses` is exactly the pinned checkout. A prefix of that SHA does not
    count. `if`, `path`, `repository`, `sparse-checkout`, `github-server-url`,
    `ref`, `token`, `ssh-key`, and `clean` do not count.
    Other `with` keys (persist-credentials, fetch-depth, fetch-tags, lfs) stay.
    """
    if step.get("if") is not None:
        return False
    if not _ci_uses_is(str(step.get("uses") or ""), _CI_CHECKOUT_USES):
        return False
    with_ = step.get("with")
    if with_ is None:
        return True
    if not isinstance(with_, dict):
        return False
    for key in with_:
        if str(key).lower() in _CI_CHECKOUT_BLOCK_KEYS:
            return False
    return True


def _ci_checkout_path_is_plain_relative_subdir(value: object) -> bool:
    """True only for a plain relative subdirectory of the workspace.

    A later checkout keeps the earlier workspace flag only for that path.
    An expression, an absolute path, an empty path, and a path that
    normalizes to the workspace root are not a plain relative subdirectory.
    Leading and trailing whitespace is stripped, backslashes become slashes,
    and `posixpath.normpath` collapses `.` segments, so `./elsewhere` is
    the subdirectory `elsewhere`.
    """
    text = str(value).strip().replace("\\", "/")
    if text == "" or "$" in text or text.startswith("/"):
        return False
    normalized = posixpath.normpath(text)
    if normalized in {".", "", ".."} or normalized.startswith("../") or normalized.startswith("/"):
        return False
    return True


def _ci_checkout_replaces_workspace(step: dict) -> bool:
    """A checkout whose path is the workspace root.

    A later checkout replaces the tree unless its path is a plain relative
    subdirectory. An expression path and an absolute path clear the flag.
    `././` and `.//` normalize to the workspace root and also clear it.
    """
    uses = str(step.get("uses") or "")
    if not _ci_uses_action(uses, "actions/checkout"):
        return False
    with_ = step.get("with")
    if not isinstance(with_, dict):
        return True
    for key, value in with_.items():
        if str(key).lower() == "path" and _ci_checkout_path_is_plain_relative_subdir(value):
            return False
    return True


def assert_ci_repo_scripts_follow_checkout(text: str) -> None:
    """A run that contains a `scripts/` path segment must follow a checkout of this repo.

    The checkout is `_ci_step_checks_out_this_repo`: `uses` is exactly
    `actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1`, the step has
    no `if`, and `with` has no `path`, `repository`, `sparse-checkout`,
    `github-server-url`, `ref`, `token`, `ssh-key`, or `clean`.
    A later checkout clears that flag unless its path is a plain relative subdirectory.
    The path segment matches after `/` or `$GITHUB_WORKSPACE/`, and inside
    `.github/scripts/`. `myscripts/` does not match.
    """
    doc = _ci_load(text)
    for job_name, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        saw_checkout = False
        for index, step in enumerate(job.get("steps") or [], 1):
            if not isinstance(step, dict):
                continue
            if _ci_step_checks_out_this_repo(step):
                saw_checkout = True
            elif _ci_checkout_replaces_workspace(step):
                saw_checkout = False
            run = step.get("run")
            if isinstance(run, str) and _CI_REPO_SCRIPT.search(run) and not saw_checkout:
                raise AssertionError(
                    f"{job_name} step {index} runs a repo script before checkout"
                )


def assert_ci_permissions(text: str) -> None:
    """contents: read at the workflow, and no per-job grant.

    Checkout needs contents: read. Upload, download, sccache, and rust-cache
    use the runner runtime token. No step pushes or calls the GitHub API.
    """
    if "pull_request_target" in text:
        raise AssertionError("ci.yml must not use pull_request_target")
    doc = yaml.safe_load(text)
    if doc.get("permissions") != {"contents": "read"}:
        raise AssertionError(f"workflow permissions: {doc.get('permissions')}")
    for job_name, job in doc["jobs"].items():
        if "permissions" in job:
            raise AssertionError(f"{job_name} grants {job['permissions']}")


def _ci_mapping_value(mapping: object, name: str) -> object:
    """First value whose key casefolds to name. Actions input names are case-insensitive."""
    if not isinstance(mapping, dict):
        return None
    for key, value in mapping.items():
        if str(key).lower() == name:
            return value
    return None


def _ci_add_shell(found: list[tuple[str, str]], where: str, shell: object) -> None:
    if isinstance(shell, str):
        found.append((where, shell))


def _ci_executed_texts(doc: dict) -> list[tuple[str, str]]:
    """run, shell, defaults.run.shell, and with.script values.

    shell and script match case-insensitively (Shell, SCRIPT). Actions
    interpolates those inputs before execution. A with value that is not a
    script input stays out of this list.
    """
    found: list[tuple[str, str]] = []
    defaults = doc.get("defaults") if isinstance(doc.get("defaults"), dict) else {}
    workflow_run = _ci_mapping_value(defaults, "run")
    if isinstance(workflow_run, dict):
        _ci_add_shell(found, "defaults.run.shell", _ci_mapping_value(workflow_run, "shell"))
    for job_name, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        job_defaults = _ci_mapping_value(job, "defaults")
        job_run = _ci_mapping_value(job_defaults, "run")
        if isinstance(job_run, dict):
            _ci_add_shell(
                found, f"{job_name} defaults.run.shell", _ci_mapping_value(job_run, "shell")
            )
        for index, step in enumerate(job.get("steps") or [], 1):
            if not isinstance(step, dict):
                continue
            where = f"{job_name} step {index}"
            run = step.get("run")
            if isinstance(run, str):
                found.append((f"{where} run", run))
            _ci_add_shell(found, f"{where} shell", _ci_mapping_value(step, "shell"))
            with_ = _ci_mapping_value(step, "with")
            if not isinstance(with_, dict):
                continue
            for key, value in with_.items():
                if str(key).lower() == "script" and isinstance(value, str):
                    found.append((f"{where} with.{key}", value))
    return found


def ci_run_expression_hits(text: str) -> list[str]:
    """Expressions in run, shell, defaults.run.shell, and with.script.

    The original text and the unconditionally joined text are both checked.
    """
    hits: list[str] = []
    for where, body in _ci_executed_texts(_ci_load(text)):
        if "${{" in body or "${{" in _ci_join_continuations(body):
            hits.append(where)
    return hits


def _ci_expression_env_names(doc: dict) -> set[str]:
    """Workflow, job, and step env names whose value contains ${{ .

    An `env:` value that is not a mapping is an error. A scalar expression
    would bind names this scan cannot list.
    """
    names: set[str] = set()

    def take(env: object, where: str) -> None:
        if env is None:
            return
        if not isinstance(env, dict):
            raise AssertionError(f"{where} env is not a mapping")
        for key, value in env.items():
            if isinstance(value, str) and "${{" in value:
                names.add(str(key))

    take(doc.get("env"), "workflow")
    for job_name, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        take(job.get("env"), f"{job_name} job")
        for index, step in enumerate(job.get("steps") or [], 1):
            if isinstance(step, dict):
                take(step.get("env"), f"{job_name} step {index}")
    return names


def _ci_run_scripts(doc: dict) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for job_name, job in (doc.get("jobs") or {}).items():
        if not isinstance(job, dict):
            continue
        for index, step in enumerate(job.get("steps") or [], 1):
            if isinstance(step, dict) and isinstance(step.get("run"), str):
                found.append((f"{job_name} step {index} run", step["run"]))
    return found


def _ci_assignment_edges(script: str) -> list[tuple[str, str, tuple[int, int]]]:
    """Plain assignments name="$SRC" or name="${SRC}" at a command position.

    The value is the whole quoted word. Returns (target, source, expansion span).
    """
    edges: list[tuple[str, str, tuple[int, int]]] = []
    pattern = re.compile(
        rf"(?m)(?:^|[;&|(])[ \t]*({_CI_NAME})=\"(?:\$({_CI_NAME})|\$\{{({_CI_NAME})\}})\""
    )
    for match in pattern.finditer(script):
        target = match.group(1)
        if match.group(2) is not None:
            source = match.group(2)
            span = (match.start(2) - 1, match.end(2))
        else:
            source = match.group(3)
            span = (match.start(3) - 2, match.end(3) + 1)
        text = script[span[0] : span[1]]
        expect = f"${source}" if match.group(2) is not None else "${" + source + "}"
        if text != expect:
            raise AssertionError(f"assignment span {text!r} is not {expect!r}")
        edges.append((target, source, span))
    return edges


def _ci_test_spans(script: str, names: set[str]) -> set[tuple[int, int]]:
    """Left operand of '=' or '!=' inside a single-bracket test."""
    spans: set[tuple[int, int]] = set()
    for name in names:
        pattern = re.compile(
            rf"(?<!\[)\[(?!\[)[ \t]*\"(\${re.escape(name)}|\$\{{{re.escape(name)}\}})\""
            rf"[ \t]*(?:!=|=(?!=))[ \t]+[^\]\n;]*\]"
        )
        for match in pattern.finditer(script):
            spans.add((match.start(1), match.end(1)))
    return spans


def _ci_watched_occurrences(script: str, names: set[str]) -> list[tuple[int, int, str]]:
    found: list[tuple[int, int, str]] = []
    occupied: list[tuple[int, int]] = []
    for name in names:
        for match in re.finditer(rf"\$\{{{re.escape(name)}\}}", script):
            found.append((match.start(), match.end(), name))
            occupied.append((match.start(), match.end()))

    def covered(start: int) -> bool:
        return any(a <= start < b for a, b in occupied)

    for name in names:
        for match in re.finditer(rf"\${re.escape(name)}\b", script):
            if covered(match.start()):
                continue
            found.append((match.start(), match.end(), name))
        for match in re.finditer(r"\$\{[^{}]*\}", script):
            body = script[match.start() + 2 : match.end() - 1]
            if body == name:
                continue
            if re.search(
                rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])", body
            ):
                found.append((match.start(), match.end(), name))
    return found


def _ci_span_inside(span: tuple[int, int], regions: set[tuple[int, int]] | list[tuple[int, int]]) -> bool:
    start, end = span
    return any(region_start <= start and end <= region_end for region_start, region_end in regions)


def _ci_join_continuations(script: str) -> str:
    """Join every backslash-newline and backslash-CRLF, ignoring quote state.

    A backslash immediately before LF or CRLF is removed with that line
    ending. The next line is kept, including its leading spaces. Repeated
    continuations join in the same pass. Quote state, comments, and an
    escaped backslash do not disable the join. The scans also run on the
    original text, so a join that hides a later command still fails.
    """
    out: list[str] = []
    index = 0
    length = len(script)
    while index < length:
        ch = script[index]
        if ch == "\\" and index + 1 < length:
            nxt = script[index + 1]
            if nxt == "\n":
                index += 2
                continue
            if nxt == "\r" and index + 2 < length and script[index + 2] == "\n":
                index += 3
                continue
        out.append(ch)
        index += 1
    return "".join(out)


def _ci_blank_hash_comments(script: str) -> str:
    """Replace every `#` through the end of its line with spaces.

    The blanking ignores quote state, so an apostrophe in a comment cannot
    hide the following command. Newlines stay. The scans also run on the
    unblanked text, so a `#` inside quotes cannot hide a banned form.
    """
    out: list[str] = []
    index = 0
    length = len(script)
    while index < length:
        if script[index] == "#":
            while index < length and script[index] not in "\r\n":
                out.append(" ")
                index += 1
            continue
        out.append(script[index])
        index += 1
    return "".join(out)


def _ci_guard_views(script: str) -> list[str]:
    """Original, joined, and comment-blanked views of one guarded script."""
    views: list[str] = []
    for text in (script, _ci_join_continuations(script)):
        views.append(text)
        views.append(_ci_blank_hash_comments(text))
    return views


def _ci_quote_remove(script: str) -> tuple[str, list[int]]:
    """Drop quotes and unquoted backslashes. `origin[i]` is the source index of plain[i].

    `EVENT_NA''ME`, `EVENT_NA""ME`, and `EVENT_NA\\ME` become `EVENT_NAME`.
    """
    plain: list[str] = []
    origin: list[int] = []
    index = 0
    length = len(script)
    state = "bare"
    while index < length:
        ch = script[index]
        if state == "single":
            if ch == "'":
                state = "bare"
                index += 1
                continue
            plain.append(ch)
            origin.append(index)
            index += 1
            continue
        if state == "double":
            if ch == "\\" and index + 1 < length:
                plain.append(script[index + 1])
                origin.append(index + 1)
                index += 2
                continue
            if ch == '"':
                state = "bare"
                index += 1
                continue
            plain.append(ch)
            origin.append(index)
            index += 1
            continue
        if ch == "'":
            state = "single"
            index += 1
            continue
        if ch == '"':
            state = "double"
            index += 1
            continue
        if ch == "\\" and index + 1 < length:
            plain.append(script[index + 1])
            origin.append(index + 1)
            index += 2
            continue
        plain.append(ch)
        origin.append(index)
        index += 1
    return "".join(plain), origin


def _ci_bare_name_occurrences(script: str, names: set[str]) -> list[tuple[int, int, str]]:
    """Whole-word NAME that is not an assignment target (`NAME=`).

    The script is matched after quote and backslash removal. Spans are mapped
    back to the source so an allowlisted expansion still covers the name.
    """
    plain, origin = _ci_quote_remove(script)
    found: list[tuple[int, int, str]] = []
    for name in names:
        for match in re.finditer(
            rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_=])",
            plain,
        ):
            start = origin[match.start()]
            end = origin[match.end() - 1] + 1
            found.append((start, end, name))
    return found


def ci_watched_use_violations(script: str, names: set[str]) -> list[str]:
    """Watched names outside the two allowlisted forms.

    name="$WATCHED" and name="${WATCHED}" are allowed, and the target becomes
    watched for the rest of this script. [ "$WATCHED" = ... ] and
    [ "$WATCHED" != ... ] are allowed when that expansion is the whole left
    operand. The tested failing spellings include `printenv WATCHED`,
    `os.environ["WATCHED"]`, a name inside `${...}`, `$WATCHED`,
    `${WATCHED}`, and a bare name inside a quoted `echo` or `printf`
    argument. There is no prose exception. The scan runs on the original
    text, the unconditionally joined text, and each text with `#` comments
    blanked. This is a regression guard against accidental misuse, not a
    security boundary.
    """
    found: list[str] = []
    for view in _ci_guard_views(script):
        for name in _ci_watched_use_violations_one(view, names):
            if name not in found:
                found.append(name)
    return found


def _ci_watched_use_violations_one(script: str, names: set[str]) -> list[str]:
    watched = set(names)
    edges = _ci_assignment_edges(script)
    changed = True
    while changed:
        changed = False
        for target, source, _span in edges:
            if source in watched and target not in watched:
                watched.add(target)
                changed = True
    allowed = {span for _target, source, span in edges if source in watched}
    allowed |= _ci_test_spans(script, watched)
    expansions = _ci_watched_occurrences(script, watched)
    expansion_spans = [(start, end) for start, end, _name in expansions]
    violations: list[str] = []
    for start, end, name in expansions:
        if (start, end) not in allowed:
            violations.append(name)
    for start, end, name in _ci_bare_name_occurrences(script, watched):
        if _ci_span_inside((start, end), expansion_spans):
            continue
        if _ci_span_inside((start, end), allowed):
            continue
        violations.append(name)
    return violations


def ci_guarded_form_bans(script: str) -> list[str]:
    """Outright bans in a guarded script.

    The tested failing spellings are `$'...'` and `$"..."` forms, including
    `$'EVENT_NA\\x4dE'`, `echo $'hello'`, and `echo $"hello"`, and unquoted
    brace forms that are not `${...}` parameter expansion and not a
    `{ ...; }` grouping word, including `EVENT_NA{M,}E`, `{1..3}`,
    `{1..5..2}`, `{a..c}`, `{a,{b,c}}`, and `{x,y}`. An unclosed `${` is
    rejected. The scan runs on the original text, the unconditionally
    joined text, and each text with `#` comments blanked. This is a
    regression guard against accidental misuse, not a security boundary.
    """
    hits: list[str] = []
    for view in _ci_guard_views(script):
        for hit in _ci_guarded_form_bans_one(view):
            if hit not in hits:
                hits.append(hit)
    return hits


def _ci_guarded_form_bans_one(script: str) -> list[str]:
    hits: list[str] = []
    if "$'" in script:
        hits.append("$'")
    if '$"' in script:
        hits.append('$"')
    if _ci_has_brace_expansion(script):
        hits.append("brace expansion")
    return hits


def _ci_has_brace_expansion(script: str) -> bool:
    """True when an unquoted `{` is not parameter expansion or grouping."""
    index = 0
    length = len(script)
    state = "bare"
    while index < length:
        ch = script[index]
        if state == "single":
            if ch == "'":
                state = "bare"
            index += 1
            continue
        if state == "double":
            if ch == "\\" and index + 1 < length:
                index += 2
                continue
            if ch == '"':
                state = "bare"
            index += 1
            continue
        if ch == "'":
            state = "single"
            index += 1
            continue
        if ch == '"':
            state = "double"
            index += 1
            continue
        if ch == "\\" and index + 1 < length:
            index += 2
            continue
        if ch == "$" and index + 1 < length and script[index + 1] == "{":
            depth = 1
            index += 2
            while index < length and depth:
                if script[index] == "{":
                    depth += 1
                elif script[index] == "}":
                    depth -= 1
                index += 1
            if depth:
                return True
            continue
        if ch == "{":
            prev = script[index - 1] if index else ""
            nxt = script[index + 1] if index + 1 < length else ""
            grouped = (index == 0 or prev in " \t\n;&|()") and nxt in ("", " ", "\t", "\n")
            if not grouped:
                return True
        index += 1
    return False


def _ci_bare_segments(script: str) -> list[tuple[str, bool]]:
    """Split on command separators outside quotes. '(' and ')' bound a nested command.

    The bool is true when this segment follows `|` or `|&`, so the command
    reads the previous command's stdout. A newline or `(` after that pipe
    keeps the flag when the segment between them is blank. An `&` that is
    part of `>&`, `<&`, `&>`, or `&>>` stays in the segment. A `|` that is
    part of `>|` stays in the segment.
    """
    parts: list[tuple[str, bool]] = []
    buf: list[str] = []
    state = "bare"
    index = 0
    length = len(script)
    after_pipe = False
    while index < length:
        ch = script[index]
        if state == "single":
            buf.append(ch)
            if ch == "'":
                state = "bare"
            index += 1
            continue
        if state == "double":
            buf.append(ch)
            if ch == "\\" and index + 1 < length:
                buf.append(script[index + 1])
                index += 2
                continue
            if ch == '"':
                state = "bare"
            index += 1
            continue
        if ch == "'":
            state = "single"
            buf.append(ch)
            index += 1
            continue
        if ch == '"':
            state = "double"
            buf.append(ch)
            index += 1
            continue
        if ch == "\\" and index + 1 < length:
            buf.append(ch)
            buf.append(script[index + 1])
            index += 2
            continue
        if ch == "|":
            prev = script[index - 1] if index else ""
            if prev == ">":
                buf.append(ch)
                index += 1
                continue
            parts.append(("".join(buf), after_pipe))
            buf = []
            after_pipe = True
            index += 1
            if index < length and script[index] == "&":
                index += 1
            continue
        if ch == "&":
            prev = script[index - 1] if index else ""
            nxt = script[index + 1] if index + 1 < length else ""
            if prev in "<>" or nxt == ">":
                buf.append(ch)
                index += 1
                continue
        if ch in "\n;&()":
            segment = "".join(buf)
            parts.append((segment, after_pipe))
            buf = []
            if after_pipe and ch in "\n(" and segment.strip() == "":
                after_pipe = True
            else:
                after_pipe = False
            index += 1
            continue
        buf.append(ch)
        index += 1
    parts.append(("".join(buf), after_pipe))
    return parts


def _ci_words(segment: str) -> list[str]:
    """Split on whitespace. Adjacent quoted and unquoted pieces are one word.

    `ba'sh'` and `"ba"sh` become `bash`, matching shell quote removal.
    """
    words: list[str] = []
    index = 0
    length = len(segment)
    while index < length:
        while index < length and segment[index] in " \t":
            index += 1
        if index >= length:
            break
        chars: list[str] = []
        while index < length and segment[index] not in " \t":
            if segment[index] in "\"'":
                quote = segment[index]
                index += 1
                while index < length and segment[index] != quote:
                    if segment[index] == "\\" and quote == '"' and index + 1 < length:
                        chars.append(segment[index + 1])
                        index += 2
                        continue
                    chars.append(segment[index])
                    index += 1
                if index < length and segment[index] == quote:
                    index += 1
                continue
            chars.append(segment[index])
            index += 1
        words.append("".join(chars))
    return words


_CI_KEYWORDS = frozenset(
    {
        "if",
        "then",
        "else",
        "elif",
        "do",
        "while",
        "until",
        "for",
        "fi",
        "done",
        "esac",
        "{",
        "!",
        "time",
        "coproc",
        "function",
    }
)


_CI_WRAPPERS = frozenset(
    {"command", "builtin", "exec", "env", "xargs", "nice", "timeout", "sudo"}
)
_CI_NAMEREF = frozenset({"declare", "local", "typeset"})
_CI_OPTION_TAKES_ARG = {
    "env": frozenset({"-u", "--unset", "-C", "--chdir", "-S", "--split-string"}),
    "xargs": frozenset(
        {
            "-I",
            "-i",
            "-n",
            "-P",
            "-L",
            "-s",
            "-a",
            "-d",
            "-E",
            "--delimiter",
            "--max-args",
            "--max-procs",
            "--max-lines",
            "--max-chars",
            "--arg-file",
            "--eof",
            "--replace",
        }
    ),
    "nice": frozenset({"-n", "--adjustment"}),
    "timeout": frozenset({"-k", "--kill-after", "-s", "--signal"}),
    "sudo": frozenset(
        {
            "-u",
            "-g",
            "-p",
            "-C",
            "-D",
            "-h",
            "-T",
            "-R",
            "-r",
            "-t",
            "-U",
            "--user",
            "--group",
            "--prompt",
            "--close-from",
            "--chdir",
            "--host",
            "--chroot",
            "--role",
            "--type",
            "--other-user",
        }
    ),
    "command": frozenset(),
    "builtin": frozenset(),
    "exec": frozenset({"-a"}),
}
_CI_OPTION_BOOLEAN = {
    "env": frozenset(
        {"-i", "--ignore-environment", "-0", "--null", "-v", "--debug", "-", "--help", "--version"}
    ),
    "xargs": frozenset(
        {
            "-0",
            "--null",
            "-r",
            "--no-run-if-empty",
            "-t",
            "--verbose",
            "-p",
            "--interactive",
            "-x",
            "--exit",
            "-o",
            "--open-tty",
        }
    ),
    "nice": frozenset(),
    "timeout": frozenset({"--foreground", "--preserve-status", "-v", "--verbose"}),
    "sudo": frozenset(
        {
            "-A",
            "-b",
            "-E",
            "-e",
            "-H",
            "-K",
            "-k",
            "-l",
            "-n",
            "-P",
            "-S",
            "-V",
            "-v",
            "--askpass",
            "--background",
            "--preserve-env",
            "--edit",
            "--set-home",
            "--remove-timestamp",
            "--reset-timestamp",
            "--list",
            "--non-interactive",
            "--stdin",
            "--version",
            "--validate",
        }
    ),
    "command": frozenset({"-p", "-v", "-V"}),
    "builtin": frozenset(),
    "exec": frozenset({"-c", "-l"}),
}


def _ci_literal_command(word: str) -> bool:
    return not any(ch in word for ch in "$`\\")


def _ci_basename(word: str) -> str:
    return word.rsplit("/", 1)[-1]


def _ci_env_split_option(word: str) -> str | None:
    """Return the attached split string, or '' when the next word is the string.

    None means this word is not an env split flag. Combined `-iS` and an
    abbreviated `--split` / `--split=` count.
    """
    if word.startswith("--"):
        name, eq, value = word[2:].partition("=")
        if name and "split-string".startswith(name):
            return value if eq else ""
        return None
    if not word.startswith("-") or word == "-":
        return None
    body = word[1:]
    cursor = 0
    while cursor < len(body):
        flag = body[cursor]
        if flag == "S":
            return body[cursor + 1 :]
        if flag in "i0v":
            cursor += 1
            continue
        if flag in "uC" and cursor + 1 == len(body):
            return None
        return None
    return None


def _ci_skip_wrapper_options(words: list[str], index: int, wrapper: str) -> int | None:
    """Skip known wrapper options. None means an unknown option: fail closed."""
    takes_arg = _CI_OPTION_TAKES_ARG[wrapper]
    boolean = _CI_OPTION_BOOLEAN[wrapper]
    while index < len(words):
        word = words[index]
        if word == "--":
            return index + 1
        if word == "-":
            # GNU env treats `-` as --ignore-environment. Other wrappers do not.
            if wrapper == "env":
                index += 1
                continue
            return index
        if not word.startswith("-"):
            return index
        if wrapper == "env":
            split = _ci_env_split_option(word)
            if split is not None:
                if split == "" and not word.endswith("=") and "=" not in word:
                    if index + 1 >= len(words):
                        return None
                    index += 2
                else:
                    index += 1
                continue
        if word in takes_arg:
            if index + 1 >= len(words):
                return None
            index += 2
            continue
        if word in boolean:
            index += 1
            continue
        if word.startswith("--"):
            name, eq, _value = word[2:].partition("=")
            long_name = "--" + name
            if eq and long_name in takes_arg:
                index += 1
                continue
            return None
        body = word[1:]
        cursor = 0
        consumed_next = False
        while cursor < len(body):
            flag = "-" + body[cursor]
            if flag in takes_arg:
                attached = body[cursor + 1 :]
                if attached:
                    cursor = len(body)
                else:
                    if cursor + 1 != len(body):
                        return None
                    consumed_next = True
                    cursor += 1
                break
            if flag in boolean:
                cursor += 1
                continue
            return None
        if cursor < len(body) and not consumed_next:
            return None
        index += 2 if consumed_next else 1
        if consumed_next and index > len(words):
            return None
    return index


def _ci_skip_leading_redirects(words: list[str], index: int) -> int:
    """Skip redirection operators and their targets, starting at index."""
    while index < len(words):
        skipped = _ci_skip_redirect(words, index)
        if skipped is None:
            break
        index = skipped
    return index


def _ci_command_index(words: list[str], index: int) -> tuple[int | None, bool]:
    """Command word after keywords, assignments, redirections, and wrappers.

    Leading redirections and their targets are skipped, including when they
    are interleaved with assignments and prefixes such as `time`. The second
    value is true when a wrapper option is unknown. The caller fails closed
    on that case.
    """
    assign = re.compile(rf"{_CI_NAME}=.*")
    while index < len(words):
        index = _ci_skip_leading_redirects(words, index)
        if index >= len(words):
            break
        word = words[index]
        if word not in _CI_KEYWORDS and assign.fullmatch(word) is None:
            break
        index += 1
        if word == "time":
            while index < len(words) and words[index] in ("-p", "--"):
                index += 1
        elif word == "coproc":
            if (
                index + 1 < len(words)
                and words[index + 1] in ("{", "(")
                and assign.fullmatch(words[index]) is None
            ):
                index += 1
        elif word == "function" and index < len(words):
            index += 1
    while index < len(words):
        index = _ci_skip_leading_redirects(words, index)
        if index >= len(words):
            break
        raw = words[index]
        if not _ci_literal_command(raw):
            return index, False
        base = _ci_basename(raw)
        if base not in _CI_WRAPPERS:
            return index, False
        skipped = _ci_skip_wrapper_options(words, index + 1, base)
        if skipped is None:
            return None, True
        index = skipped
        if base == "env":
            while index < len(words) and assign.fullmatch(words[index]):
                index += 1
        elif base == "timeout" and index < len(words) and not words[index].startswith("-"):
            index += 1
    return None, False


def _ci_nameref(words: list[str]) -> bool:
    for word in words:
        if word == "--":
            break
        if word in ("-n", "--nameref"):
            return True
        if word.startswith("-") and not word.startswith("--") and "n" in word[1:]:
            return True
        if not word.startswith("-"):
            break
    return False


_CI_REDIRECT = re.compile(
    r"^(?:[0-9]+)?(?:&>>|&>|>>|>\||>&|<<<|<<-|<<|<&-|<&|<>|<|>|&>)"
)


def _ci_skip_redirect(words: list[str], index: int) -> int | None:
    """If words[index] is a redirection, return the index after it and its target."""
    if index >= len(words):
        return None
    word = words[index]
    match = _CI_REDIRECT.match(word)
    if match is None:
        return None
    if match.end() == len(word):
        return index + 2 if index + 1 < len(words) else index + 1
    return index + 1


def _ci_shell_command_flags(words: list[str]) -> set[str]:
    """`-c` or `-s` anywhere in a shell's arguments.

    A preceding `+` flag, long option, or long-option argument does not hide
    a later `-c`, `--command`, `-s`, or a short flag cluster that contains
    `c` or `s`.
    """
    flags: set[str] = set()
    for word in words:
        if word == "--command" or word.startswith("--command="):
            flags.add("c")
            continue
        if word.startswith("-") and not word.startswith("--") and len(word) > 1:
            if "c" in word[1:]:
                flags.add("c")
            if "s" in word[1:]:
                flags.add("s")
    return flags


def _ci_shell_invocation(words: list[str]) -> tuple[set[str], str | None]:
    """Flags among {c, s}, and the script operand when one is present.

    Flags are collected from every argument. `-o` and `-O`, including a
    combined short flag that contains either, consume the option name.
    A `+` flag is an option, not a script operand. A long option consumes
    the following word when that word is not itself an option. Redirections
    and their targets are skipped. `<<<` and other redirections are not a
    script operand.
    """
    flags = _ci_shell_command_flags(words)
    index = 0
    while index < len(words):
        skipped = _ci_skip_redirect(words, index)
        if skipped is not None:
            index = skipped
            continue
        word = words[index]
        if word == "--":
            index += 1
            break
        if word.startswith("+") and word != "+":
            index += 1
            continue
        if word.startswith("--"):
            index += 1
            if (
                index < len(words)
                and not words[index].startswith("-")
                and not words[index].startswith("+")
                and _ci_skip_redirect(words, index) is None
            ):
                index += 1
            continue
        if word.startswith("-") and word != "-":
            body = word[1:]
            option_at = max(body.rfind("o"), body.rfind("O"))
            index += 1
            if option_at >= 0 and body[option_at + 1 :] == "":
                redirect = _ci_skip_redirect(words, index)
                if redirect is not None:
                    index = redirect
                elif index < len(words):
                    index += 1
            continue
        break
    while index < len(words):
        skipped = _ci_skip_redirect(words, index)
        if skipped is None:
            break
        index = skipped
    operand = None
    if index < len(words):
        word = words[index]
        if not word.startswith("<") and not word.startswith("+"):
            operand = word
    return flags, operand


def ci_reparse_bans(script: str) -> list[str]:
    """Ban re-parse and nameref forms in a ci.yml run script.

    A command word is the first word after assignments, shell keywords,
    leading redirections and their targets, and the wrappers `command`,
    `builtin`, `exec`, `env`, `xargs`, `nice`, `timeout`, and `sudo` (their
    options, `env` assignments, and `timeout`'s duration are skipped).
    Redirections may be interleaved with assignments and those keywords,
    including `time`. The skipped keywords include `time`, `time -p`,
    `time --`, `!`, `coproc`, and `function`. After `coproc`, a name is
    skipped only when the next word is `{` or `(`. After `function`, the
    function name is skipped. An unknown wrapper option fails closed. The
    word's basename is what is matched. A single-level backtick
    substitution, and a `$(...)` substitution whose parentheses balance,
    is scanned as its own command text, including inside double quotes.
    A substitution inside single quotes is not scanned. Nested backtick
    substitutions are not scanned. A `case` inside `$(...)` ends at the
    first `)`. Nested substitutions and compound commands (`case`, `if`,
    loops, `{ }`) inside a substitution are out of scope.

    Tested failing spellings:
    - a command word that is not literal (`$`, backtick, or backslash),
      including `"$SHELL"` and `b\\ash`, and `ba\\` newline `sh -c true`
    - a leading redirection before `bash -c` or `eval`, including
      `2>/dev/null bash -c true`, `> /dev/null bash -c true`,
      `>/dev/null bash -c true`, `&>/dev/null bash -c true`,
      `2>&1 bash -c true`, `</dev/null bash -c true`,
      `<<< hi bash -c true`, `FOO=1 2>/dev/null bash -c true`,
      `time 2>/dev/null bash -c true`, `2>/dev/null eval true`, and
      `2>/dev/null bash -lc true`
    - a backtick or quoted `$(...)` substitution whose body is `bash -c`,
      including `` echo `bash -c true` ``, `` x=`bash -c true` ``,
      `` x="`bash -c true`" ``, `"$(bash -c true)"`, and
      `echo "$(bash -c true)"`
    - `eval`
    - `bash`, `sh`, `dash`, or `zsh` with `-c`, `--command`, or a combined
      short flag that contains `c` anywhere in that shell's arguments,
      including after a `+` flag, a long option, or a long-option argument
    - those shells with `-s` anywhere in the arguments
    - those shells with no script operand when the segment follows `|` or
      `|&`, including across a newline or `(`, or the segment contains `<<<`
      (`env | bash`, `bash <<< text`). Redirections are not a script operand.
    - the text `${!`
    - `declare`, `local`, or `typeset` with `-n` or `--nameref`
    - an unknown wrapper option

    `bash scripts/ci/...` with a script operand and no `-c` or `-s` is not
    banned.

    Quote removal joins `ba'sh'` into `bash` before the basename match.
    `<(...)` is a process substitution and is banned. `env -S`, `env -iS`,
    `env --split-string`, and `env --split=` re-parse the split string.
    The scan runs on the original text, the unconditionally joined text,
    and each text with `#` comments blanked. This check is a regression
    guard against accidental misuse. It is not a security boundary: anyone
    who can edit `ci.yml` can edit the guard. Deliberate obfuscation beyond
    the tested forms is out of scope.
    """
    hits: list[str] = []
    for view in _ci_guard_views(script):
        for hit in _ci_reparse_bans_one(view):
            if hit not in hits:
                hits.append(hit)
    return hits


def _ci_substitution_bodies(script: str) -> list[str]:
    """Bodies of backtick and `$(...)` substitutions outside single quotes.

    Double quotes do not hide either form. `$((` is arithmetic and is not a
    command substitution. Single quotes keep the text literal.
    """
    bodies: list[str] = []
    index = 0
    length = len(script)
    state = "bare"
    while index < length:
        char = script[index]
        if state == "single":
            if char == "'":
                state = "bare"
            index += 1
            continue
        if char == "\\" and index + 1 < length:
            index += 2
            continue
        if state == "bare" and char == "'":
            state = "single"
            index += 1
            continue
        if char == '"':
            state = "double" if state == "bare" else "bare"
            index += 1
            continue
        if char == "`":
            end = index + 1
            while end < length and script[end] != "`":
                if script[end] == "\\" and end + 1 < length:
                    end += 2
                    continue
                end += 1
            bodies.append(script[index + 1 : end])
            index = end + 1 if end < length else end
            continue
        if (
            char == "$"
            and index + 1 < length
            and script[index + 1] == "("
            and not (index + 2 < length and script[index + 2] == "(")
        ):
            end = index + 2
            depth = 1
            inner = "bare"
            while end < length and depth:
                current = script[end]
                if inner == "single":
                    if current == "'":
                        inner = "bare"
                    end += 1
                    continue
                if current == "\\" and end + 1 < length:
                    end += 2
                    continue
                if inner == "bare" and current == "'":
                    inner = "single"
                    end += 1
                    continue
                if current == '"':
                    inner = "double" if inner == "bare" else "bare"
                    end += 1
                    continue
                if inner == "bare" and current == "(":
                    depth += 1
                elif inner == "bare" and current == ")":
                    depth -= 1
                    if depth == 0:
                        break
                end += 1
            bodies.append(script[index + 2 : end])
            index = end + 1 if end < length else end
            continue
        index += 1
    return bodies


def _ci_reparse_bans_one(script: str) -> list[str]:
    hits: list[str] = []
    if "${!" in script:
        hits.append("${!")
    if "<(" in script:
        hits.append("<(")
    hits.extend(_ci_env_split_bans(script))
    for body in _ci_substitution_bodies(script):
        for hit in _ci_reparse_bans_one(body):
            if hit not in hits:
                hits.append(hit)
    for segment, after_pipe in _ci_bare_segments(script):
        words = _ci_words(segment)
        command_at, unknown_option = _ci_command_index(words, 0)
        if unknown_option:
            hits.append("wrapper option")
            continue
        if command_at is None:
            continue
        raw = words[command_at]
        if not _ci_literal_command(raw):
            hits.append("non-literal")
            continue
        base = _ci_basename(raw)
        if base in _CI_NAMEREF and _ci_nameref(words[command_at + 1 :]):
            hits.append(f"{base} -n")
            continue
        if base == "eval":
            hits.append("eval")
            continue
        if base not in _CI_SHELLS:
            continue
        flags, operand = _ci_shell_invocation(words[command_at + 1 :])
        here = "<<<" in segment
        if "c" in flags or "s" in flags or ((after_pipe or here) and operand is None):
            hits.append(base)
    return hits


def _ci_env_split_bans(script: str) -> list[str]:
    """Re-parse the command string passed to an env split flag.

    `-S`, `-iS`, `--split-string`, and an abbreviation such as `--split=`
    all count.
    """
    hits: list[str] = []
    for segment, _after_pipe in _ci_bare_segments(script):
        words = _ci_words(segment)
        for index, raw in enumerate(words):
            if _ci_basename(raw) != "env":
                continue
            cursor = index + 1
            while cursor < len(words):
                word = words[cursor]
                split = _ci_env_split_option(word)
                if split is None:
                    cursor += 1
                    continue
                if split == "" and "=" not in word:
                    if cursor + 1 >= len(words):
                        break
                    split = words[cursor + 1]
                    cursor += 2
                else:
                    cursor += 1
                if not split:
                    continue
                hits.append("env -S")
                hits.extend(ci_reparse_bans(split))
            break
    return hits


def assert_ci_run_blocks_have_no_expressions(text: str) -> None:
    """Regression guard for ci.yml run, shell, and with.script text.

    This is a regression guard against accidental misuse. It is not a
    security boundary: anyone who can edit `ci.yml` can edit the guard.
    Deliberate obfuscation beyond the tested forms is out of scope.
    Every backslash-newline is joined, independent of quote state. The
    expression, re-parse, form-ban, and watched-name scans run on the
    original text and on the joined text. Each of those texts is also
    scanned with `#` comments blanked, so an apostrophe in a comment
    cannot disable quote removal or command splitting.
    """
    hits = ci_run_expression_hits(text)
    if hits:
        raise AssertionError("ci.yml run: contains ${{ }}: " + "; ".join(hits))
    count = text.count("${{")
    if count != _CI_EXPRESSION_COUNT:
        raise AssertionError(
            f"ci.yml ${{{{ count: {count}, expected {_CI_EXPRESSION_COUNT}"
        )
    for line in _CI_RUN_ENV:
        if line not in text:
            raise AssertionError(f"missing env binding {line}")
    doc = _ci_load(text)
    watched = _ci_expression_env_names(doc)
    for where, body in _ci_executed_texts(doc):
        banned = ci_reparse_bans(body)
        if banned:
            raise AssertionError(f"{where} re-parses a script: {', '.join(banned)}")
        forms = ci_guarded_form_bans(body)
        if forms:
            raise AssertionError(f"{where} uses a banned form: {', '.join(forms)}")
        bare = ci_watched_use_violations(body, watched)
        if bare:
            raise AssertionError(f"{where} expands a watched name: {', '.join(bare)}")
    assert_ci_crate_select_status(text)


_CI_CRATE_SELECT = re.compile(
    r"(?m)^([ \t]*)([A-Za-z_][A-Za-z0-9_]*)=0\n"
    r"\1bash scripts/ci/crate_is_selected\.sh ([A-Za-z0-9_-]+) \|\| \2=\$\?\n"
    r"\1if \[ \"\$\2\" -eq 0 \]; then\n"
    r"(?:.*\n)*?"
    r"\1elif \[ \"\$\2\" -eq 1 \]; then\n"
    r"(?:.*\n)*?"
    r"\1else\n"
    r"\1  echo \"crate_is_selected\.sh failed: \$\2\" >&2\n"
    r"\1  exit \"\$\2\"\n"
    r"\1fi\n"
)


def assert_ci_crate_select_status(text: str) -> None:
    """crate_is_selected.sh: 0 runs, 1 skips, any other status fails the step.

    Each call is `var=0`, then `bash scripts/ci/crate_is_selected.sh CRATE || var=$?`,
    then `if [ "$var" -eq 0 ]`, `elif [ "$var" -eq 1 ]`, and `else` exits `$var`.
    `if bash scripts/ci/crate_is_selected.sh` is rejected: under `if`, every
    non-zero status, including a missing helper, takes the not-selected branch.
    """
    doc = _ci_load(text)
    calls = 0
    matched = 0
    for where, body in _ci_run_scripts(doc):
        joined = _ci_join_continuations(body)
        for view in (body, joined):
            if "if bash scripts/ci/crate_is_selected.sh" in view:
                raise AssertionError(
                    f"{where} treats every non-zero crate_is_selected status as not selected"
                )
        body = joined
        found = len(re.findall(r"bash scripts/ci/crate_is_selected\.sh ", body))
        forms = len(_CI_CRATE_SELECT.findall(body))
        if found != forms:
            raise AssertionError(
                f"{where} crate_is_selected calls {found}, status branches {forms}"
            )
        calls += found
        matched += forms
    if calls != 5 or matched != 5:
        raise AssertionError(f"crate_is_selected calls: {calls}, expected 5")



def assert_ui_trace_names_release_build(ui_text: str, release_text: str) -> None:
    """The ui trace must not call workspace tests the only build of astraweave-ui.

    release.yml names `-p astraweave-ui` in the release build. The claim is
    only a contradiction while that package flag is still there.
    """
    if _CI_RELEASE_UI_PACKAGE not in release_text:
        return
    if _CI_ONLY_WORKSPACE_CLAIM in ui_text:
        raise AssertionError(
            "ui.md says the crate is built only through the workspace test runs "
            "while release.yml names -p astraweave-ui"
        )


class WorkflowPolicyTest(unittest.TestCase):
    def test_pr_workflows_cancel_only_pull_requests(self) -> None:
        offenders = []
        for name, text in workflow_texts().items():
            if not has_pull_request(text):
                continue
            if CONCURRENCY_GROUP not in text or CONCURRENCY_CANCEL not in text:
                offenders.append(name)
            if "cancel-in-progress: true" in text:
                offenders.append(f"{name}:cancel-true")
        self.assertEqual(offenders, [])

    def test_every_job_has_a_timeout(self) -> None:
        missing = {
            name: jobs
            for name, text in workflow_texts().items()
            if (jobs := jobs_missing_timeout(text))
        }
        self.assertEqual(missing, {})

    def test_determinism_replay_is_not_path_filtered(self) -> None:
        text = (WORKFLOWS / "determinism-replay.yml").read_text(encoding="utf-8")
        self.assertNotIn("paths-ignore", text)
        self.assertNotIn("paths:", text)
        self.assertIn("ubuntu-latest", text)
        self.assertIn("windows-latest", text)
        self.assertIn("macos-latest", text)
        self.assertNotIn("cargo nextest", text)
        self.assertIn("no-retry", text)
        self.assertEqual(text.count("Fetch Aravath nature models"), 2)
        self.assertIn('CARGO_PROFILE_TEST_DEBUG: "0"', text)
        self.assertIn("cargo test -p astraweave-core --test replay_hash", text)
        self.assertIn('echo "RUSTFLAGS=-C target-cpu=x86-64" >> "$GITHUB_ENV"', text)

    def test_benchmarks_do_not_run_on_every_pull_request(self) -> None:
        text = (WORKFLOWS / "benchmark.yml").read_text(encoding="utf-8")
        self.assertIn("types: [labeled]", text)
        self.assertIn("run-benchmarks", text)
        self.assertIn('branches: ["main", "develop"]', text)
        self.assertIn("workflow_dispatch:", text)
        # Push already runs the shards. The 05:17 cron was a second run.
        self.assertNotIn("schedule:", text)
        self.assertNotIn("17 5 * * *", text)
        self.assertNotIn("pull_request:\n    branches:", text)

    def test_duplicate_workflows_are_gone(self) -> None:
        self.assertFalse((WORKFLOWS / "rust-cache-optimized.yml").exists())
        self.assertFalse((WORKFLOWS / "clippy-unwrap-prevention.yml").exists())

    def test_heavy_tier_is_not_on_pull_request(self) -> None:
        nightly_only = [
            "sanitizers.yml",
            "coverage.yml",
            "codeql-analysis.yml",
            "integration-tests.yml",
            "sdk-ci.yml",
            "pbr-pipeline-ci.yml",
            "editor-ci.yml",
            "aw-editor-tests.yml",
            "allocation-measurement.yml",
        ]
        for name in nightly_only:
            text = (WORKFLOWS / name).read_text(encoding="utf-8")
            self.assertFalse(has_pull_request(text), name)

    def test_ci_gate_is_required_before_heavy_jobs(self) -> None:
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        self.assertIn("name: Gate (fmt, clippy, check)", text)
        self.assertIn("needs: [changes, gate]", text)
        script = (ROOT / "scripts" / "ci" / "run-tests.sh").read_text(encoding="utf-8")
        self.assertIn("--partition", script)
        self.assertIn("cargo nextest run", script)
        self.assertIn("cargo nextest archive", script)
        nextest = (ROOT / ".config" / "nextest.toml").read_text(encoding="utf-8")
        self.assertIn("retries = 0", nextest)
        self.assertIn("[profile.ci-pr]", nextest)
        self.assertIn("[profile.ci-pr-archive]", nextest)
        self.assertIn("[profile.ci-pr-linux-archive]", nextest)
        self.assertIn("default-filter", nextest)
        self.assertIn("family1_client_binary", text)
        self.assertIn("ci-pr-archive", text)
        self.assertIn("ci-pr-linux-archive", text)
        self.assertIn("timeout-minutes: 75", text)
        self.assertIn("Test (windows, build archive)", text)
        self.assertIn("Test (ubuntu, build archive)", text)
        self.assertIn("needs: [changes, gate, test-windows-build]", text)
        self.assertIn("needs: [changes, gate, test-linux-build]", text)
        # Nav stress ceilings run with the PR partitions. An unset
        # AW_PERF_ASSERTS skips them, which drops the old wall-clock gate.
        linux_job = text.split("\n  test-linux:\n", 1)[1].split("\n  test-windows-build:\n", 1)[0]
        windows_job = text.split("\n  test-windows:\n", 1)[1].split("\n  msrv:\n", 1)[0]
        self.assertIn("github.event_name == 'pull_request'", linux_job)
        self.assertIn("github.event_name == 'pull_request'", windows_job)
        self.assertIn('AW_PERF_ASSERTS: "1"', linux_job)
        self.assertIn('AW_PERF_ASSERTS: "1"', windows_job)
        linux = nextest.split("[profile.ci-pr-linux-archive]", 1)[1].split("\n[", 1)[0]
        self.assertNotIn("test_renderer_bake_environment_wave16", linux)
        self.assertNotIn("gpu_containment_invariant_120_frames", linux)
        self.assertNotIn("gpu_settling_envelope_300_frames", linux)
        for line in (ROOT / "scripts" / "ci" / "linux_archive_skips.txt").read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            _kind, package, binary = stripped.split(" ", 2)
            self.assertIn(f"package(={package})", linux)
            self.assertIn(f"binary(={binary})", linux)

    def test_deferred_pr_filter_matches_the_list_and_skips_replay(self) -> None:
        listed = []
        for line in (ROOT / "scripts" / "ci" / "deferred_pr_tests.txt").read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            package, binary, test = stripped.split(" ", 2)
            listed.append((package, binary, test))
        self.assertGreaterEqual(len(listed), 1)
        profile = (ROOT / ".config" / "nextest.toml").read_text(encoding="utf-8")
        for package, binary, test in listed:
            self.assertIn(f"package(={package})", profile)
            self.assertIn(f"binary(={binary})", profile)
            self.assertIn(f"test(={test})", profile)
            if binary == package:
                self.fail(f"lib binary should be the underscore target name, got {binary}")
        for replay in (
            "planner_pure",
            "perception_world",
            "gameplay_rng",
            "replay_hash",
            "gameplay_qa_aravath_slice",
        ):
            self.assertNotIn(replay, profile)
            self.assertNotIn(replay, (ROOT / "scripts" / "ci" / "deferred_pr_tests.txt").read_text(encoding="utf-8"))

    def test_aravath_supply_chain_uses_prebuilt_tools(self) -> None:
        text = (WORKFLOWS / "aravath-windows.yml").read_text(encoding="utf-8")
        self.assertNotIn("cargo install cargo-audit", text)
        self.assertNotIn("cargo install cargo-deny", text)
        self.assertNotIn("cargo install cargo-cyclonedx", text)
        script = (ROOT / ".github" / "scripts" / "install-prebuilt-cargo-tool.sh").read_text(encoding="utf-8")
        for tool in ("cargo-audit", "cargo-deny", "cargo-cyclonedx"):
            self.assertIn(f"install-prebuilt-cargo-tool.sh {tool}", text)
            self.assertIn(f"  {tool})", script)
        self.assertIn("cargo audit", text)
        self.assertIn("cargo deny check", text)
        self.assertIn("cargo cyclonedx", text)
        # Versions stay the ones the job used to cargo-install.
        self.assertIn("0.22.2", script)
        self.assertIn("0.20.2", script)
        self.assertIn("0.5.9", script)
        self.assertIn("9bd3e599314f50810c9d98b8b68a617ff9d3cc20873968d90b29d121f6b226ff", script)
        self.assertIn('"$tool" cyclonedx --version', script)

    def _assert_sccache_sites(
        self, name: str, text: str, *, violations_required: bool
    ) -> None:
        expected = None
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("# sites:"):
                expected = int(stripped.split(":", 1)[1].strip())
                break
            if stripped == "" or stripped.startswith("#"):
                continue
            break
        sites: list[str] = []
        violations = sccache_pin_violations(text, path=name, sites=sites)
        if any(
            item.endswith("empty document") or "YAML parse error" in item
            for item in violations
        ):
            return
        if violations_required:
            self.assertTrue(violations, name)
        else:
            self.assertEqual(violations, [], name)
        if expected is not None:
            self.assertEqual(len(sites), expected, name)

    def test_sccache_action_pins_binary_version(self) -> None:
        self.assertEqual(repo_sccache_pin_violations(ROOT), [])
        self.assertEqual(
            len(repo_sccache_action_sites(ROOT)), EXPECTED_SCCACHE_ACTION_STEPS
        )

        fixture_root = ROOT / "scripts" / "ci" / "testdata" / "sccache_policy"
        snapshot = json.loads((fixture_root / "violations.json").read_text(encoding="utf-8"))
        for kind, required in (("pass", False), ("fail", True)):
            for path in sorted((fixture_root / kind).glob("*.yml")):
                text = path.read_text(encoding="utf-8")
                violations = sccache_pin_violations(text, path=path.name)
                self.assertEqual(violations, snapshot[f"{kind}/{path.name}"], path.name)
                self._assert_sccache_sites(path.name, text, violations_required=required)

        action = (
            ROOT / ".github" / "actions" / "rust-ci-setup" / "action.yml"
        ).read_text(encoding="utf-8")
        without_version = action.replace('        version: "v0.19.0"\n', "\n", 1)
        self.assertTrue(sccache_pin_violations(without_version, path="action.yml"))
        wrong = action.replace(
            'version: "v0.19.0"', 'version: "v0.20.0"', 1
        )
        self.assertTrue(sccache_pin_violations(wrong, path="action.yml"))

        self.assertEqual(
            sccache_pin_violations("", path="empty.yml"),
            ["empty.yml: empty document"],
        )
        self.assertEqual(
            sccache_pin_violations("null\n", path="null.yml"),
            ["null.yml: empty document"],
        )
        sccache_mutation_checks()

    def test_sccache_pin_scan_reads_workflows_under_root(self) -> None:
        unpinned = (
            "name: unpinned\n"
            "on: workflow_dispatch\n"
            "jobs:\n"
            "  check:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: mozilla-actions/sccache-action@v0.0.11\n"
        )
        composite = (
            "name: custom\n"
            "runs:\n"
            "  using: composite\n"
            "  steps:\n"
            "    - uses: mozilla-actions/sccache-action@v0.0.11\n"
        )
        local_caller = (
            "name: local\n"
            "on: workflow_dispatch\n"
            "jobs:\n"
            "  call:\n"
            "    uses: ./custom/called.yml\n"
            "  tools:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: ./custom/tools\n"
        )
        missing = (
            "name: missing\n"
            "on: workflow_dispatch\n"
            "jobs:\n"
            "  check:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: ./custom/missing-action\n"
        )
        scripted = (
            "name: scripted\n"
            "on: workflow_dispatch\n"
            "jobs:\n"
            "  check:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - run: echo ok && bash get.sh && bash tools/missing.sh && bash tools/get-sccache.sh && bash tools/get-sccache.sh && bash tools/get.ps1\n"
        )
        called = (
            "name: called\n"
            "on: workflow_dispatch\n"
            "jobs:\n"
            "  bad:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - uses: mozilla-actions/sccache-action@v0.0.11\n"
            "      - uses: ./custom/cycle-b.yml\n"
        )
        cycle_b = (
            "name: cycle\n"
            "on: workflow_dispatch\n"
            "jobs:\n"
            "  back:\n"
            "    uses: ./custom/called.yml\n"
        )
        with tempfile.TemporaryDirectory(prefix="sccache-policy-") as raw:
            root = Path(raw)
            workflows = root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            (workflows / "00-broken.yml").write_text(":\n  - [\n", encoding="utf-8")
            (workflows / "10-unpinned.yml").write_text(unpinned, encoding="utf-8")
            (workflows / "20-unpinned.yaml").write_text(unpinned, encoding="utf-8")
            (workflows / "30-local.yml").write_text(local_caller, encoding="utf-8")
            (workflows / "40-missing.yml").write_text(missing, encoding="utf-8")
            (workflows / "50-script.yml").write_text(scripted, encoding="utf-8")
            (workflows / "60-ps1.yml").write_text(
                "name: ps1\n"
                "on: workflow_dispatch\n"
                "jobs:\n"
                "  check:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: pwsh tools/get.ps1\n",
                encoding="utf-8",
            )
            (workflows / "70-dot.yml").write_text(
                "name: dot\n"
                "on: workflow_dispatch\n"
                "jobs:\n"
                "  check:\n"
                "    runs-on: ubuntu-latest\n"
                "    steps:\n"
                "      - run: bash .get-sccache.sh\n",
                encoding="utf-8",
            )
            custom = root / "custom"
            custom.mkdir()
            (custom / "called.yml").write_text(called, encoding="utf-8")
            (custom / "cycle-b.yml").write_text(cycle_b, encoding="utf-8")
            action = root / "custom" / "tools" / "action.yaml"
            action.parent.mkdir(parents=True)
            action.write_text(composite, encoding="utf-8")
            later = root / "custom" / "zz-later" / "action.yaml"
            later.parent.mkdir(parents=True)
            later.write_text(composite, encoding="utf-8")
            script = root / "tools" / "get-sccache.sh"
            script.parent.mkdir(parents=True)
            script.write_text("cargo install sccache\n", encoding="utf-8")
            (root / "tools" / "get.ps1").write_text(
                "cargo install sccache\n", encoding="utf-8"
            )
            (root / ".get-sccache.sh").write_text(
                "cargo install sccache\n", encoding="utf-8"
            )

            found_paths = github_policy_yaml_paths(root)
            self.assertTrue(all(isinstance(path, Path) for path in found_paths))
            names = [path.relative_to(root).as_posix() for path in found_paths]
            self.assertEqual(
                names,
                [
                    ".github/workflows/00-broken.yml",
                    ".github/workflows/10-unpinned.yml",
                    ".github/workflows/20-unpinned.yaml",
                    ".github/workflows/30-local.yml",
                    ".github/workflows/40-missing.yml",
                    ".github/workflows/50-script.yml",
                    ".github/workflows/60-ps1.yml",
                    ".github/workflows/70-dot.yml",
                    "custom/tools/action.yaml",
                    "custom/zz-later/action.yaml",
                ],
            )
            violations = repo_sccache_pin_violations(root)
            self.assertTrue(
                any(
                    "00-broken.yml" in item and "YAML parse error" in item
                    for item in violations
                )
            )
            for rel in (
                ".github/workflows/10-unpinned.yml",
                ".github/workflows/20-unpinned.yaml",
                ".github/workflows/40-missing.yml",
                "custom/called.yml",
                "custom/tools/action.yaml",
                "custom/zz-later/action.yaml",
                "tools/get-sccache.sh",
                "tools/get.ps1",
                ".get-sccache.sh",
            ):
                self.assertTrue(
                    any(rel in item for item in violations), rel
                )
            self.assertEqual(
                repo_sccache_action_sites(root),
                [
                    ".github/workflows/10-unpinned.yml: jobs.check.steps[0]",
                    ".github/workflows/20-unpinned.yaml: jobs.check.steps[0]",
                    "custom/called.yml: jobs.bad.steps[0]",
                    "custom/tools/action.yaml: runs.steps[0]",
                    "custom/zz-later/action.yaml: runs.steps[0]",
                ],
            )

    def test_sccache_pull_requests_are_read_only(self) -> None:
        action = (ROOT / ".github" / "actions" / "rust-ci-setup" / "action.yml").read_text(encoding="utf-8")
        self.assertIn("CARGO_INCREMENTAL=0", action)
        self.assertIn("SCCACHE_GHA_RW_MODE=READ_ONLY", action)
        self.assertIn("SCCACHE_GHA_RW_MODE=READ_WRITE", action)
        self.assertIn("refs/heads/main", action)
        # RUSTFLAGS replaces every rustflags entry. The pin is in cargo config.
        self.assertNotIn("RUSTFLAGS=", action)
        config = (ROOT / ".cargo" / "config.toml").read_text(encoding="utf-8")
        self.assertIn("[target.x86_64-unknown-linux-gnu]", config)
        self.assertIn('"-C", "target-cpu=x86-64"', config)
        self.assertIn("[target.x86_64-pc-windows-msvc]", config)
        self.assertIn("link-args=/STACK:16777216", config)
        self.assertIn("[target.x86_64-pc-windows-gnu]", config)
        self.assertIn("link-args=-Wl,--stack,16777216", config)
        replay = (WORKFLOWS / "determinism-replay.yml").read_text(encoding="utf-8")
        self.assertIn('echo "RUSTFLAGS=-C target-cpu=x86-64" >> "$GITHUB_ENV"', replay)
        self.assertIn("target-cpu=native is forbidden", replay)
        aravath = (WORKFLOWS / "aravath-determinism.yml").read_text(encoding="utf-8")
        self.assertIn("-C target-feature=-fma", aravath)

    def _linux_apt_script(self) -> str:
        action_path = ROOT / ".github" / "actions" / "rust-ci-setup" / "action.yml"
        text = action_path.read_text(encoding="utf-8")
        linux = text.split("name: Install system dependencies (Linux)", 1)[1]
        linux = linux.split("name: Install system dependencies (macOS)", 1)[0]
        self.assertNotIn("${{", linux)
        self.assertIn("[ ! -s ", linux)
        self.assertIn("/etc/apt/sources.list.d/ubuntu.sources", linux)
        self.assertIn("actions/runner-images#15501", linux)
        self.assertIn("https://archive.ubuntu.com/ubuntu/", linux)
        self.assertIn("Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg", linux)
        self.assertIn(
            'keyring="${UBUNTU_KEYRING_PATH:-/usr/share/keyrings/ubuntu-archive-keyring.gpg}"',
            linux,
        )
        self.assertIn("^[a-z0-9-]+$", linux)
        run = linux.split("run: |", 1)[1]
        lines: list[str] = []
        for line in run.splitlines()[1:]:
            if line.startswith("    - ") or (line and not line.startswith(" ")):
                break
            if line.startswith("        "):
                lines.append(line[8:])
            else:
                lines.append("")
        script = "\n".join(lines)
        if not script.endswith("\n"):
            script += "\n"
        marker = "sudo apt-get update -q\n"
        self.assertIn(marker, script)
        guard, _, install = script.partition(marker)
        self.assertIn("sudo apt-get install -y -q", install)
        self.assertNotIn("${{", guard)
        return guard

    def _guard_tool_path(self, root: Path, lsb_release: str | None) -> str:
        bindir = root / "bin"
        bindir.mkdir()
        for name in ("sed", "mktemp", "cp", "rm", "dirname", "chmod", "bash"):
            source = shutil.which(name)
            self.assertIsNotNone(source, name)
            os.symlink(source, bindir / name)
        if lsb_release is not None:
            tool = bindir / "lsb_release"
            tool.write_text(lsb_release, encoding="utf-8")
            tool.chmod(0o755)
        return str(bindir)

    def _run_ubuntu_sources_guard(
        self,
        root: Path,
        *,
        os_release: str | None,
        lsb_release: str | None,
        sources_text: str | None,
        keyring: bool = True,
    ) -> subprocess.CompletedProcess[str]:
        root.mkdir(parents=True, exist_ok=True)
        sources = root / "ubuntu.sources"
        if sources_text is not None:
            sources.write_text(sources_text, encoding="utf-8")
        os_path = root / "os-release"
        if os_release is not None:
            os_path.write_text(os_release, encoding="utf-8")
        keyring_path = root / "ubuntu-archive-keyring.gpg"
        if keyring:
            keyring_path.write_bytes(b"test-keyring")
        script = root / "guard.sh"
        script.write_text(self._linux_apt_script(), encoding="utf-8")
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        env = os.environ.copy()
        env["PATH"] = self._guard_tool_path(root, lsb_release)
        empty_apt = root / "empty-apt"
        empty_apt.mkdir()
        env["APT_ROOT"] = str(empty_apt)
        env["AW_DISABLE_MICROSOFT_APT_SCRIPT"] = str(
            ROOT / "scripts" / "ci" / "disable-microsoft-apt-source.sh"
        )
        env["UBUNTU_SOURCES_PATH"] = str(sources)
        env["UBUNTU_KEYRING_PATH"] = str(keyring_path)
        if os_release is None:
            env["OS_RELEASE_PATH"] = str(root / "missing-os-release")
        else:
            env["OS_RELEASE_PATH"] = str(os_path)
        return subprocess.run(
            [bash, "-euo", "pipefail", str(script)],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_rust_ci_setup_rewrites_empty_ubuntu_sources(self) -> None:
        deb822 = (
            "Types: deb\n"
            "URIs: https://archive.ubuntu.com/ubuntu/\n"
            "Suites: {code} {code}-updates {code}-backports {code}-security\n"
            "Components: main restricted universe multiverse\n"
            "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
        )
        poison = "#!/bin/sh\nprintf '%s\\n' poison\n"
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            rewritten = self._run_ubuntu_sources_guard(
                root / "empty",
                os_release='VERSION_CODENAME="resolute"\n',
                lsb_release=poison,
                sources_text="",
            )
            self.assertEqual(rewritten.returncode, 0, rewritten.stderr)
            self.assertIn("actions/runner-images#15501", rewritten.stdout)
            self.assertIn("Remove this guard once that issue closes.", rewritten.stdout)
            self.assertEqual(
                (root / "empty" / "ubuntu.sources").read_text(encoding="utf-8"),
                deb822.format(code="resolute"),
            )

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            missing = self._run_ubuntu_sources_guard(
                root / "missing",
                os_release="VERSION_ID=26.04\nVERSION_CODENAME=noble\n",
                lsb_release=poison,
                sources_text=None,
            )
            self.assertEqual(missing.returncode, 0, missing.stderr)
            written = root / "missing" / "ubuntu.sources"
            self.assertEqual(written.read_text(encoding="utf-8"), deb822.format(code="noble"))
            self.assertEqual(written.stat().st_mode & 0o777, 0o644)

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            kept = self._run_ubuntu_sources_guard(
                root / "kept",
                os_release="VERSION_CODENAME=resolute\n",
                lsb_release=poison,
                sources_text="Types: deb\nURIs: http://keep.example/ubuntu/\n",
            )
            self.assertEqual(kept.returncode, 0, kept.stderr)
            self.assertNotIn("::warning::", kept.stdout)
            self.assertEqual(
                (root / "kept" / "ubuntu.sources").read_text(encoding="utf-8"),
                "Types: deb\nURIs: http://keep.example/ubuntu/\n",
            )

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            fallback = self._run_ubuntu_sources_guard(
                root / "fallback",
                os_release="VERSION_ID=24.04\n",
                lsb_release="#!/bin/sh\nprintf '%s\\n' jammy\n",
                sources_text="",
            )
            self.assertEqual(fallback.returncode, 0, fallback.stderr)
            self.assertEqual(
                (root / "fallback" / "ubuntu.sources").read_text(encoding="utf-8"),
                deb822.format(code="jammy"),
            )

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            quoted = self._run_ubuntu_sources_guard(
                root / "quoted",
                os_release="VERSION_CODENAME='resolute'\n",
                lsb_release=None,
                sources_text=None,
            )
            self.assertEqual(quoted.returncode, 0, quoted.stderr)
            self.assertIn("Suites: resolute resolute-updates", (root / "quoted" / "ubuntu.sources").read_text(encoding="utf-8"))

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            missing_keyring = self._run_ubuntu_sources_guard(
                root / "no-keyring",
                os_release="VERSION_CODENAME=noble\n",
                lsb_release=None,
                sources_text="",
                keyring=False,
            )
            self.assertNotEqual(missing_keyring.returncode, 0)
            self.assertIn("not readable", missing_keyring.stderr)
            self.assertIn("/usr/share/keyrings/ubuntu-archive-keyring.gpg", missing_keyring.stderr)
            self.assertEqual((root / "no-keyring" / "ubuntu.sources").read_text(encoding="utf-8"), "")
            self.assertNotIn("::warning::", missing_keyring.stdout)

        for label, os_release, lsb in (
            ("empty-name", "VERSION_CODENAME=\n", None),
            ("upper", "VERSION_CODENAME=Resolute\n", None),
            ("inject", "VERSION_CODENAME=resolute;rm\n", None),
            ("slash", "VERSION_CODENAME=../etc\n", None),
            ("space", "VERSION_CODENAME=noble security\n", None),
            ("lsb-upper", "VERSION_ID=26.04\n", "#!/bin/sh\nprintf '%s\\n' NOBLE\n"),
            ("lsb-missing", None, None),
        ):
            with tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                failed = self._run_ubuntu_sources_guard(
                    root / label,
                    os_release=os_release,
                    lsb_release=lsb,
                    sources_text="",
                )
                self.assertNotEqual(failed.returncode, 0, label)
                self.assertIn("not [a-z0-9-]+", failed.stderr)
                self.assertEqual((root / label / "ubuntu.sources").read_text(encoding="utf-8"), "")
                self.assertNotIn("::warning::", failed.stdout)

    def _install_fake_sudo(self, root: Path, sudo_body: str) -> Path:
        root.mkdir(parents=True, exist_ok=True)
        bindir = root / "bin"
        bindir.mkdir(exist_ok=True)
        sudo = bindir / "sudo"
        sudo.write_text(sudo_body, encoding="utf-8")
        sudo.chmod(0o755)
        return bindir

    def _run_disable_microsoft_apt(
        self,
        root: Path,
        *,
        sudo_body: str,
    ) -> subprocess.CompletedProcess[str]:
        bindir = self._install_fake_sudo(root, sudo_body)
        script = ROOT / "scripts" / "ci" / "disable-microsoft-apt-source.sh"
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env["PATH"]
        env["APT_ROOT"] = str(root / "apt")
        return subprocess.run(
            [bash, str(script)],
            cwd=root,
            env=env,
            text=True,
            capture_output=True,
            check=False,
        )

    def _run_disable_microsoft_apt_as_nobody(
        self,
        root: Path,
        *,
        sudo_body: str,
    ) -> subprocess.CompletedProcess[str]:
        # Root's access(W_OK) ignores mode 0444, so a chmod cannot force the
        # sudo branch for every caller. Drop to nobody, which cannot write a
        # 0755 directory owned by the caller. The launcher is an absolute
        # path so the fake sudo on PATH is the one the script invokes.
        bindir = self._install_fake_sudo(root, sudo_body)
        apt = root / "apt"
        for path in (root, apt, apt / "sources.list.d", bindir):
            if path.is_dir():
                path.chmod(path.stat().st_mode | 0o005)
        source = ROOT / "scripts" / "ci" / "disable-microsoft-apt-source.sh"
        bash = shutil.which("bash")
        self.assertIsNotNone(bash)
        # A mode 0750 ancestor of the checkout is not searchable by nobody
        # (Gate job 151272607602, bash exit 126). Copy into a fresh directory
        # nobody can traverse. Do not chmod the checkout or the home directory.
        with tempfile.TemporaryDirectory(prefix="aw-apt-nobody-") as raw_copy:
            copy_dir = Path(raw_copy)
            copy_dir.chmod(0o755)
            script = copy_dir / source.name
            shutil.copyfile(source, script)
            script.chmod(0o755)
            self.assertEqual(copy_dir.stat().st_mode & 0o777, 0o755)
            self.assertEqual(script.stat().st_mode & 0o777, 0o755)
            self.assertNotEqual(script.resolve(), source.resolve())
            path = os.pathsep.join((str(bindir), "/usr/bin", "/bin"))
            env_cmd = [
                "/usr/bin/env",
                f"APT_ROOT={apt}",
                f"PATH={path}",
                bash,
                str(script),
            ]
            if os.geteuid() == 0:
                launcher = ["/usr/sbin/runuser", "-u", "nobody", "--", *env_cmd]
            else:
                launcher = ["/usr/bin/sudo", "-n", "-u", "nobody", "--", *env_cmd]
            result = subprocess.run(
                launcher,
                cwd=root,
                text=True,
                capture_output=True,
                check=False,
            )
        self.assertFalse(copy_dir.exists())
        return result

    def _yaml_get(self, node: yaml.Node, key: str) -> yaml.Node | None:
        if not isinstance(node, yaml.MappingNode):
            return None
        for item_key, item_value in node.value:
            if isinstance(item_key, yaml.ScalarNode) and item_key.value == key:
                return item_value
        return None

    def _yaml_step_maps(self, steps: yaml.Node | None) -> list[yaml.MappingNode]:
        if not isinstance(steps, yaml.SequenceNode):
            return []
        return [step for step in steps.value if isinstance(step, yaml.MappingNode)]

    def _iter_step_maps(self, text: str) -> list[yaml.MappingNode]:
        """Composite `runs.steps` and workflow `jobs.*.steps`, in order."""
        root = yaml.compose(text, Loader=yaml.SafeLoader)
        if not isinstance(root, yaml.MappingNode):
            return []
        found: list[yaml.MappingNode] = []
        runs = self._yaml_get(root, "runs")
        if isinstance(runs, yaml.MappingNode):
            found.extend(self._yaml_step_maps(self._yaml_get(runs, "steps")))
        jobs = self._yaml_get(root, "jobs")
        if isinstance(jobs, yaml.MappingNode):
            for _name, job in jobs.value:
                if isinstance(job, yaml.MappingNode):
                    found.extend(self._yaml_step_maps(self._yaml_get(job, "steps")))
        return found

    def _step_uses_nodes(self, text: str) -> list[yaml.Node]:
        nodes: list[yaml.Node] = []
        for step in self._iter_step_maps(text):
            uses = self._yaml_get(step, "uses")
            if uses is not None:
                nodes.append(uses)
        return nodes

    def _parsed_step_uses(self, text: str) -> list[str]:
        """Parsed step `uses` scalars. A comment is not a step."""
        values: list[str] = []
        for node in self._step_uses_nodes(text):
            if isinstance(node, yaml.ScalarNode):
                values.append(node.value.strip())
        return values

    def _uses_version_comment(self, line: str, value: str) -> bool:
        """The text after `value` is one ASCII version comment.

        After one closing quote, when the scalar is quoted, the rest of
        the line is one space, `#`, one space, then `v<int>`,
        `v<int>.<int>`, `v<int>.<int>.<int>`, or `master YYYY-MM-DD`.
        Each `<int>` and the date are ASCII digits `[0-9]`. Only trailing
        whitespace may follow.
        """
        idx = line.find(value)
        if idx < 0:
            return False
        after = line[idx + len(value) :]
        if after[:1] in {"'", '"'}:
            after = after[1:]
        return (
            re.fullmatch(
                r" # (?:v[0-9]+(?:\.[0-9]+){0,2}|master [0-9]{4}-[0-9]{2}-[0-9]{2})\s*",
                after,
            )
            is not None
        )

    def _uses_value_is_alias(
        self, lines: list[str], key: yaml.ScalarNode, node: yaml.Node
    ) -> bool:
        """The `uses` value is a YAML alias `*name`.

        PyYAML reuses the anchored node, so its start mark precedes this
        key's end mark. That covers `*name` on the key's line, on a later
        line, and after an explicit key. A value written after the key
        starts at or after the key's end mark.
        """
        if (node.start_mark.line, node.start_mark.column) < (
            key.end_mark.line,
            key.end_mark.column,
        ):
            return True
        line_no = key.end_mark.line
        if line_no != key.start_mark.line or not (0 <= line_no < len(lines)):
            return False
        rest = lines[line_no][key.end_mark.column :].lstrip()
        if rest.startswith(":"):
            rest = rest[1:].lstrip()
        return rest.startswith("*")

    def _action_name(self, value: str) -> str:
        """`owner/repo[/path]` or a local path. The SHA is not part of the name."""
        if value.startswith(("docker://", "./", "../")) or "@" not in value:
            return value
        return value.rsplit("@", 1)[0]

    def _step_action_names(self, text: str) -> list[str]:
        return [self._action_name(value) for value in self._parsed_step_uses(text)]

    def _mapping_uses_pairs(
        self, node: yaml.Node
    ) -> list[tuple[yaml.ScalarNode, yaml.Node]]:
        if not isinstance(node, yaml.MappingNode):
            return []
        pairs: list[tuple[yaml.ScalarNode, yaml.Node]] = []
        for key, value in node.value:
            if isinstance(key, yaml.ScalarNode) and key.value == "uses":
                pairs.append((key, value))
        return pairs

    def _all_uses_pairs(self, text: str) -> list[tuple[yaml.ScalarNode, yaml.Node]]:
        """Step `uses` and job-level `jobs.*.uses`, in document order."""
        root = yaml.compose(text, Loader=yaml.SafeLoader)
        if not isinstance(root, yaml.MappingNode):
            return []
        found: list[tuple[yaml.ScalarNode, yaml.Node]] = []
        runs = self._yaml_get(root, "runs")
        if isinstance(runs, yaml.MappingNode):
            for step in self._yaml_step_maps(self._yaml_get(runs, "steps")):
                found.extend(self._mapping_uses_pairs(step))
        jobs = self._yaml_get(root, "jobs")
        if isinstance(jobs, yaml.MappingNode):
            for _name, job in jobs.value:
                if not isinstance(job, yaml.MappingNode):
                    continue
                found.extend(self._mapping_uses_pairs(job))
                for step in self._yaml_step_maps(self._yaml_get(job, "steps")):
                    found.extend(self._mapping_uses_pairs(step))
        return found

    def _uses_source_has_version_comment(
        self, lines: list[str], node: yaml.ScalarNode, value: str
    ) -> bool:
        start = node.start_mark.line
        end = max(node.end_mark.line, start)
        for index in range(start, end + 1):
            if 0 <= index < len(lines) and self._uses_version_comment(lines[index], value):
                return True
        return False

    def _unpinned_third_party_uses(self, text: str) -> list[str]:
        """Third-party `uses` values that are not a full pin.

        Walks composite `runs.steps`, workflow `jobs.*.steps`, and
        job-level `jobs.*.uses`. A local `./` or `../` path is exempt
        only when it contains no `@`. `docker://` passes only as
        `docker://...@sha256:` plus 64 ASCII lowercase hex digits. Any
        other third-party value passes only with exactly one `@`, then
        40 ASCII lowercase hex digits. The text before that `@` contains
        `/`. Immediately after
        that value, and after its closing quote when the scalar is quoted,
        the line is one space, `#`, one space, then `v<int>`,
        `v<int>.<int>`, `v<int>.<int>.<int>`, or `master YYYY-MM-DD`.
        Each `<int>` and the date are ASCII digits `[0-9]`. Only trailing
        whitespace may follow.

        A block scalar (`|` or `>`, including a chomping indicator or an
        indent digit) is a finding. Its comment is not read. A YAML alias
        `*name` is a finding, including one visit, a later line, a blank
        line, an explicit key, or a job-level `uses`. A job-level `uses`
        that fails these rules is a finding. A `uses` string that appears
        only in a comment is not a `uses`.
        """
        lines = text.splitlines()
        findings: list[str] = []
        seen: set[int] = set()
        for key, node in self._all_uses_pairs(text):
            shown = node.value.strip() if isinstance(node, yaml.ScalarNode) else ""
            if self._uses_value_is_alias(lines, key, node) or id(node) in seen:
                findings.append(f"alias: {shown}")
                seen.add(id(node))
                continue
            seen.add(id(node))
            if not isinstance(node, yaml.ScalarNode) or node.style in {"|", ">"}:
                findings.append(
                    shown or f"uses is not a plain scalar line {node.start_mark.line + 1}"
                )
                continue
            value = node.value.strip()
            if value.startswith(("./", "../")) and "@" not in value:
                continue
            if value.startswith("docker://"):
                pinned = (
                    re.fullmatch(r"docker://\S+@sha256:[0-9a-f]{64}", value) is not None
                )
            elif value.count("@") != 1:
                pinned = False
            else:
                action, ref = value.split("@", 1)
                pinned = (
                    "/" in action
                    and len(ref) == 40
                    and all(ch in "0123456789abcdef" for ch in ref)
                )
            if not pinned or not self._uses_source_has_version_comment(lines, node, value):
                findings.append(value)
        return findings

    def test_composite_actions_pin_third_party_shas(self) -> None:
        dtolnay = "dtolnay/rust-toolchain@d915a31d3cb64096b97269d1c7dd6373c82e7d31"
        sccache = "mozilla-actions/sccache-action@fc920bf0ec8de6ee65d409111f7ec508035751ba"
        pins = {
            "rust-nightly": (
                ROOT / ".github" / "actions" / "rust-nightly" / "action.yml",
                ["dtolnay/rust-toolchain"],
            ),
            "rust-ci-setup": (
                ROOT / ".github" / "actions" / "rust-ci-setup" / "action.yml",
                [
                    "dtolnay/rust-toolchain",
                    "mozilla-actions/sccache-action",
                    "Swatinem/rust-cache",
                    "taiki-e/install-action",
                ],
            ),
        }
        texts: dict[str, str] = {}
        for name, (path, required) in pins.items():
            text = path.read_text(encoding="utf-8")
            texts[name] = text
            self.assertEqual(self._step_action_names(text), required, name)
            self.assertEqual(self._unpinned_third_party_uses(text), [], name)
        workflow_text = (WORKFLOWS / "toolchain-management.yml").read_text(encoding="utf-8")
        self.assertEqual(
            self._step_action_names(workflow_text),
            [
                "actions/checkout",
                "./.github/actions/rust-nightly",
                "dtolnay/rust-toolchain",
                "mozilla-actions/sccache-action",
                "Swatinem/rust-cache",
                "actions/checkout",
                "dtolnay/rust-toolchain",
                "Swatinem/rust-cache",
                "actions/checkout",
                "dtolnay/rust-toolchain",
                "mozilla-actions/sccache-action",
                "Swatinem/rust-cache",
                "actions/upload-artifact",
                "actions/checkout",
                "actions/upload-artifact",
            ],
        )
        self.assertEqual(self._unpinned_third_party_uses(workflow_text), [])
        setup = texts["rust-ci-setup"]
        self.assertIn('version: "v0.19.0"', setup)
        nextest = setup.split("name: Install cargo-nextest", 1)[1]
        self.assertIn("tool: nextest", nextest)
        self.assertNotIn("@nextest", nextest.split("#", 1)[0])

        sha = "ab" * 20
        digest = "cd" * 32

        def expect_fail(extra: str, needle: str) -> None:
            found = self._unpinned_third_party_uses(setup + extra)
            self.assertTrue(found, extra)
            self.assertTrue(any(needle in item for item in found), (extra, found))

        def expect_clean(extra: str) -> None:
            self.assertEqual(self._unpinned_third_party_uses(setup + extra), [], extra)

        expect_fail("\n    - uses: some/other-action@v1\n", "some/other-action@v1")
        expect_fail('\n    - uses: "some/other-action@main"\n', "some/other-action@main")
        expect_fail("\n    - uses: 'some/other-action@v2'\n", "some/other-action@v2")
        expect_fail(
            "\n    - name: decoy\n      uses: some/other-action@v1\n",
            "some/other-action@v1",
        )
        expect_fail(
            "\n    - { name: Evil, uses: some/other-action@v1 }\n",
            "some/other-action@v1",
        )
        expect_fail(
            '\n    - {"uses": "some/other-action@v1"}\n',
            "some/other-action@v1",
        )
        expect_fail(
            "\n    - uses: >-\n        some/other-action@v1\n",
            "some/other-action@v1",
        )
        expect_fail(
            "\n    - uses: |\n        some/other-action@v1\n",
            "some/other-action@v1",
        )
        expect_fail("\n    - uses : some/other-action@v1\n", "some/other-action@v1")
        expect_fail('\n    - "uses": some/other-action@v1\n', "some/other-action@v1")
        expect_fail("\n    - 'uses': some/other-action@v1\n", "some/other-action@v1")
        expect_fail(f"\n    - uses: example/action@{sha}#v1\n", f"example/action@{sha}#v1")
        expect_fail(f"\n    - uses: example/action@{sha} #\n", f"example/action@{sha}")
        expect_fail(f"\n    - uses: example/action@{sha} # nope\n", f"example/action@{sha}")
        expect_fail(f"\n    - uses: example/action@{sha}\n", f"example/action@{sha}")
        expect_fail(
            f"\n    - uses: example/action@{sha} # nope # v1.2.3\n",
            f"example/action@{sha}",
        )
        expect_fail(
            f"\n    - uses: example/action@{sha} # TODO verify pin # master 2026-12-10\n",
            f"example/action@{sha}",
        )
        expect_fail(
            f'\n    - uses: "example/action@{sha}" # unverified # v1.2.3\n',
            f"example/action@{sha}",
        )
        expect_fail(
            f"\n    - uses: example/action@{sha} #x # v1.2.3\n",
            f"example/action@{sha}",
        )
        expect_fail(
            f"\n    - uses: example/action@{sha} # master  2026-12-10\n",
            f"example/action@{sha}",
        )
        expect_fail(
            f"\n    - uses: example/action@{sha} # v1.2.3 extra\n",
            f"example/action@{sha}",
        )
        expect_fail(f"\n    - uses: example/action@{sha} # v\n", f"example/action@{sha}")
        expect_fail(f"\n    - uses: example/action@{sha} # v7.\n", f"example/action@{sha}")
        expect_fail(f"\n    - uses: example/action@{sha} # v7.x\n", f"example/action@{sha}")
        expect_fail(f"\n    - uses: example/action@{sha} # 7.0.1\n", f"example/action@{sha}")
        expect_fail(
            f"\n    - uses: example/action@{sha} # v1.2.3.4\n",
            f"example/action@{sha}",
        )
        expect_fail(
            f"\n    - uses: >- # example/action@{sha} # v1.2.3\n"
            f"        example/action@{sha}\n",
            f"example/action@{sha}",
        )
        expect_fail(
            f"\n    - uses: | # example/action@{sha} # v1.2.3\n"
            f"        example/action@{sha}\n",
            f"example/action@{sha}",
        )
        expect_fail(
            f"\n    - uses: |2-\n        example/action@{sha}\n",
            f"example/action@{sha}",
        )
        expect_fail(
            f"\n    - uses: example/action@{sha} # v\u0667\n",
            f"example/action@{sha}",
        )
        expect_fail(
            f"\n    - uses: example/action@{sha} # v\uff17\n",
            f"example/action@{sha}",
        )
        expect_fail(
            f"\n    - uses: example/action@{sha} # v\uff12.\uff19.\uff13\n",
            f"example/action@{sha}",
        )
        expect_fail(
            "\n    - name: &zzq example/action@" + sha + " # v1.2.3\n"
            "      uses: *zzq\n",
            "alias:",
        )
        alias_anchor = "\n    - name: &zzq example/action@" + sha + " # v1.2.3\n"
        expect_fail(alias_anchor + "      uses:\n        *zzq\n", "alias:")
        expect_fail(alias_anchor + "      uses:\n\n        *zzq\n", "alias:")
        expect_fail(alias_anchor + "      uses: # c\n        *zzq\n", "alias:")
        expect_fail(alias_anchor + "      ? uses\n      : *zzq\n", "alias:")
        expect_fail(alias_anchor + '      "uses":\n        *zzq\n', "alias:")
        expect_fail(alias_anchor + "      uses :\n        *zzq\n", "alias:")
        expect_fail(
            "\n    - uses: docker://ghcr.io/example/img:latest\n",
            "docker://ghcr.io/example/img:latest",
        )
        expect_fail("\n    - uses: docker://foo:1\n", "docker://foo:1")
        expect_fail(
            "\n    - uses: docker://foo:1 # v1.2.3\n",
            "docker://foo:1",
        )
        expect_fail(
            f"\n    - uses: docker://ghcr.io/example/img@sha256:{digest}\n",
            f"docker://ghcr.io/example/img@sha256:{digest}",
        )
        short_sha = sha[:-1]
        long_sha = sha + "a"
        expect_fail(
            f"\n    - uses: example/action@{short_sha} # v1.2.3\n",
            f"example/action@{short_sha}",
        )
        expect_fail(
            f"\n    - uses: example/action@{long_sha} # v1.2.3\n",
            f"example/action@{long_sha}",
        )
        expect_fail(
            f"\n    - uses: example/action@{sha.upper()} # v1.2.3\n",
            f"example/action@{sha.upper()}",
        )
        short_digest = digest[:-1]
        expect_fail(
            f"\n    - uses: docker://ghcr.io/example/img@sha256:{short_digest} # v1.2.3\n",
            f"docker://ghcr.io/example/img@sha256:{short_digest}",
        )
        expect_fail(
            f"\n    - uses: docker://ghcr.io/example/img@sha256:{digest.upper()} # v1.2.3\n",
            f"docker://ghcr.io/example/img@sha256:{digest.upper()}",
        )
        long_digest = digest + "e"
        expect_fail(
            f"\n    - uses: docker://ghcr.io/example/img@sha256:{long_digest} # v1.2.3\n",
            f"docker://ghcr.io/example/img@sha256:{long_digest}",
        )
        expect_fail(
            f"\n    - uses: docker://ghcr.io/example/img@sha512:{digest} # v1.2.3\n",
            f"docker://ghcr.io/example/img@sha512:{digest}",
        )
        expect_fail(
            f"\n    - uses: docker://ghcr.io/example/img@SHA256:{digest} # v1.2.3\n",
            f"docker://ghcr.io/example/img@SHA256:{digest}",
        )
        expect_fail(
            f"\n    - uses: docker://@sha256:{digest} # v1.2.3\n",
            f"docker://@sha256:{digest}",
        )
        expect_fail(
            f"\n    - uses: name@{sha} # v1.2.3\n",
            f"name@{sha}",
        )
        expect_fail(
            "\n    - uses: some/other-action # v1.2.3\n",
            "some/other-action",
        )
        expect_fail(
            "\n    - uses: .hidden/action@v1 # v1\n",
            ".hidden/action@v1",
        )
        expect_fail(
            "\n    - uses: .hidden/action # v1\n",
            ".hidden/action",
        )
        expect_clean("\n    - uses: ../.github/actions/local-helper\n")
        expect_fail(
            "\n    - uses: ../owner/repo@v1 # v1\n",
            "../owner/repo@v1",
        )
        expect_fail(
            "\n    - uses: ./owner/repo@v1 # v1\n",
            "./owner/repo@v1",
        )
        expect_fail(
            f"\n    - uses: example/action@v1@{sha} # v1.2.3\n",
            f"example/action@v1@{sha}",
        )
        expect_fail(
            "\n    - ? uses\n      : some/other-action@v1\n",
            "some/other-action@v1",
        )
        expect_fail(
            "\n    - uses: !!str some/other-action@v1\n",
            "some/other-action@v1",
        )
        expect_fail(
            "\n    - uses: &u example/action@" + sha + " # v1.2.3\n"
            "    - uses: *u\n",
            "alias:",
        )
        expect_clean(f"\n    - uses: example/action@{sha} # v1.2.3\n")
        expect_clean(f"\n    - uses: example/action@{sha} # v1\n")
        expect_clean(f"\n    - uses: example/action@{sha} # v7\n")
        expect_clean(f"\n    - uses: example/action@{sha} # v4.2\n")
        expect_clean(
            f'\n    - uses: "example/action@{sha}" # master 2026-12-10\n'
        )
        expect_clean(
            f"\n    - uses: docker://ghcr.io/example/img@sha256:{digest} # v1.2.3\n"
        )
        expect_clean("\n    # - uses: some/other-action@v1\n")
        expect_clean("\n    - uses: ./.github/actions/rust-nightly\n")
        expect_clean(f"\n    - uses:\n        example/action@{sha} # v1.2.3\n")
        sccache_pin = (
            "mozilla-actions/sccache-action@"
            "fc920bf0ec8de6ee65d409111f7ec508035751ba # v0.0.11"
        )
        self.assertEqual(setup.count(sccache_pin), 1)
        swapped = setup.replace(
            sccache_pin,
            f"mozilla-actions/sccache-action@{sha} # v1.2.3",
            1,
        )
        self.assertEqual(self._step_action_names(swapped), self._step_action_names(setup))
        self.assertEqual(self._unpinned_third_party_uses(swapped), [])
        pinned_job = (
            "jobs:\n  called:\n    uses: example/org/.github/workflows/called.yml@"
            f"{sha} # v1.2.3\n"
        )
        self.assertEqual(self._unpinned_third_party_uses(pinned_job), [])
        local_job = "jobs:\n  called:\n    uses: ./.github/workflows/called.yml\n"
        self.assertEqual(self._unpinned_third_party_uses(local_job), [])
        job_alias = (
            "jobs:\n  called:\n    name: &zzq example/org/.github/workflows/called.yml@"
            f"{sha} # v1.2.3\n    uses:\n      *zzq\n"
        )
        self.assertTrue(
            any("alias:" in item for item in self._unpinned_third_party_uses(job_alias))
        )
        evil_job = "jobs:\n  evil:\n    uses: some/org/.github/workflows/evil.yml@main\n"
        self.assertTrue(
            any(
                "evil.yml@main" in item
                for item in self._unpinned_third_party_uses(evil_job)
            )
        )
        workflow = (
            "jobs:\n  build:\n    steps:\n      - name: bad\n"
            "        uses: some/other-action@v1\n"
        )
        self.assertTrue(
            any(
                "some/other-action@v1" in item
                for item in self._unpinned_third_party_uses(workflow)
            )
        )
        live = (
            "      uses: dtolnay/rust-toolchain@d915a31d3cb64096b97269d1c7dd6373c82e7d31 "
            "# master 2026-12-10"
        )
        nightly = texts["rust-nightly"]
        self.assertEqual(nightly.count(live), 1)
        spliced = nightly.replace(
            live,
            "      # " + live.strip() + "\n      uses: >-\n        dtolnay/rust-toolchain@master",
            1,
        )
        self.assertNotIn(dtolnay, self._parsed_step_uses(spliced))
        self.assertIn("dtolnay/rust-toolchain@master", self._parsed_step_uses(spliced))
        self.assertTrue(self._unpinned_third_party_uses(spliced))
        sccache_line = (
            "      uses: mozilla-actions/sccache-action@"
            "fc920bf0ec8de6ee65d409111f7ec508035751ba # v0.0.11"
        )
        self.assertEqual(setup.count(sccache_line), 1)
        bumped = setup.replace(
            sccache_line,
            sccache_line.replace("# v0.0.11", "# unreviewed bump # v0.0.11"),
            1,
        )
        self.assertIn(sccache, self._parsed_step_uses(bumped))
        self.assertIn(sccache, self._unpinned_third_party_uses(bumped))

    def test_toolchain_disables_microsoft_apt_source(self) -> None:
        workflow = (WORKFLOWS / "toolchain-management.yml").read_text(encoding="utf-8")
        script_path = ROOT / "scripts" / "ci" / "disable-microsoft-apt-source.sh"
        script = script_path.read_text(encoding="utf-8")
        self.assertIn("set -euo pipefail", script)
        self.assertIn('apt_root="${APT_ROOT:-/etc/apt}"', script)
        self.assertIn("sudo grep -vE", script)
        self.assertIn("^[[:space:]]*(#|$)", script)
        self.assertIn(
            r"mirror\+file:|ports\.ubuntu\.com|archive\.ubuntu\.com|security\.ubuntu\.com|ubuntu-archive-keyring",
            script,
        )
        self.assertIn("grep -qiF", script)
        self.assertIn("grep -qiE", script)
        self.assertIn("apt-mirrors.txt", script)
        self.assertIn("sudo mv", script)
        action = (
            ROOT / ".github" / "actions" / "rust-ci-setup" / "action.yml"
        ).read_text(encoding="utf-8")
        linux = action.split("name: Install system dependencies (Linux)", 1)[1]
        linux = linux.split("name: Install system dependencies (macOS)", 1)[0]
        self.assertIn(
            'disable_script="${AW_DISABLE_MICROSOFT_APT_SCRIPT:-scripts/ci/disable-microsoft-apt-source.sh}"',
            linux,
        )
        linux_code = [
            line.split("#", 1)[0].strip()
            for line in linux.splitlines()
            if line.split("#", 1)[0].strip()
        ]
        update_at = linux_code.index("sudo apt-get update -q")
        self.assertEqual(linux_code[update_at - 1], 'bash "$disable_script"')
        for line in linux.splitlines():
            code = line.split("#", 1)[0]
            if "apt-get" in code and "update" in code:
                self.assertEqual(code.strip(), "sudo apt-get update -q")
                self.assertNotIn("||", code)
        for line in script.splitlines():
            code = line.split("#", 1)[0]
            self.assertNotIn("apt-get", code)
            self.assertNotIn("|| true", code)
        call = "bash scripts/ci/disable-microsoft-apt-source.sh"
        validation, rest = workflow.split("\n  msrv-check:", 1)
        msrv, rest = rest.split("\n  performance-benchmarking:", 1)
        perf, report = rest.split("\n  toolchain-report:", 1)
        for name, text in (
            ("toolchain-validation", validation),
            ("msrv-check", msrv),
            ("performance-benchmarking", perf),
        ):
            self.assertEqual(text.count(call), 1, name)
            lines = text.splitlines()
            idx = next(i for i, line in enumerate(lines) if line.strip() == call)
            self.assertEqual(lines[idx + 1].strip(), "sudo apt-get update", name)
        self.assertNotIn(call, report)
        for line in workflow.splitlines():
            if "apt-get" in line and "update" in line:
                self.assertEqual(line.strip(), "sudo apt-get update")
                self.assertNotIn("||", line)

        # d77020bf hardcodes toolchain 1.89.0 and has no toolchain input.
        # d915a31d (dtolnay master, 2026-12-10) declares toolchain and sets
        # toolchain: ${{ inputs.toolchain }}.
        pin = (
            "dtolnay/rust-toolchain@d915a31d3cb64096b97269d1c7dd6373c82e7d31 "
            "# master 2026-12-10"
        )
        self.assertEqual(workflow.count(pin), 3)
        self.assertNotIn("d77020bf130f2e8c39c025bf9c4c3a445fe2b9fa", workflow)
        self.assertNotIn("pull_request_target:", workflow)
        self.assertIn("pull_request:\n    paths:", workflow)
        loaded = yaml.safe_load(workflow)
        self.assertIsInstance(loaded, dict)
        trigger = loaded.get(True, loaded.get("on"))
        self.assertIsInstance(trigger, dict)
        pull_request = trigger.get("pull_request")
        self.assertIsInstance(pull_request, dict)
        self.assertEqual(
            pull_request.get("paths"),
            [
                ".github/workflows/toolchain-management.yml",
                "scripts/ci/disable-microsoft-apt-source.sh",
                ".github/actions/rust-ci-setup/**",
                ".github/actions/rust-nightly/**",
                ".github/rust-nightly-channel",
            ],
        )
        self.assertIn("permissions:\n  contents: read", workflow)
        self.assertNotIn("secrets.", workflow)
        self.assertEqual(workflow.count("persist-credentials: false"), 4)
        self.assertIn("SCCACHE_GHA_RW_MODE=READ_ONLY", workflow)
        self.assertIn(
            '[ "$GITHUB_EVENT_NAME" != "pull_request" ]',
            workflow,
        )
        self.assertEqual(workflow.count('echo "AW_RUSTC_VERSION=$(rustc --version)"'), 3)
        for title, end in (
            ("name: Check workspace compatibility", "name: macOS runners"),
            ("name: Run minimal test suite\n", "name: Report GPU skips"),
            ("name: Run clippy with toolchain", "name: Test nightly features"),
        ):
            block = workflow.split(title, 1)[1].split(end, 1)[0]
            self.assertIn("shell: bash", block, title)
            self.assertIn('echo "AW_EXCLUDED_PACKAGES=$EXCLUDED_PACKAGES"', block, title)

        # rust-toolchain.toml overrides rustup's default. Each toolchain job
        # sets RUSTUP_TOOLCHAIN so the row's compiler is the one that runs.
        resolved = (
            "github.event.inputs.toolchain_version != '' && "
            "github.event.inputs.toolchain_version || matrix.toolchain"
        )
        self.assertEqual(validation.count(resolved), 2)
        self.assertIn("\n    env:\n      RUSTUP_TOOLCHAIN: ${{ " + resolved + " }}", validation)
        self.assertIn('echo "RUSTUP_TOOLCHAIN=$AW_NIGHTLY" >> "$GITHUB_ENV"', validation)
        self.assertIn('echo "RUSTUP_TOOLCHAIN=$MSRV" >> "$GITHUB_ENV"', msrv)
        self.assertIn("RUSTUP_TOOLCHAIN: ${{ matrix.toolchain }}", perf)
        self.assertIn("github.event_name == 'pull_request'", perf)
        upload = perf.split("name: Upload performance results", 1)[1].split("uses:", 1)[0]
        self.assertIn("github.event_name != 'pull_request'", upload)
        self.assertNotIn("secrets.", perf)
        dispatch = workflow.split("toolchain_version:", 1)[1].split("test_mode:", 1)[0]
        self.assertIn("default: ''", dispatch)
        self.assertNotIn("default: 'stable'", dispatch)
        self.assertNotIn('- "1.88.0"', workflow)
        self.assertNotIn('toolchain: "1.88.0"', workflow)
        jobs = workflow.split("\njobs:", 1)[1]
        self.assertNotIn("1.88.0", jobs)
        self.assertNotIn("five toolchains", workflow)
        self.assertNotIn("Five matrix toolchains", workflow)

        # -D warnings stays on the 1.89.0 rows. Newer rows change only the
        # clippy flag. Check, test, and clippy have no continue-on-error.
        clippy = workflow.split("name: Run clippy with toolchain", 1)[1].split(
            "name: Test nightly features", 1
        )[0]
        self.assertIn(
            "CLIPPY_LINT_FLAG: ${{ matrix.toolchain == '1.89.0' && '-D' || '-W' }}",
            clippy,
        )
        self.assertIn(
            'cargo clippy --locked --workspace $EXCLUDED_PACKAGES -- "$CLIPPY_LINT_FLAG" warnings',
            clippy,
        )
        self.assertNotIn("continue-on-error:", clippy)
        self.assertNotIn("-- -D warnings", clippy)
        for title, end in (
            ("name: Check workspace compatibility", "name: macOS runners"),
            ("name: Run minimal test suite (Linux)", "name: Run minimal test suite\n"),
            ("name: Run minimal test suite\n", "name: Report GPU skips"),
        ):
            block = workflow.split(title, 1)[1].split(end, 1)[0]
            self.assertNotIn("continue-on-error:", block, title)
            self.assertIn("cargo ", block, title)
        continue_keys = [
            line.split("#", 1)[0].strip()
            for line in validation.splitlines()
            if line.split("#", 1)[0].strip().startswith("continue-on-error:")
        ]
        self.assertEqual(
            continue_keys,
            ["continue-on-error: ${{ matrix.experimental || false }}"],
        )
        configure = validation.split("name: Configure sccache", 1)[1].split(
            "name: Validate toolchain configuration", 1
        )[0]
        self.assertIn(
            '[ "$RUNNER_OS" = "Windows" ] && [ "$RUSTUP_TOOLCHAIN" != "1.89.0" ]',
            configure,
        )
        self.assertIn('echo "RUSTC_WRAPPER=" >> "$GITHUB_ENV"', configure)
        self.assertIn('echo "RUSTC_WRAPPER=sccache" >> "$GITHUB_ENV"', configure)

        forbid = "#!/bin/sh\necho 'sudo should not run' >&2\nexit 97\n"
        prod = (
            "deb [arch=amd64 signed-by=/usr/share/keyrings/microsoft-prod.gpg] "
            "https://packages.microsoft.com/ubuntu/26.04/prod resolute main\n"
        )
        ubuntu = (
            "Types: deb\n"
            "URIs: https://archive.ubuntu.com/ubuntu/\n"
            "Suites: resolute resolute-updates resolute-security\n"
            "Components: main universe\n"
            "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
        )
        deb822 = (
            "Types: deb\n"
            "URIs: https://packages.microsoft.com/ubuntu/26.04/prod\n"
            "Suites: resolute\n"
            "Components: main\n"
        )
        mixed = ubuntu + "\n" + deb822

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            apt = root / "apt"
            listed = apt / "sources.list.d"
            listed.mkdir(parents=True)
            (apt / "sources.list").write_text(prod, encoding="utf-8")
            (listed / "microsoft-prod.list").write_text(prod, encoding="utf-8")
            (listed / "microsoft-prod.sources").write_text(deb822, encoding="utf-8")
            (listed / "ubuntu.sources").write_text(ubuntu, encoding="utf-8")
            (listed / "google-chrome.list").write_text(
                "deb https://dl.google.com/linux/chrome/deb stable main\n",
                encoding="utf-8",
            )
            (listed / "old-microsoft.list.disabled").write_text(
                "keep-disabled\n", encoding="utf-8"
            )
            ran = self._run_disable_microsoft_apt(root, sudo_body=forbid)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            self.assertFalse((apt / "sources.list").exists())
            self.assertEqual((apt / "sources.list.disabled").read_text(encoding="utf-8"), prod)
            self.assertFalse((listed / "microsoft-prod.list").exists())
            self.assertEqual(
                (listed / "microsoft-prod.list.disabled").read_text(encoding="utf-8"),
                prod,
            )
            self.assertFalse((listed / "microsoft-prod.sources").exists())
            self.assertEqual(
                (listed / "microsoft-prod.sources.disabled").read_text(encoding="utf-8"),
                deb822,
            )
            self.assertEqual((listed / "ubuntu.sources").read_text(encoding="utf-8"), ubuntu)
            self.assertTrue((listed / "google-chrome.list").is_file())
            self.assertIn("packages.microsoft.com", ran.stdout)
            self.assertNotIn("sudo should not run", ran.stderr)
            again = self._run_disable_microsoft_apt(root, sudo_body=forbid)
            self.assertEqual(again.returncode, 0, again.stderr)
            self.assertFalse((listed / "microsoft-prod.list.disabled.disabled").exists())
            self.assertEqual(
                (listed / "microsoft-prod.list.disabled").read_text(encoding="utf-8"),
                prod,
            )
            self.assertEqual(
                (listed / "old-microsoft.list.disabled").read_text(encoding="utf-8"),
                "keep-disabled\n",
            )

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            (root / "apt").mkdir()
            ran = self._run_disable_microsoft_apt(root, sudo_body=forbid)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            self.assertEqual(ran.stdout, "")
            self.assertEqual(list((root / "apt").iterdir()), [])

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            apt = root / "apt" / "sources.list.d"
            apt.mkdir(parents=True)
            kept = apt / "ubuntu.sources"
            kept.write_text(mixed, encoding="utf-8")
            ran = self._run_disable_microsoft_apt(root, sudo_body=forbid)
            self.assertNotEqual(ran.returncode, 0)
            self.assertIn("mixes packages.microsoft.com", ran.stderr)
            self.assertIn("Refusing to disable", ran.stderr)
            self.assertEqual(kept.read_text(encoding="utf-8"), mixed)
            self.assertFalse(kept.with_name("ubuntu.sources.disabled").exists())

        mirror = (
            "Types: deb\n"
            "URIs: mirror+file:/etc/apt/apt-mirrors.txt\n"
            "Suites: resolute\n"
            "Components: main\n"
            "\n"
            "Types: deb\n"
            "URIs: https://packages.microsoft.com/ubuntu/26.04/prod\n"
            "Suites: resolute\n"
            "Components: main\n"
        )
        ports = (
            "deb http://ports.ubuntu.com/ubuntu-ports resolute main\n"
            "deb https://packages.microsoft.com/ubuntu/26.04/prod resolute main\n"
        )
        security_ports = (
            "deb http://security.ports.ubuntu.com/ubuntu-ports resolute-security main\n"
            "deb https://packages.microsoft.com/ubuntu/26.04/prod resolute main\n"
        )
        keyring = (
            "Types: deb\n"
            "URIs: https://packages.microsoft.com/ubuntu/26.04/prod\n"
            "Suites: resolute\n"
            "Components: main\n"
            "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
        )
        refusals = (
            ("mirror.sources", mirror),
            ("ports.list", ports),
            ("security-ports.list", security_ports),
            ("keyring.sources", keyring),
        )
        for name, text in refusals:
            with tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                apt = root / "apt" / "sources.list.d"
                apt.mkdir(parents=True)
                kept = apt / name
                kept.write_text(text, encoding="utf-8")
                ran = self._run_disable_microsoft_apt(root, sudo_body=forbid)
                self.assertNotEqual(ran.returncode, 0, name)
                self.assertIn("mixes packages.microsoft.com", ran.stderr)
                self.assertIn("Refusing to disable", ran.stderr)
                self.assertEqual(kept.read_text(encoding="utf-8"), text, name)
                self.assertFalse(Path(str(kept) + ".disabled").exists(), name)

        commented = (
            "# https://packages.microsoft.com/ubuntu/26.04/prod\n"
            "Types: deb\n"
            "URIs: mirror+file:/etc/apt/apt-mirrors.txt\n"
            "Suites: resolute\n"
            "Components: main\n"
            "Signed-By: /usr/share/keyrings/ubuntu-archive-keyring.gpg\n"
        )
        comment_only = (
            "# leftover https://packages.microsoft.com/ubuntu/26.04/prod\n"
            "deb https://dl.google.com/linux/chrome/deb stable main\n"
        )
        comment_archive = (
            "deb https://packages.microsoft.com/ubuntu/26.04/prod resolute main\n"
            "# URIs: https://archive.ubuntu.com/ubuntu/\n"
        )
        for name, text, renamed in (
            ("commented.sources", commented, False),
            ("comment-only.list", comment_only, False),
            ("comment-archive.list", comment_archive, True),
        ):
            with tempfile.TemporaryDirectory() as raw:
                root = Path(raw)
                apt = root / "apt" / "sources.list.d"
                apt.mkdir(parents=True)
                src = apt / name
                src.write_text(text, encoding="utf-8")
                ran = self._run_disable_microsoft_apt(root, sudo_body=forbid)
                self.assertEqual(ran.returncode, 0, (name, ran.stderr))
                self.assertNotIn("sudo should not run", ran.stderr)
                disabled = Path(str(src) + ".disabled")
                if renamed:
                    self.assertFalse(src.exists(), name)
                    self.assertEqual(disabled.read_text(encoding="utf-8"), text, name)
                else:
                    self.assertEqual(src.read_text(encoding="utf-8"), text, name)
                    self.assertFalse(disabled.exists(), name)

        mixed_case = (
            "deb https://Packages.Microsoft.com/ubuntu/26.04/prod resolute main\n"
        )
        upper_host = (
            "deb https://PACKAGES.MICROSOFT.COM/ubuntu/26.04/prod resolute main\n"
        )
        deb822_case = (
            "Types: deb\n"
            "URIs: https://packages.microsoft.COM/ubuntu/26.04/prod\n"
            "Suites: resolute\n"
            "Components: main\n"
        )
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            listed = root / "apt" / "sources.list.d"
            listed.mkdir(parents=True)
            case_files = {
                "mixed.list": mixed_case,
                "upper.list": upper_host,
                "microsoft-prod.sources": deb822_case,
            }
            for name, text in case_files.items():
                (listed / name).write_text(text, encoding="utf-8")
            ran = self._run_disable_microsoft_apt(root, sudo_body=forbid)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            for name, text in case_files.items():
                src = listed / name
                self.assertFalse(src.exists(), name)
                self.assertEqual(
                    (listed / f"{name}.disabled").read_text(encoding="utf-8"),
                    text,
                    name,
                )

        mirror_only = (
            "Types: deb\n"
            "URIs: mirror+file:/etc/apt/apt-mirrors.txt\n"
            "Suites: resolute\n"
            "Components: main\n"
        )
        mirror_list_text = "https://packages.microsoft.com/ubuntu/26.04/prod\n"
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            apt = root / "apt"
            listed = apt / "sources.list.d"
            listed.mkdir(parents=True)
            src = listed / "ubuntu.sources"
            src.write_text(mirror_only, encoding="utf-8")
            mirror_list = apt / "apt-mirrors.txt"
            mirror_list.write_text(mirror_list_text, encoding="utf-8")
            ran = self._run_disable_microsoft_apt(root, sudo_body=forbid)
            self.assertEqual(ran.returncode, 0, ran.stderr)
            self.assertEqual(src.read_text(encoding="utf-8"), mirror_only)
            self.assertFalse(Path(str(src) + ".disabled").exists())
            self.assertEqual(mirror_list.read_text(encoding="utf-8"), mirror_list_text)

        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            listed = root / "apt" / "sources.list.d"
            listed.mkdir(parents=True)
            src = listed / "microsoft-prod.list"
            src.write_text(prod, encoding="utf-8")
            expect_sudo = (
                "#!/bin/sh\n"
                "if [ \"$1\" = mv ] && [ \"$#\" -eq 3 ]; then\n"
                "  case \"$3\" in\n"
                "    \"$2.disabled\") echo 'sudo-mv' >&2; exit 97 ;;\n"
                "  esac\n"
                "fi\n"
                "echo \"unexpected sudo: $*\" >&2\n"
                "exit 96\n"
            )
            blocked = self._run_disable_microsoft_apt_as_nobody(
                root, sudo_body=expect_sudo
            )
            self.assertEqual(blocked.returncode, 97, blocked.stderr)
            self.assertIn("sudo-mv", blocked.stderr)
            self.assertTrue(src.is_file())
            self.assertFalse(src.with_name(src.name + ".disabled").exists())

    def test_scoped_workflows_keep_their_checks_and_fail_closed(self) -> None:
        scoped = {
            "aravath-windows.yml": "aravath",
            "aravath-determinism.yml": "aravath-determinism",
            "render-device-validation.yml": "render-device",
            "net-tests.yml": "net",
        }
        texts = workflow_texts()
        for name, scope in scoped.items():
            text = texts[name]
            self.assertIn(f"--scope {scope}", text)
            self.assertIn("Fail closed when scope detection fails", text)
            if name == "aravath-determinism.yml":
                # The matrix job always starts so each OS check name exists.
                # The first step fails the job when classify did not succeed.
                self.assertIn("needs.scope.result != 'success'", text)
            else:
                self.assertIn("needs.scope.result == 'failure'", text)
            self.assertNotIn("paths-ignore:", text)
            self.assertNotIn("\n    paths:", text)
        # The matrix must keep expanding so the per-OS check names exist.
        det = texts["aravath-determinism.yml"]
        self.assertIn("name: Replay hash (${{ matrix.os }})", det)
        self.assertIn("if: ${{ !cancelled() }}", det)
        self.assertIn("replay_matches_golden_hash", det)
        self.assertNotIn("needs.scope.outputs.run == 'true'\n    runs-on:", det)
        windows = texts["aravath-windows.yml"]
        self.assertIn("name: cargo-audit, cargo-deny, SBOM", windows)
        self.assertIn("name: Volumetrics validation on lavapipe", windows)
        self.assertIn("name: Build, test, and upload greybox", windows)
        self.assertIn("cargo audit", windows)
        self.assertIn("cargo deny check", windows)
        self.assertIn("cargo cyclonedx", windows)
        render = texts["render-device-validation.yml"]
        self.assertIn("name: Startup passes (lavapipe)", render)
        self.assertIn("name: Startup passes (Windows)", render)
        self.assertIn("created_pass_validation", render)
        self.assertIn("frame_alloc", render)
        self.assertIn("stream_fallback", render)
        self.assertIn("gpu_timestamp", render)
        net = texts["net-tests.yml"]
        self.assertIn("name: net-tests", net)
        self.assertIn("cargo test -p astraweave-net --all-features --verbose", net)
        replay = texts["determinism-replay.yml"]
        self.assertNotIn("--scope", replay)
        self.assertNotIn("Affected scope", replay)

    def test_detect_checks_out_merge_parents_only(self) -> None:
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        changes = text.split("name: Detect affected crates", 1)[1].split("\n  gate:", 1)[0]
        self.assertIn("fetch-depth: 2", changes)
        self.assertNotIn("fetch-depth: 0", changes)
        self.assertIn("fetch-tags: false", changes)
        self.assertNotIn("git fetch", changes)
        self.assertIn('--base "HEAD^1"', changes)
        self.assertIn("--head HEAD", changes)
        self.assertIn("reason=missing-merge-parent", changes)

    def test_nightly_failure_issue_serializes_per_upstream_run(self) -> None:
        text = (WORKFLOWS / "nightly-failure-issue.yml").read_text(encoding="utf-8")
        self.assertIn(
            "group: ${{ github.workflow }}-${{ github.event.workflow_run.id }}",
            text,
        )
        self.assertIn("cancel-in-progress: false", text)
        self.assertNotIn("group: ${{ github.workflow }}-${{ github.ref }}", text)

    def test_nightly_failure_issue_watched_names_match_workflows(self) -> None:
        text = (WORKFLOWS / "nightly-failure-issue.yml").read_text(encoding="utf-8")
        watched = nightly_failure_watched_workflows(text)
        known = workflow_display_names()
        self.assertEqual(len(watched), 20)
        missing = [name for name in watched if name not in known]
        self.assertEqual(missing, [])
        self.assertIn("determinism-replay", watched)
        self.assertNotIn("Determinism Replay", watched)

    def test_nightly_failure_issue_job_skips_fork_and_pull_request_runs(self) -> None:
        text = (WORKFLOWS / "nightly-failure-issue.yml").read_text(encoding="utf-8")
        self.assertIn("head_repository.full_name == github.repository", text)
        self.assertIn("github.event.workflow_run.event == 'schedule'", text)
        self.assertIn("github.event.workflow_run.event == 'push'", text)
        self.assertIn("github.event.workflow_run.event == 'workflow_dispatch'", text)
        self.assertNotIn("github.event.workflow_run.event == 'pull_request'", text)
        self.assertNotIn(
            "github.event.workflow_run.event == 'schedule' ||\n"
            "       github.event.workflow_run.head_branch == 'main')",
            text,
        )

    def test_one_off_replay_workflows_stay_removed(self) -> None:
        for name in (
            "ai-depth-replay.yml",
            "combat-replay.yml",
            "determinism-replay-mod.yml",
        ):
            self.assertFalse(
                (WORKFLOWS / name).exists(),
                f"{name} must stay removed; cross-OS replay lives in determinism-replay.yml",
            )

    def test_frame_alloc_sites_is_dispatch_only(self) -> None:
        text = (WORKFLOWS / "frame-alloc-sites.yml").read_text(encoding="utf-8")
        on_block = text.split("on:", 1)[1].split("\npermissions:", 1)[0]
        self.assertIn("workflow_dispatch:", on_block)
        self.assertNotIn("push:", on_block)
        self.assertIn("frame_alloc_test_executable.py", text)

    def test_assets_prefetch_uses_polyhaven_provider_filter(self) -> None:
        text = (WORKFLOWS / "assets-prefetch.yml").read_text(encoding="utf-8")
        self.assertIn("--manifest assets/asset_manifest.toml", text)
        self.assertIn("--provider polyhaven", text)
        self.assertNotIn("astraweave-assets -- check", text)

    def test_allocation_measurement_is_a_real_gate_off_prs(self) -> None:
        text = (WORKFLOWS / "allocation-measurement.yml").read_text(encoding="utf-8")
        self.assertIn("schedule:", text)
        self.assertIn("branches: [main]", text)
        self.assertIn("gpu_frame_budget", text)
        self.assertIn("zero_alloc_tick", text)
        self.assertIn("zero_alloc_step", text)
        self.assertIn("[self-hosted, gpu]", text)
        self.assertNotIn("continue-on-error: true", text)
        self.assertFalse(has_pull_request(text))

    def test_pinned_nightly_steps_follow_the_experimental_flag(self) -> None:
        text = (WORKFLOWS / "toolchain-management.yml").read_text(encoding="utf-8")
        self.assertIn("toolchain: pinned-nightly", text)
        self.assertNotIn("toolchain: nightly\n", text)
        fmt = text.split("name: Check code formatting compatibility", 1)[1].split(
            "name: Run clippy with toolchain", 1
        )[0]
        self.assertIn("if: ${{ !matrix.experimental }}", fmt)
        self.assertNotIn("'nightly'", fmt)
        nightly = text.split("name: Test nightly features (if nightly)", 1)[1].split(
            "\n  msrv-check:", 1
        )[0]
        self.assertIn("if: matrix.experimental", nightly)
        self.assertNotIn("'nightly'", nightly)

    def test_mutation_ai_caps_memory_and_uploads_on_failure(self) -> None:
        text = mutation_testing_text()
        ai = mutation_ai_job(text)
        self.assertIn("ulimit -v 6291456", ai)
        self.assertIn("--in-place", ai)
        self.assertIn("--shard ${{ matrix.shard }}/8", ai)
        self.assertNotIn("--jobs 1", ai)
        self.assertIn("Verify astraweave-ai shard outcomes", ai)
        self.assertIn("mutation_ai_outcomes.py", ai)
        report = ai.split("Generate mutation report", 1)[1].split("Upload mutation results", 1)[0]
        upload = ai.split("Upload mutation results", 1)[1]
        self.assertIn("if: always()", report)
        self.assertIn("if: always()", upload)

    def test_mutation_summary_requires_ai_matrix_success(self) -> None:
        text = mutation_testing_text()
        assert_mutation_summary_requires_ai_success(text)
        without = text.replace(
            'elif [ "${{ needs.mutants-ai.result }}" != "success" ]; then',
            'elif false; then',
            1,
        )
        with self.assertRaises(AssertionError):
            assert_mutation_summary_requires_ai_success(without)

    def test_mutation_ai_outcome_steps_are_not_softened(self) -> None:
        text = mutation_testing_text()
        assert_mutation_ai_outcome_steps_not_softened(text)
        softened = text.replace(
            "python3 scripts/ci/mutation_ai_outcomes.py --verify-shard",
            "python3 scripts/ci/mutation_ai_outcomes.py --verify-shard || true",
            1,
        )
        with self.assertRaises(AssertionError):
            assert_mutation_ai_outcome_steps_not_softened(softened)
        softened = text.replace(
            "      - name: Verify astraweave-ai shard outcomes\n        if: always()\n        run: |",
            "      - name: Verify astraweave-ai shard outcomes\n        if: always()\n        continue-on-error: true\n        run: |",
            1,
        )
        with self.assertRaises(AssertionError):
            assert_mutation_ai_outcome_steps_not_softened(softened)

    def test_mutation_summary_checks_out_before_scoring(self) -> None:
        text = mutation_testing_text()
        assert_mutation_summary_checks_out_before_scoring(text)
        checkout_line = summary_checkout_step_line(text)
        without_checkout = text.replace(f"{checkout_line}\n\n", "", 1)
        with self.assertRaises(AssertionError):
            assert_mutation_summary_checks_out_before_scoring(without_checkout)
        source = inspect.getsource(assert_mutation_summary_checks_out_before_scoring)
        self.assertIn("if checkout > scoring:", source)
        stripped = source.replace("if checkout > scoring:", "if False and checkout > scoring:", 1)
        with self.assertRaises(AssertionError):
            self.assertIn("if checkout > scoring:", stripped)
        reordered = without_checkout.replace(
            'Detailed results available in workflow artifacts." >> "$GITHUB_STEP_SUMMARY"',
            f'Detailed results available in workflow artifacts." >> "$GITHUB_STEP_SUMMARY"\n\n      {checkout_line.strip()}',
            1,
        )
        with self.assertRaises(AssertionError) as ctx:
            assert_mutation_summary_checks_out_before_scoring(reordered)
        self.assertIn("must precede", str(ctx.exception))

    def test_workflow_action_pins(self) -> None:
        violations: list[str] = []
        for name, text in workflow_texts().items():
            violations.extend(workflow_action_pin_violations(text, path=name))
        self.assertEqual(violations, [])

    def test_policy_actions_matches_expected_set(self) -> None:
        self.assertEqual(set(POLICY_ACTIONS), EXPECTED_POLICY_ACTIONS)

    def test_policy_actions_have_floors_and_uses_regex(self) -> None:
        self.assertEqual(ACTION_MAJOR_FLOORS, PINNED_ACTION_MAJOR_FLOORS)
        self.assertEqual(set(ACTION_MAJOR_FLOORS), set(POLICY_ACTIONS))
        for action in POLICY_ACTIONS:
            violations = workflow_action_pin_violations(f"uses: {action}@main")
            self.assertEqual(len(violations), 1, action)
            self.assertIn(UNPINNED_REF_MSG, violations[0])
            match = ACTION_USES_RE.search(f"uses: {action}@v99")
            self.assertIsNotNone(match, action)
            self.assertEqual(match.group("action"), action)
            below = BELOW_FLOOR_MAJOR_TAG_BY_ACTION[action]
            at_floor = AT_FLOOR_MAJOR_TAG_BY_ACTION[action]
            self.assertIn(BELOW_FLOOR_MSG, action_ref_violation(action, below) or "", action)
            self.assertIsNone(action_ref_violation(action, at_floor), action)

    def test_action_ref_rejects_unpinned_branch(self) -> None:
        self.assertIn(UNPINNED_REF_MSG, action_ref_violation("actions/checkout", "main") or "")
        source = inspect.getsource(action_ref_violation)
        self.assertIn("UNPINNED_BRANCH_REFS", source)
        stripped = source.replace("or ref in UNPINNED_BRANCH_REFS", "", 1)
        with self.assertRaises(AssertionError):
            self.assertIn("UNPINNED_BRANCH_REFS", stripped)

    def test_action_ref_rejects_non_sha_semver_tag(self) -> None:
        self.assertIn(NON_SHA_TAG_MSG, action_ref_violation("actions/upload-artifact", "v4.3.0") or "")
        source = inspect.getsource(action_ref_violation)
        self.assertIn("NON_SHA_TAG_MSG", source)
        stripped = source.replace('return f"{action}@{ref} {NON_SHA_TAG_MSG}"', "", 1)
        with self.assertRaises(AssertionError):
            self.assertIn("NON_SHA_TAG_MSG", stripped)
        broken_fn = _broken_action_ref_violation(
            'return f"{action}@{ref} {NON_SHA_TAG_MSG}"',
            "return None",
        )
        self.assertIsNone(broken_fn("actions/upload-artifact", "v4.3.0"))

    def test_action_ref_rejects_major_below_floor(self) -> None:
        self.assertIn(BELOW_FLOOR_MSG, action_ref_violation("actions/checkout", "v4") or "")
        self.assertIn(BELOW_FLOOR_MSG, action_ref_violation("actions/checkout", "v5") or "")
        self.assertIn(BELOW_FLOOR_MSG, action_ref_violation("actions/checkout", "v6") or "")
        for action, below in BELOW_FLOOR_MAJOR_TAG_BY_ACTION.items():
            self.assertIn(BELOW_FLOOR_MSG, action_ref_violation(action, below) or "", action)
        source = inspect.getsource(action_ref_violation)
        self.assertIn("if int(major.group(1)) < floor:", source)
        stripped = source.replace("if int(major.group(1)) < floor:", "if False and int(major.group(1)) < floor:", 1)
        with self.assertRaises(AssertionError):
            self.assertIn("if int(major.group(1)) < floor:", stripped)
        broken_fn = _broken_action_ref_violation(
            "if int(major.group(1)) < floor:",
            "if False and int(major.group(1)) < floor:",
        )
        self.assertIsNone(broken_fn("actions/checkout", "v4"))

    def test_action_ref_accepts_sha_and_major_tags(self) -> None:
        self.assertIsNone(
            action_ref_violation(
                "actions/checkout",
                "3d3c42e5aac5ba805825da76410c181273ba90b1",
            )
        )
        self.assertIsNone(action_ref_violation("actions/checkout", "v7"))
        self.assertIsNone(action_ref_violation("actions/github-script", "v8"))

    def test_action_ref_rejects_malformed_sha(self) -> None:
        bad_refs = (
            "a" * 39,
            "a" * 41,
            "3d3c42e",
            "ABCDEF0123456789ABCDEF0123456789ABCDEF01",
            "0" * 39 + "g",
        )
        for ref in bad_refs:
            msg = action_ref_violation("actions/checkout", ref)
            self.assertIsNotNone(msg, ref)
            self.assertIn(NON_SHA_TAG_MSG, msg or "")
        broken_plus = _broken_action_ref_violation(
            r're.fullmatch(r"[0-9a-f]{40}", ref)',
            r're.fullmatch(r"[0-9a-f]+", ref)',
        )
        self.assertIsNone(broken_plus("actions/checkout", "a" * 39))
        self.assertIsNotNone(action_ref_violation("actions/checkout", "a" * 39))
        broken_dot = _broken_action_ref_violation(
            r're.fullmatch(r"[0-9a-f]{40}", ref)',
            r're.fullmatch(r".{40}", ref)',
        )
        self.assertIsNone(broken_dot("actions/checkout", "G" * 40))
        self.assertIsNotNone(action_ref_violation("actions/checkout", "G" * 40))

    def test_mutation_ai_scoring_uses_strict_eval(self) -> None:
        text = mutation_testing_text()
        assert_mutation_ai_scoring_uses_strict_eval(text)
        loose = text.replace(
            'counts=$(python3 scripts/ci/mutation_ai_outcomes.py "${ai_files[@]}") || exit 1',
            'eval "$(python3 scripts/ci/mutation_ai_outcomes.py "${ai_files[@]}")"',
            1,
        )
        with self.assertRaises(AssertionError):
            assert_mutation_ai_scoring_uses_strict_eval(loose)

    def test_mutation_ai_outcomes_excludes_cap_oom_from_caught(self) -> None:
        root = ROOT / "scripts" / "ci" / "testdata" / "mutation_ai_cap_oom"
        counts = mutation_ai_outcomes.count_outcomes(root / "outcomes.json")
        self.assertEqual(counts.cap_oom, 1)
        self.assertEqual(counts.caught, 0)
        self.assertEqual(counts.decided, 0)

    def test_mutation_ai_outcomes_counts_real_caught(self) -> None:
        root = ROOT / "scripts" / "ci" / "testdata" / "mutation_ai_real_caught"
        counts = mutation_ai_outcomes.count_outcomes(root / "outcomes.json")
        self.assertEqual(counts.caught, 1)
        self.assertEqual(counts.cap_oom, 0)
        self.assertEqual(counts.score_percent, 100)

    def test_mutation_ai_outcomes_verify_shard_requires_baseline_and_mutants(self) -> None:
        root = ROOT / "scripts" / "ci" / "testdata" / "mutation_ai_real_caught"
        self.assertEqual(mutation_ai_outcomes.verify_shard_outcomes(root / "outcomes.json"), [])

        missing = mutation_ai_outcomes.verify_shard_outcomes(root / "missing.json")
        self.assertTrue(missing)
        self.assertIn("missing outcomes", missing[0])

        baseline_failure = ROOT / "scripts" / "ci" / "testdata" / "mutation_ai_baseline_failure"
        errors = mutation_ai_outcomes.verify_shard_outcomes(baseline_failure / "outcomes.json")
        self.assertIn(VERIFY_BASELINE_ERROR, errors)

        baseline_only = ROOT / "scripts" / "ci" / "testdata" / "mutation_ai_baseline_only"
        errors = mutation_ai_outcomes.verify_shard_outcomes(baseline_only / "outcomes.json")
        self.assertIn(VERIFY_NO_MUTANTS_ERROR, errors)

    def test_mutation_ai_outcomes_verify_shard_rejects_unfinished(self) -> None:
        root = ROOT / "scripts" / "ci" / "testdata" / "mutation_ai_unfinished"
        errors = mutation_ai_outcomes.verify_shard_outcomes(root / "outcomes.json")
        self.assertTrue(any(VERIFY_END_TIME_ERROR in err for err in errors))
        self.assertTrue(any(VERIFY_INCOMPLETE_ERROR in err for err in errors))
        exit_code = mutation_ai_outcomes.main(
            ["--verify-shard", str(root / "outcomes.json")]
        )
        self.assertEqual(exit_code, 1)

    def test_mutation_ai_verify_errors_are_required(self) -> None:
        source = (ROOT / "scripts" / "ci" / "mutation_ai_outcomes.py").read_text(encoding="utf-8")
        self.assertIn(VERIFY_BASELINE_ERROR, source)
        self.assertIn(VERIFY_NO_MUTANTS_ERROR, source)
        self.assertIn(VERIFY_END_TIME_ERROR, source)
        self.assertIn(VERIFY_INCOMPLETE_ERROR, source)
        stripped = source.replace(f'errors.append("{VERIFY_BASELINE_ERROR}")', "", 1)
        with self.assertRaises(AssertionError):
            self.assertIn(VERIFY_BASELINE_ERROR, stripped)
        stripped = source.replace(f'errors.append("{VERIFY_NO_MUTANTS_ERROR}")', "", 1)
        with self.assertRaises(AssertionError):
            self.assertIn(VERIFY_NO_MUTANTS_ERROR, stripped)

    @unittest.skipUnless(shutil.which("pwsh"), "pwsh is not installed")
    def test_benchmark_alert_issue_runs_after_failed_regression_check(self) -> None:
        alert = (WORKFLOWS / "benchmark_alert.yml").read_text(encoding="utf-8")
        check = job_step_block(alert, "Check for regressions")
        if "continue-on-error" in check:
            raise AssertionError("regression_check must fail the job")
        if "shell: pwsh" not in check:
            raise AssertionError("regression_check must stay shell: pwsh")
        body = pwsh_run_body(check)
        if "-Strict" not in body:
            raise AssertionError("benchmark_alert regression check lost -Strict")
        if "exit 0" in body:
            raise AssertionError("regression_check must stay red; do not exit 0")

        strict = job_step_block(
            (WORKFLOWS / "benchmark.yml").read_text(encoding="utf-8"),
            "Strict threshold validation (main branch only)",
        )
        if "-Strict" not in strict:
            raise AssertionError("benchmark.yml -Strict was changed")
        if "continue-on-error" in strict:
            raise AssertionError("benchmark.yml strict step must not continue on error")

        code, output, report = run_alert_check_in_runner(body, "regression")
        self.assertNotEqual(code, 0)
        self.assertIn("has_regressions=true", output)
        self.assertTrue(report)

        code, output, report = run_alert_check_in_runner(body, "clean")
        self.assertEqual(code, 0)
        self.assertIn("has_regressions=false", output)
        self.assertFalse(report)

        code, _output, _report = run_alert_check_in_runner(body, "checker_error")
        self.assertNotEqual(code, 0)

        assert_alert_followup_runs(alert)
        mutant = alert
        for name in _ALERT_ISSUE_STEPS:
            expr = step_if_expression(job_step_block(mutant, name))
            stripped = without_status_guard(expr)
            self.assertNotEqual(stripped, expr)
            self.assertFalse(
                github_step_if_runs(
                    stripped,
                    failed=True,
                    cancelled=False,
                    outputs={("regression_check", "has_regressions"): "true"},
                )
            )
            mutant = mutant.replace(expr, stripped, 1)
        with self.assertRaises(AssertionError):
            assert_alert_followup_runs(mutant)

    def test_ci_yml_pins_action_shas(self) -> None:
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        assert_ci_action_pins(text)
        pin = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"
        sha = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1"
        keyed = "        uses: " + pin
        mutants = [
            text.replace(pin, "actions/checkout@v7", 1),
            text.replace(keyed, '        uses: "actions/checkout@v7"', 1),
            text.replace(keyed, '        "uses": "actions/checkout@v7"', 1),
            text.replace(keyed, "        uses : actions/checkout@v7", 1),
            text.replace(keyed, "        uses: " + sha, 1),
            text.replace(
                "    steps:\n      - name: Checkout\n",
                "    steps:\n      - uses: example/unpinned@v1\n      - name: Checkout\n",
                1,
            ),
        ]
        for mutant in mutants:
            with self.assertRaises(AssertionError):
                assert_ci_action_pins(mutant)
        quoted_pin = text.replace(
            "        uses: " + pin,
            '        uses: "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1" # v7.0.1',
            1,
        )
        assert_ci_action_pins(quoted_pin)
        dashed_pin = text.replace(
            "        uses: " + pin,
            "      - uses: " + pin,
            1,
        )
        assert_ci_action_pins(dashed_pin)
        pinned_new = text.replace(
            "    steps:\n      - name: Checkout\n",
            "    steps:\n"
            "      - uses: example/pinned@0123456789abcdef0123456789abcdef01234567 # v1.2.3\n"
            "      - name: Checkout\n",
            1,
        )
        assert_ci_action_pins(pinned_new)
        hex64 = "0123456789abcdef" * 4
        self.assertEqual(len(hex64), 64)
        digest = "sha256:" + hex64
        container_misses = [
            text.replace(
                "    steps:\n      - name: Checkout\n",
                "    steps:\n      - uses: docker://alpine:3.19\n      - name: Checkout\n",
                1,
            ),
            text.replace(
                "    runs-on: ubuntu-latest\n",
                "    runs-on: ubuntu-latest\n    container: ubuntu:22.04\n",
                1,
            ),
            text.replace(
                "    runs-on: ubuntu-latest\n",
                "    runs-on: ubuntu-latest\n    container:\n      image: node:14\n",
                1,
            ),
            text.replace(
                "    runs-on: ubuntu-latest\n",
                "    runs-on: ubuntu-latest\n    services:\n      redis:\n        image: redis:7\n",
                1,
            ),
            text.replace(
                "    runs-on: ubuntu-latest\n",
                "    runs-on: ubuntu-latest\n"
                f'    container: "ubuntu:22.04 # @{digest}"\n',
                1,
            ),
            text.replace(
                "    runs-on: ubuntu-latest\n",
                "    runs-on: ubuntu-latest\n    services:\n      redis:\n"
                f'        image: "redis:7 # @{digest}"\n',
                1,
            ),
        ]
        for mutant in container_misses:
            with self.assertRaises(AssertionError):
                assert_ci_action_pins(mutant)
        container_hits = [
            text.replace(
                "    steps:\n      - name: Checkout\n",
                "    steps:\n"
                f"      - uses: docker://alpine@{digest}\n"
                "      - name: Checkout\n",
                1,
            ),
            text.replace(
                "    runs-on: ubuntu-latest\n",
                f"    runs-on: ubuntu-latest\n    container: ubuntu@{digest}\n",
                1,
            ),
            text.replace(
                "    runs-on: ubuntu-latest\n",
                "    runs-on: ubuntu-latest\n    services:\n      redis:\n"
                f"        image: redis@{digest}\n",
                1,
            ),
        ]
        for pinned in container_hits:
            assert_ci_action_pins(pinned)

    def test_ci_yml_checkouts_drop_credentials(self) -> None:
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        assert_ci_checkouts_drop_credentials(text)
        assert_ci_repo_scripts_follow_checkout(text)
        mutant = text.replace("          persist-credentials: false\n", "", 1)
        with self.assertRaises(AssertionError):
            assert_ci_checkouts_drop_credentials(mutant)
        # Checkout still counts, and still drops credentials. It is after the
        # script, so the workspace is empty when bash looks up the file.
        checkout = (
            "      - name: Checkout\n"
            "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
            "        with:\n"
            "          persist-credentials: false\n"
            "\n"
        )
        head = (
            checkout
            + "      - name: Require the gate and every heavy job that had work to do\n"
        )
        tail = "      - name: Require the gate and every heavy job that had work to do\n"
        self.assertEqual(text.count(head), 1)
        moved = text.replace(head, tail, 1).replace(
            "\n  test-full:\n",
            "\n" + checkout + "  test-full:\n",
            1,
        )
        self.assertNotEqual(moved, text)
        assert_ci_checkouts_drop_credentials(moved)
        assert_ci_action_pins(moved)
        with self.assertRaises(AssertionError):
            assert_ci_repo_scripts_follow_checkout(moved)
        archive = (
            "      - name: Checkout\n"
            "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
            "        with:\n"
            "          persist-credentials: false\n"
            "\n"
            "      - name: Require the archive build and every partition\n"
        )
        self.assertEqual(text.count(archive), 1)
        decoys = [
            archive.replace(
                "      - name: Checkout\n",
                "      - name: Checkout\n        if: false\n",
                1,
            ),
            archive.replace(
                "          persist-credentials: false\n",
                "          persist-credentials: false\n          path: elsewhere\n",
                1,
            ),
            archive.replace(
                "          persist-credentials: false\n",
                "          persist-credentials: false\n          repository: octocat/Hello-World\n",
                1,
            ),
            archive.replace(
                "          persist-credentials: false\n",
                "          persist-credentials: false\n          sparse-checkout: .github\n",
                1,
            ),
            archive.replace(
                "          persist-credentials: false\n",
                "          persist-credentials: false\n          github-server-url: https://evil.example\n",
                1,
            ),
            archive.replace(
                "          persist-credentials: false\n",
                "          persist-credentials: false\n          ref: refs/heads/other\n",
                1,
            ),
            archive.replace(
                "          persist-credentials: false\n",
                "          persist-credentials: false\n          token: decoy\n",
                1,
            ),
            archive.replace(
                "          persist-credentials: false\n",
                "          persist-credentials: false\n          ssh-key: decoy\n",
                1,
            ),
            archive.replace(
                "          persist-credentials: false\n",
                "          persist-credentials: false\n          clean: false\n",
                1,
            ),
            archive.replace(
                "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1",
                "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1extra # v7.0.1",
                1,
            ),
        ]
        for decoy in decoys:
            mutant_checkout = text.replace(archive, decoy, 1)
            self.assertNotEqual(mutant_checkout, text)
            with self.assertRaises(AssertionError):
                assert_ci_repo_scripts_follow_checkout(mutant_checkout)
        later = text.replace(
            "          persist-credentials: false\n"
            "\n"
            "      - name: Require the archive build and every partition\n",
            "          persist-credentials: false\n"
            "\n"
            "      - name: Replace the workspace\n"
            "        uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
            "        with:\n"
            "          persist-credentials: false\n"
            "          repository: octocat/Hello-World\n"
            "\n"
            "      - name: Require the archive build and every partition\n",
            1,
        )
        self.assertNotEqual(later, text)
        with self.assertRaises(AssertionError):
            assert_ci_repo_scripts_follow_checkout(later)
        for root_path in ("././", ".//", " .// ", ".\\\\"):
            rooted = later.replace(
                "          repository: octocat/Hello-World\n",
                "          repository: octocat/Hello-World\n"
                f"          path: {root_path}\n",
                1,
            )
            self.assertNotEqual(rooted, later)
            with self.assertRaises(AssertionError):
                assert_ci_repo_scripts_follow_checkout(rooted)
        subdir = later.replace(
            "          repository: octocat/Hello-World\n",
            "          repository: octocat/Hello-World\n"
            "          path: elsewhere\n",
            1,
        )
        self.assertNotEqual(subdir, later)
        assert_ci_repo_scripts_follow_checkout(subdir)
        prefixed = text.replace(
            "bash scripts/ci/log-check-inputs.sh pr-rust",
            'bash "$GITHUB_WORKSPACE/scripts/ci/log-check-inputs.sh" pr-rust',
            1,
        )
        self.assertNotEqual(prefixed, text)
        assert_ci_repo_scripts_follow_checkout(prefixed)
        dot_github = text.replace(
            "bash scripts/ci/log-check-inputs.sh windows-full",
            "bash .github/scripts/cache-config.sh",
            1,
        )
        self.assertNotEqual(dot_github, text)
        assert_ci_repo_scripts_follow_checkout(dot_github)
        for rewritten in (
            moved.replace(
                "bash scripts/ci/log-check-inputs.sh pr-rust",
                'bash "$GITHUB_WORKSPACE/scripts/ci/log-check-inputs.sh" pr-rust',
                1,
            ),
            moved.replace(
                "bash scripts/ci/log-check-inputs.sh pr-rust",
                "bash .github/scripts/cache-config.sh",
                1,
            ),
        ):
            with self.assertRaises(AssertionError):
                assert_ci_repo_scripts_follow_checkout(rewritten)

    def test_ci_yml_permissions_stay_contents_read(self) -> None:
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        assert_ci_permissions(text)
        mutant = text.replace(
            "permissions:\n  contents: read\n",
            "permissions:\n  contents: read\n  actions: write\n",
            1,
        )
        with self.assertRaises(AssertionError):
            assert_ci_permissions(mutant)
        job_grant = text.replace(
            "  changes:\n    name: Detect affected crates\n",
            "  changes:\n    permissions:\n      contents: write\n    name: Detect affected crates\n",
            1,
        )
        with self.assertRaises(AssertionError):
            assert_ci_permissions(job_grant)

    def test_ci_yml_run_blocks_have_no_expressions(self) -> None:
        text = (WORKFLOWS / "ci.yml").read_text(encoding="utf-8")
        assert_ci_run_blocks_have_no_expressions(text)
        mutant = text.replace(
            'if [ "$EVENT_NAME" != "pull_request" ]; then',
            'if [ "${{ github.event_name }}" != "pull_request" ]; then',
            1,
        )
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(mutant)
        anchor = "        run: |\n          set -euo pipefail\n"
        token = "name: Test full (${{ matrix.os }})"
        for header in ("|2", "| # note", ">2-", "|- # n", "|2-"):
            moved = text.replace(token, "name: Test full (matrix.os)", 1).replace(
                anchor,
                f"        run: {header}\n          set -euo pipefail\n"
                '          echo "${{ github.sha }}"\n',
                1,
            )
            self.assertEqual(moved.count("${{"), text.count("${{"))
            with self.assertRaises(AssertionError):
                assert_ci_run_blocks_have_no_expressions(moved)
        insertions = [
            '    steps:\n      - run: |\n          echo "${{ github.sha }}"\n',
            '    steps:\n      - run: echo "${{ github.sha }}"\n',
            '    steps:\n      - name: mutant\n        "run": echo "${{ github.sha }}"\n',
            '    steps:\n      - name: mutant\n        run : echo "${{ github.sha }}"\n',
        ]
        for inserted in insertions:
            moved = text.replace(token, "name: Test full (matrix.os)", 1).replace(
                "    steps:\n",
                inserted,
                1,
            )
            self.assertEqual(moved.count("${{"), text.count("${{"))
            with self.assertRaises(AssertionError):
                assert_ci_run_blocks_have_no_expressions(moved)
        for bare in (
            'echo $EVENT_NAME\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'echo ${EVENT_NAME}\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
        ):
            unquoted = text.replace(
                'if [ "$EVENT_NAME" != "pull_request" ]; then',
                bare,
                1,
            )
            with self.assertRaises(AssertionError):
                assert_ci_run_blocks_have_no_expressions(unquoted)
        unquoted_full = text.replace(
            'full="$AW_FULL"\n',
            'full="$AW_FULL"\n          echo $AW_FULL\n',
            1,
        )
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(unquoted_full)
        self.assertEqual(
            ci_watched_use_violations(
                'full="$AW_FULL"\n'
                'y="${EVENT_NAME}"\n'
                '[ "$EVENT_NAME" != "pull_request" ]\n'
                '[ "$full" = "true" ]\n',
                {"AW_FULL", "EVENT_NAME"},
            ),
            [],
        )
        self.assertEqual(
            ci_reparse_bans('full="$AW_FULL"\n[ "$full" = "true" ]\n'),
            [],
        )
        nested = [
            'echo "$(echo $EVENT_NAME)"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'echo "$(echo ${EVENT_NAME})"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            "echo \"$(echo '$EVENT_NAME')\"\n          if [ \"$EVENT_NAME\" != \"pull_request\" ]; then",
            'echo "`echo $EVENT_NAME`"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'eval "echo $EVENT_NAME"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'bash -c "echo $EVENT_NAME"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'sh -c "echo $EVENT_NAME"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'bash -lc "echo $EVENT_NAME"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'sh -lc "echo $EVENT_NAME"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'bash -ec "echo $EVENT_NAME"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'dash -c "echo $EVENT_NAME"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'zsh -c "echo $EVENT_NAME"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'bash --posix -c "echo $EVENT_NAME"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'bash <<< "echo $EVENT_NAME"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'eval echo "$EVENT_NAME"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            "eval $'$EVENT_NAME'\n          if [ \"$EVENT_NAME\" != \"pull_request\" ]; then",
            'cmd="echo $EVENT_NAME"; bash -c "$cmd"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'cmd="$EVENT_NAME"; echo $cmd\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'echo ${x+$EVENT_NAME}\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'echo ${x:-$EVENT_NAME}\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'eval true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'printenv EVENT_NAME\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'n=EVENT_NAME; echo "${!n}"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'declare -n x=EVENT_NAME\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'python3 -c \'import os; os.environ["EVENT_NAME"]\'\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'source /dev/stdin <<< "$(printenv EVENT_NAME)"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'echo ${!n}\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'declare -n x=y\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'local -n x=y\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'typeset -n x=y\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'command eval true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'builtin eval true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'exec bash -c true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'env bash -c true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'xargs bash -c true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'xargs -I {} bash -c true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            '/bin/bash -c true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            '"$SHELL" -c true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'b\\ash -c true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'env | bash\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'echo x | bash -s\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'bash <<< true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'nice bash -c true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'timeout 1 bash -c true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'sudo bash -c true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'source <(printenv)\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'bash <(printenv)\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            '. <(printenv)\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            "ba'sh' -c 'echo hi'\n          if [ \"$EVENT_NAME\" != \"pull_request\" ]; then",
            '"ba"sh -c true\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'env -S "bash -c true"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'env --split-string "bash -c true"\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'python3 -c \'import os; os.system("printenv EVENT_NAME")\'\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'perl -e \'system("printenv EVENT_NAME")\'\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'echo \'import os; os.system("printenv EVENT_NAME")\' | python3\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'printf \'%s\\n\' \'import os; os.system("printenv EVENT_NAME")\' | python3\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            'echo \'system("printenv EVENT_NAME")\' | perl\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            "echo 'printenv EVENT_NAME' > /tmp/aw_evt.sh\n          bash /tmp/aw_evt.sh\n          if [ \"$EVENT_NAME\" != \"pull_request\" ]; then",
            "echo 'printenv EVENT_NAME' > /tmp/aw_evt.sh\n          source /tmp/aw_evt.sh\n          if [ \"$EVENT_NAME\" != \"pull_request\" ]; then",
            "echo 'printenv EVENT_NAME' > /tmp/aw_evt.sh\n          . /tmp/aw_evt.sh\n          if [ \"$EVENT_NAME\" != \"pull_request\" ]; then",
            "echo 'printenv EVENT_NAME' >> /tmp/aw_evt.sh\n          if [ \"$EVENT_NAME\" != \"pull_request\" ]; then",
            "echo 'printenv EVENT_NAME' >| /tmp/aw_evt.sh\n          if [ \"$EVENT_NAME\" != \"pull_request\" ]; then",
        ]
        for bare in nested:
            unquoted = text.replace(
                'if [ "$EVENT_NAME" != "pull_request" ]; then',
                bare,
                1,
            )
            with self.assertRaises(AssertionError):
                assert_ci_run_blocks_have_no_expressions(unquoted)
        sink = 'bash -c "${{ github.event.pull_request.title }}"'
        sinks = [
            text.replace(token, "name: Test full (matrix.os)", 1).replace(
                "          EVENT_NAME: ${{ github.event_name }}\n        run: |\n",
                "          EVENT_NAME: ${{ github.event_name }}\n"
                f"        shell: {sink}\n        run: |\n",
                1,
            ),
            text.replace(token, "name: Test full (matrix.os)", 1).replace(
                "    runs-on: ubuntu-latest\n",
                "    runs-on: ubuntu-latest\n"
                "    defaults:\n      run:\n"
                f"        shell: {sink}\n",
                1,
            ),
            text.replace(token, "name: Test full (matrix.os)", 1).replace(
                "    steps:\n",
                "    steps:\n"
                "      - name: mutant\n"
                "        uses: actions/github-script@0123456789abcdef0123456789abcdef01234567 # v7.0.1\n"
                "        with:\n"
                f'          script: console.log("{sink}")\n',
                1,
            ),
            text.replace(token, "name: Test full (matrix.os)", 1).replace(
                "    steps:\n",
                "    steps:\n"
                "      - name: mutant\n"
                "        uses: actions/github-script@0123456789abcdef0123456789abcdef01234567 # v7.0.1\n"
                "        with:\n"
                f'          Script: console.log("{sink}")\n',
                1,
            ),
            text.replace(token, "name: Test full (matrix.os)", 1).replace(
                "    steps:\n",
                "    steps:\n"
                "      - name: mutant\n"
                "        uses: actions/github-script@0123456789abcdef0123456789abcdef01234567 # v7.0.1\n"
                "        with:\n"
                f'          SCRIPT: console.log("{sink}")\n',
                1,
            ),
            text.replace(token, "name: Test full (matrix.os)", 1).replace(
                "          EVENT_NAME: ${{ github.event_name }}\n        run: |\n",
                "          EVENT_NAME: ${{ github.event_name }}\n"
                f"        Shell: {sink}\n        run: |\n",
                1,
            ),
            text.replace(token, "name: Test full (matrix.os)", 1).replace(
                "    steps:\n",
                "    steps:\n"
                "      - name: mutant\n"
                "        env:\n"
                "          PR_TITLE: ${{ github.event.pull_request.title }}\n"
                "        run: echo $PR_TITLE\n",
                1,
            ),
            text.replace(token, "name: Test full (matrix.os)", 1).replace(
                "    steps:\n",
                "    steps:\n"
                "      - name: mutant\n"
                "        env:\n"
                "          PR_TITLE: ${{ github.event.pull_request.title }}\n"
                '        run: bash -c "$PR_TITLE"\n',
                1,
            ),
        ]
        for moved in sinks:
            self.assertEqual(moved.count("${{"), text.count("${{"))
            with self.assertRaises(AssertionError):
                assert_ci_run_blocks_have_no_expressions(moved)
        workflow_env = text.replace(token, "name: Test full (matrix.os)", 1).replace(
            "  CARGO_TERM_COLOR: always\n",
            "  CARGO_TERM_COLOR: always\n"
            "  PR_TITLE: ${{ github.event.pull_request.title }}\n",
            1,
        ).replace(
            'if [ "$EVENT_NAME" != "pull_request" ]; then',
            'echo $PR_TITLE\n          if [ "$EVENT_NAME" != "pull_request" ]; then',
            1,
        )
        self.assertEqual(workflow_env.count("${{"), text.count("${{"))
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(workflow_env)
        scalar_env = text.replace(
            "        env:\n          EVENT_NAME: ${{ github.event_name }}\n",
            "        env: ${{ fromJSON(github.event.pull_request.body) }}\n",
            1,
        )
        self.assertNotIn("EVENT_NAME:", scalar_env)
        self.assertEqual(scalar_env.count("${{"), text.count("${{"))
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(scalar_env)
        loose = text.replace(
            "          net=0\n"
            "          bash scripts/ci/crate_is_selected.sh aw-net-client || net=$?\n"
            '          if [ "$net" -eq 0 ]; then\n',
            "          if bash scripts/ci/crate_is_selected.sh aw-net-client; then\n",
            1,
        )
        self.assertNotEqual(loose, text)
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(loose)
        prose = text.replace(
            'gate_ok="$GATE_RESULT"',
            'gate="$GATE_RESULT"',
            1,
        ).replace('[ "$gate_ok" = "success" ]', '[ "$gate" = "success" ]', 1)
        self.assertNotEqual(prose, text)
        self.assertIn('echo "No crates changed; fmt gate is sufficient"', prose)
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(prose)
        prose_use = prose.replace(
            'echo "No crates changed; fmt gate is sufficient"',
            "printenv gate",
            1,
        )
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(prose_use)
        shell_surfaces = [
            text.replace(
                "    shell: bash\n",
                "    shell: bash -c 'source <(printenv); exec bash --noprofile --norc -eo pipefail {0}'\n",
                1,
            ),
            text.replace(
                '          EVENT_NAME: ${{ github.event_name }}\n        run: |\n',
                '          EVENT_NAME: ${{ github.event_name }}\n'
                "        shell: bash -c 'echo \"$EVENT_NAME\"' {0}\n"
                "        run: |\n",
                1,
            ),
            text.replace(token, "name: Test full (matrix.os)", 1).replace(
                "    steps:\n",
                "    steps:\n"
                "      - name: mutant\n"
                "        env:\n"
                "          PR_TITLE: ${{ github.event.pull_request.title }}\n"
                "        uses: actions/github-script@0123456789abcdef0123456789abcdef01234567 # v7.0.1\n"
                "        with:\n"
                "          script: console.log(process.env.PR_TITLE)\n",
                1,
            ),
        ]
        for moved in shell_surfaces:
            self.assertEqual(moved.count("${{"), text.count("${{"))
            with self.assertRaises(AssertionError):
                assert_ci_run_blocks_have_no_expressions(moved)
        skipped = text.replace(
            '            echo "crate_is_selected.sh failed: $net" >&2\n'
            '            exit "$net"\n',
            '            echo "not selected"\n',
            1,
        )
        self.assertNotEqual(skipped, text)
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(skipped)
        selected = ROOT / "scripts" / "ci" / "crate_is_selected.sh"
        env = os.environ.copy()
        env["AW_CI_FULL"] = "false"
        env["AW_CI_PACKAGES"] = "aw-net-client,astraweave-llm"
        self.assertEqual(
            subprocess.run(["bash", str(selected), "aw-net-client"], env=env).returncode,
            0,
        )
        self.assertEqual(
            subprocess.run(
                ["bash", str(selected), "astraweave-embeddings"], env=env
            ).returncode,
            1,
        )
        env["AW_CI_FULL"] = "true"
        self.assertEqual(
            subprocess.run(
                ["bash", str(selected), "astraweave-embeddings"], env=env
            ).returncode,
            0,
        )
        self.assertEqual(
            subprocess.run(
                ["bash", str(selected)], env=env, stderr=subprocess.DEVNULL
            ).returncode,
            2,
        )
        self.assertEqual(
            subprocess.run(
                ["bash", str(selected), ""], env=env, stderr=subprocess.DEVNULL
            ).returncode,
            2,
        )
        logged = subprocess.run(
            ["bash", str(ROOT / "scripts" / "ci" / "log-check-inputs.sh"), "pr-rust"],
            env={
                **os.environ,
                "CHANGES_RESULT": "success",
                "GATE_RESULT": "success",
                "LINUX_BUILD_RESULT": "skipped",
                "LINUX_RESULT": "skipped",
                "WINDOWS_RESULT": "skipped",
                "MSRV_RESULT": "skipped",
                "DOCS_ONLY": "true",
                "AW_FULL": "false",
            },
            check=True,
            capture_output=True,
            text=True,
        )
        self.assertEqual(
            logged.stdout,
            "changes=success gate=success linux_build=skipped linux=skipped "
            "windows=skipped msrv=skipped docs_only=true full=false\n",
        )

    def test_ui_trace_names_release_build(self) -> None:
        ui = (ROOT / "docs/architecture/ui.md").read_text(encoding="utf-8")
        release = (WORKFLOWS / "release.yml").read_text(encoding="utf-8")
        assert_ui_trace_names_release_build(ui, release)
        self.assertIn(_CI_RELEASE_UI_PACKAGE, release)
        mutant = ui.replace(
            "The crate is built and tested through the workspace test runs.",
            "The crate is built and tested only through the workspace test runs.",
            1,
        )
        self.assertNotEqual(mutant, ui)
        with self.assertRaises(AssertionError):
            assert_ui_trace_names_release_build(mutant, release)


if __name__ == "__main__":
    unittest.main()
