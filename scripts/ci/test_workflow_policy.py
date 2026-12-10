#!/usr/bin/env python3
"""CI workflow policy checks. Does not call GitHub.

The benchmark-alert test runs that step under pwsh with the Actions runner
wrapper. It does not dispatch a workflow.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
WORKFLOWS = ROOT / ".github" / "workflows"
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
import auto_retry  # noqa: E402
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


BENCHMARK_ALERT_PUBLISH_DIR = "./docs/benchmark_data"
BENCHMARK_ALERT_DESTINATION_DIR = "dashboard/benchmark_data"
BENCHMARK_ALERT_GH_PAGES_STEP = "Deploy dashboard to GitHub Pages"
BENCHMARK_ALERT_PUBLISH_BRANCH = "gh-pages"
PEACEIRIS_GH_PAGES = "peaceiris/actions-gh-pages"
ARCHIVE_BENCHMARK_DASHBOARD = "docs/archive/benchmark_dashboard"
BOOK_DASHBOARD_DIR = "docs/book/dashboard"
BOOK_BENCHMARK_DASHBOARD = "docs/book/dashboard/benchmark_dashboard"
_PAGES_USE_MARKERS = ("gh-pages", "github-pages")
_COPY_COMMANDS = ("cp", "mv", "rsync")
_BRANCH_WORDS = ("if", "elif", "then", "else", "fi")
_COMPOUND_KEYWORDS = frozenset(
    {
        "if",
        "elif",
        "then",
        "else",
        "fi",
        "do",
        "done",
        "for",
        "while",
        "until",
        "case",
        "esac",
        "in",
        "!",
        "{",
        "}",
    }
)
_WORKSPACE_PREFIXES = (
    "${GITHUB_WORKSPACE}/",
    "$GITHUB_WORKSPACE/",
    "GITHUB_WORKSPACE/",
)
_GITHUB_WORKSPACE_EXPR = re.compile(
    r"\$\{\{\s*github\.workspace\s*\}\}",
    re.IGNORECASE,
)
_ECHO_LITERAL = re.compile(r"\$\(\s*echo\s+(?:-[ne]+\s+)?(.+?)\s*\)\Z", re.DOTALL)
_ECHO_BACKTICK = re.compile(r"`\s*echo\s+(?:-[ne]+\s+)?(.+?)\s*`\Z", re.DOTALL)
_PRINTF_LITERAL = re.compile(
    r"\$\(\s*printf\s+(%s|'%s'|\"%s\")\s+('(?:[^']*)'|\"(?:[^\"]*)\"|\S+)\s*\)\Z"
)
_PRINTF_BACKTICK = re.compile(
    r"`\s*printf\s+(%s|'%s'|\"%s\")\s+('(?:[^']*)'|\"(?:[^\"]*)\"|\S+)\s*`"
)
_ECHO_METACHARACTERS = frozenset("$`;&|<>(){}\\")
_TARGET_DIRECTORY_PREFIXES = ("--target-directory=", "--target=")
_ASSIGNMENT_WORD = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)(\+?=)(.*)$", re.DOTALL)
_JAMESIVES_DEPLOY = "github-pages-deploy-action"
_JAMESIVES_FOLDER = "docs/benchmark_data"
_JAMESIVES_TARGET = "dashboard/benchmark_data"
_LIVE_DASHBOARD_DEST = "dashboard/benchmark_dashboard"
_SHELL_STATE_CAP = 32
_REDIRECT_WORDS = frozenset({">", ">>", "<", "<<", "<>", ">&", "<&", ">|", "&>", "&>>"})
_REDIRECT_COMBINED = re.compile(
    r"^(?:&>>|&>|\d*>>|\d*>&|\d*<&|\d*>\||\d*<>|\d*>|\d*<)\S+"
)
_REDIRECT_OP = re.compile(r"^(?:&>>|&>|\d*>>|\d*>&|\d*<&|\d*>\||\d*<>|\d*>|\d*<)$")


def _workflow_document(text: str, *, path: str) -> dict:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise AssertionError(f"{path}: workflow YAML is invalid: {exc}") from exc
    if not isinstance(data, dict):
        raise AssertionError(f"{path}: workflow root is not a mapping")
    return data


def _require_jobs(data: dict, *, path: str) -> dict:
    jobs = data.get("jobs")
    if not isinstance(jobs, dict) or not jobs:
        raise AssertionError(f"{path}: missing jobs")
    return jobs


def _workflow_jobs(text: str, *, path: str) -> dict:
    return _require_jobs(_workflow_document(text, path=path), path=path)


def _step_run_text(step: dict) -> str:
    run = step.get("run", "")
    if isinstance(run, list):
        return "\n".join(str(line) for line in run)
    if isinstance(run, str):
        return run
    if run is None:
        return ""
    return str(run)


def _read_policy_fixture(directory: str, filename: str) -> str:
    fixture = ROOT / "scripts" / "ci" / "testdata" / directory / filename
    try:
        return fixture.read_text(encoding="utf-8")
    except (LookupError, UnicodeError, OSError) as exc:
        raise AssertionError(f"could not read policy fixture {fixture}: {exc}") from exc


def _posix_norm(path: str) -> str:
    parts: list[str] = []
    for part in str(path).replace("\\", "/").split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


def _strip_workspace(token: str) -> str:
    """Drop a workspace root prefix so the remainder is workspace-relative."""
    stripped = _GITHUB_WORKSPACE_EXPR.sub("", token)
    for prefix in _WORKSPACE_PREFIXES:
        if stripped.startswith(prefix):
            # The remainder is workspace-root absolute, under any working directory.
            return "/" + stripped[len(prefix) :]
    return stripped


def _echo_inner(word: str) -> str | None:
    """Inner text of echo or printf when $(...) or backticks are the whole word."""
    match = _ECHO_LITERAL.fullmatch(word)
    if match is None:
        match = _ECHO_BACKTICK.fullmatch(word)
    if match is None:
        return None
    return match.group(1).strip()


def _echo_words(text: str) -> list[str] | None:
    """Literal words of an echo or printf body. None when one word is not literal."""
    words: list[str] = []
    index = 0
    limit = len(text)
    while index < limit and text[index].isspace():
        index += 1
    while index < limit:
        char = text[index]
        if char in "'\"":
            end = text.find(char, index + 1)
            if end < 0:
                return None
            content = text[index + 1 : end]
            if any(item in _ECHO_METACHARACTERS for item in content):
                return None
            words.append(content)
            index = end + 1
        else:
            end = index
            while end < limit and not text[end].isspace():
                end += 1
            token = text[index:end]
            if any(item in _ECHO_METACHARACTERS for item in token):
                return None
            words.append(token)
            index = end
        while index < limit and text[index].isspace():
            index += 1
    return words


def _echo_e_text(text: str) -> str:
    """Interpret the escapes ``echo -e`` applies to a literal word."""
    out: list[str] = []
    index = 0
    while index < len(text):
        if text[index] != "\\" or index + 1 >= len(text):
            out.append(text[index])
            index += 1
            continue
        nxt = text[index + 1]
        mapped = {"n": "\n", "t": "\t", "\\": "\\", "a": "\a", "b": "\b", "f": "\f", "r": "\r", "v": "\v"}.get(nxt)
        if mapped is None:
            out.append(text[index])
            index += 1
            continue
        out.append(mapped)
        index += 2
    return "".join(out)


def _strip_echo_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] in "'\"" and token[-1] == token[0]:
        return token[1:-1]
    return token


def _unwrap_echo_literal(word: str) -> str:
    """Reduce echo or printf of literal words. Leave every other substitution.

    ``echo`` and ``echo -n`` of several literal words join on a space, so a
    later unquoted use field-splits them. ``echo -e`` interprets its escapes.
    ``printf %s`` of one literal word is that word. A metacharacter, an
    unclosed quote, or any other printf format stays as the substitution.
    """
    printf = _PRINTF_LITERAL.fullmatch(word)
    if printf is None:
        printf = _PRINTF_BACKTICK.fullmatch(word)
    if printf is not None:
        return _strip_echo_quotes(printf.group(2))
    inner = _echo_inner(word)
    if inner is None:
        return word
    parts = _echo_words(inner)
    if parts is None:
        chunk = inner
        if len(chunk) >= 2 and chunk[0] in "'\"" and chunk[-1] == chunk[0]:
            chunk = chunk[1:-1]
        if chunk == "" or any(char.isspace() for char in chunk):
            return word
        if any(char in _ECHO_METACHARACTERS for char in chunk):
            return word
        return chunk
    if not parts or all(part == "" for part in parts):
        return word
    text = " ".join(parts)
    if re.search(r"\becho\s+-[ne]*e", word):
        text = " ".join(_echo_e_text(part) for part in parts)
    return text


def _resolve_run_path(token: str, cwd: str) -> str:
    """Resolve one shell word against cwd.

    A relative word is joined onto cwd. A word that begins with ``/`` is
    resolved from the workspace root. A ``$GITHUB_WORKSPACE``,
    ``${GITHUB_WORKSPACE}``, or ``GITHUB_WORKSPACE`` prefix is that root too.
    """
    token = _unwrap_echo_literal(token.strip())
    token = _strip_workspace(token.strip())
    if token.endswith("/*"):
        token = token[:-2]
    slash = token.replace("\\", "/")
    if slash.startswith("/"):
        return _posix_norm(slash)
    cwd_norm = _posix_norm(cwd)
    if not cwd_norm:
        return _posix_norm(slash)
    return _posix_norm(f"{cwd_norm}/{slash}")


def _posix_shell_norm(path: str) -> str:
    """Normalize ``/`` and ``.`` components. A backslash stays in the file name."""
    parts: list[str] = []
    for part in str(path).split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            if parts:
                parts.pop()
            continue
        parts.append(part)
    return "/".join(parts)


def _resolve_shell_operand(token: str, cwd: str) -> str:
    """Resolve one bash operand. Edge whitespace and a kept backslash stay."""
    token = _unwrap_echo_literal(token)
    token = _strip_workspace(token)
    if token.endswith("/*"):
        token = token[:-2]
    if token.startswith("/"):
        return _posix_shell_norm(token)
    cwd_norm = _posix_shell_norm(cwd)
    if not cwd_norm:
        return _posix_shell_norm(token)
    return _posix_shell_norm(f"{cwd_norm}/{token}")


def _glob_escape(char: str) -> str:
    if char in "*?[":
        return "[" + char + "]"
    return char


def _closing_paren(text: str, start: int) -> int:
    """Index of the ``)`` matching the ``(`` at start. Last index when unclosed."""
    depth = 0
    quote: str | None = None
    index = start
    limit = len(text)
    previous = start - 1
    while index < limit:
        if index <= previous:
            raise AssertionError("paren scan did not advance")
        previous = index
        char = text[index]
        if quote is not None:
            if quote == '"' and char == "\\" and index + 1 < limit:
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return max(limit - 1, 0)


def _closing_backtick(text: str, start: int) -> int:
    index = start + 1
    limit = len(text)
    previous = start
    while index < limit:
        if index <= previous:
            raise AssertionError("backtick scan did not advance")
        previous = index
        if text[index] == "\\" and index + 1 < limit:
            index += 2
            continue
        if text[index] == "`":
            return index
        index += 1
    return max(limit - 1, 0)


def _decode_double_quoted(inner: str) -> str:
    """Decode double-quote escapes. A backslash bash keeps stays in the word."""
    out: list[str] = []
    index = 0
    limit = len(inner)
    while index < limit:
        if inner[index] == "\\" and index + 1 < limit:
            nxt = inner[index + 1]
            # Keep \$ and \` escaped so a later parameter scan does not expand
            # a dollar bash already treated as literal inside the quotes.
            if nxt in "$`":
                out.append("\\")
                out.append(nxt)
                index += 2
                continue
            if nxt in "\"\\":
                out.append(nxt)
                index += 2
                continue
            if nxt == "\n":
                index += 2
                continue
        out.append(inner[index])
        index += 1
    return "".join(out)


def _shell_words(command: str) -> list[tuple[str, bool, str | None, bool]]:
    """Words of one command.

    The bool is true when any character was quoted. The third value is a glob
    pattern when an unquoted ``*``, ``?``, or ``[`` remains, and None otherwise.
    The fourth value is true when an unquoted ``~/``, ``~-/``, or ``~+/`` prefix
    starts the word, including when the rest of the word is quoted. A quote
    before that slash leaves the tilde literal. ``$(...)`` and backticks stay
    one word. A quoted ``if``, ``elif``, ``then``, ``else``, or ``fi`` is not
    a reserved word.
    """
    words: list[tuple[str, bool, str | None]] = []
    index = 0
    limit = len(command)
    previous = -1
    while index < limit:
        if index <= previous:
            raise AssertionError("shell word scan did not advance")
        previous = index
        space = index
        space_steps = 0
        space_bound = limit + 1
        while index < limit and command[index].isspace():
            space_steps += 1
            if space_steps > space_bound or index < space:
                raise AssertionError("shell word scan did not advance")
            space = index + 1
            index += 1
        if index >= limit:
            break
        buf: list[str] = []
        glob_buf: list[str] = []
        leading: list[str] = []
        quoted_any = False
        opened_quote = False
        unquoted_glob = False
        quote: str | None = None
        word_at = index
        while index < limit:
            if index < word_at:
                raise AssertionError("shell word scan did not advance")
            word_at = index + 1
            char = command[index]
            if quote is not None:
                if char == quote:
                    quote = None
                else:
                    if quote == "'" and char in "$`":
                        buf.append("\\")
                        glob_buf.append("\\")
                    buf.append(char)
                    glob_buf.append(_glob_escape(char))
                    quoted_any = True
                index += 1
                continue
            if char == "$" and index + 1 < limit and command[index + 1] in "'\"":
                kind = command[index + 1]
                if kind == "'":
                    end = _closing_ansi_quote(command, index + 2)
                    decoded = _ansi_c_decode(command[index + 2 : end])
                    buf.append(decoded)
                    glob_buf.extend(_glob_escape(item) for item in decoded)
                    quoted_any = True
                    opened_quote = True
                    index = end + 1
                    continue
                end = index + 2
                locale_at = index + 1
                while end < limit:
                    if end <= locale_at:
                        raise AssertionError("shell word scan did not advance")
                    locale_at = end
                    if command[end] == "\\" and end + 1 < limit:
                        end += 2
                        continue
                    if command[end] == '"':
                        break
                    end += 1
                inner = _decode_double_quoted(
                    command[index + 2 : end if end < limit else limit]
                )
                buf.append(inner)
                glob_buf.extend(_glob_escape(item) for item in inner)
                quoted_any = True
                opened_quote = True
                index = end + 1 if end < limit else limit
                continue
            if char in "'\"":
                quote = char
                opened_quote = True
                index += 1
                continue
            if char.isspace():
                break
            if char == "$" and index + 1 < limit and command[index + 1] == "(":
                end = _closing_paren(command, index + 1)
                chunk = command[index : end + 1]
                buf.append(chunk)
                glob_buf.extend(_glob_escape(item) for item in chunk)
                opened_quote = True
                index = end + 1
                continue
            if char == "`":
                end = _closing_backtick(command, index)
                chunk = command[index : end + 1]
                buf.append(chunk)
                glob_buf.extend(_glob_escape(item) for item in chunk)
                opened_quote = True
                index = end + 1
                continue
            buf.append(char)
            glob_buf.append(char)
            if not opened_quote:
                leading.append(char)
            if char in "*?[":
                unquoted_glob = True
            index += 1
        if not buf and not quoted_any:
            continue
        pattern = "".join(glob_buf) if unquoted_glob else None
        words.append(
            (
                "".join(buf),
                quoted_any,
                pattern,
                _tilde_prefix_open("".join(leading), opened_quote),
            )
        )
    return words


def _tilde_prefix_open(leading: str, opened_quote: bool) -> bool:
    """True when an unquoted tilde prefix should expand.

    ``~/"path"`` and ``A=~/"path"`` expand. ``~"/path"`` and ``"~/path"`` stay
    literal. A bare ``~``, ``~-``, or ``~+`` expands only when a quote does
    not follow it. The check looks at the text after ``name=`` when the word
    is an assignment.
    """
    body = leading.split("=", 1)[1] if "=" in leading else leading
    if body.startswith(("~/", "~-/", "~+/")):
        return True
    if opened_quote:
        return False
    return body in ("~", "~-", "~+")


def _redirect_operator_end(text: str, index: int, current: str) -> int:
    """End index of a redirection operator that contains ``&`` or ``|``.

    ``index`` points at that ``&`` or ``|``. The return is ``index`` when the
    character is a command separator instead.
    """
    if index >= len(text) or text[index] not in "&|":
        return index
    nxt = text[index + 1] if index + 1 < len(text) else ""
    if text[index] == "&" and nxt == "&":
        return index
    if text[index] == "|" and nxt == "|":
        return index
    stripped = current.rstrip(" \t")
    space = max(stripped.rfind(" "), stripped.rfind("\t"), stripped.rfind("\n"))
    tail = stripped[space + 1 :] if stripped else ""
    starts = False
    if text[index] == "&" and (tail.endswith(">") or nxt == ">"):
        starts = True
    elif text[index] == "|" and tail.endswith(">"):
        starts = True
    elif text[index] == "|" and nxt == "&":
        return index
    if not starts:
        return index
    end = index + 1
    if text[index] == "&" and nxt == ">":
        end = index + 2
        if end < len(text) and text[end] == ">":
            end += 1
    previous_end = index
    redirect_steps = 0
    redirect_bound = len(text) + 1
    while end < len(text) and text[end] not in " \t\n;&|":
        redirect_steps += 1
        if redirect_steps > redirect_bound or end <= previous_end:
            raise AssertionError("redirect scan did not advance")
        previous_end = end
        end += 1
    return end


def _split_shell_commands(run_text: str) -> list[tuple[str, bool, bool, bool]]:
    """Split on newline, `;`, `&&`, `||`, `|`, and a single `&`.

    A redirection operator that contains ``&`` or ``|`` is not a separator.

    The second bool is true when a directory change in that command stays in
    effect for the next command. Newline, `;`, `&&`, and `||` carry it. A
    single `|` and a single `&` do not. `&&` and `||` are one operator even
    when the next command is flush against them. The third bool is true when
    this command sits before `||`, or before `&&` and another command follows,
    so a `cd` or `pushd` in it may leave the earlier directory in place. The
    fourth bool is true when this command follows `&&` or `||`, so it may not
    run. A backslash immediately before a newline continues the command. The
    scan raises if the index does not advance.
    """
    pieces: list[tuple[str, bool, str]] = []
    current: list[str] = []
    quote: str | None = None
    index = 0
    previous = -1
    while index < len(run_text):
        if index <= previous:
            raise AssertionError("shell split did not advance")
        previous = index
        char = run_text[index]
        if quote is not None:
            if (
                quote == '"'
                and char == "\\"
                and index + 1 < len(run_text)
                and run_text[index + 1] == "\n"
            ):
                index += 2
                continue
            current.append(char)
            if char == quote:
                quote = None
            index += 1
            continue
        if char in ("'", '"'):
            quote = char
            current.append(char)
            index += 1
            continue
        if char == "$" and index + 1 < len(run_text) and run_text[index + 1] == "'":
            current.append("$'")
            index += 2
            ansi_at = index - 1
            while index < len(run_text):
                if index <= ansi_at:
                    raise AssertionError("shell split did not advance")
                ansi_at = index
                if run_text[index] == "\\" and index + 1 < len(run_text):
                    current.append(run_text[index : index + 2])
                    index += 2
                    continue
                current.append(run_text[index])
                if run_text[index] == "'":
                    index += 1
                    break
                index += 1
            continue
        if char == "\\" and index + 1 < len(run_text) and run_text[index + 1] == "\n":
            index += 2
            continue
        if char in ("|", "&"):
            redirect_end = _redirect_operator_end(run_text, index, "".join(current))
            if redirect_end > index:
                current.append(run_text[index:redirect_end])
                index = redirect_end
                continue
            doubled = index + 1 < len(run_text) and run_text[index + 1] == char
            # && and || run in the current shell. A single | is a pipeline
            # and a single & backgrounds the command. One advance consumes the
            # operator, so the next character stays in the following command
            # when there is no space.
            carry = doubled
            separator = "or" if char == "|" and doubled else "and" if doubled else "break"
            index += 2 if doubled else 1
            pieces.append(("".join(current), carry, separator))
            current = []
            continue
        if char in ("\n", ";"):
            pieces.append(("".join(current), True, "seq"))
            current = []
            index += 1
            continue
        current.append(char)
        index += 1
    pieces.append(("".join(current), True, "end"))
    kept = [
        (command.strip(), carry, separator)
        for command, carry, separator in pieces
        if command.strip()
    ]
    commands: list[tuple[str, bool, bool, bool]] = []
    follows = False
    for position, (command, carry, separator) in enumerate(kept):
        later = position + 1 < len(kept)
        may_fail = separator == "or" or (separator == "and" and later)
        commands.append((command, carry, may_fail, follows))
        follows = separator in ("and", "or")
    return commands


def _leading_redirect_span(words: list[str], index: int) -> int:
    """Words used by a leading redirection at index. Zero when there is none.

    A file-descriptor operator such as ``2>`` takes the next word as its target.
    """
    word = words[index]
    if word in _REDIRECT_WORDS or _REDIRECT_OP.fullmatch(word):
        return 2 if index + 1 < len(words) else 1
    if _REDIRECT_COMBINED.fullmatch(word):
        return 1
    return 0


def _command_body(words: list[str], quoted: list[bool] | None = None) -> list[str]:
    """Drop leading branch words, `{` group tokens, redirections, and `command`.

    `if`, `elif`, `then`, `else`, `fi`, `do`, `done`, `for`, `while`,
    `until`, `case`, `esac`, `in`, `!`, `{`, and `}` are skipped when the
    word is unquoted, so a copy or directory change after `then` or `do` is
    read. A quoted reserved word stays in place. A leading redirection is
    skipped before `cd`, `pushd`, `popd`, and a copy. `command` or `builtin`
    is skipped even when the word is quoted. `command` followed by an option
    stays in place. Brace expansion is one word and stays in place. A
    parenthesized subshell is not removed. The scan raises if the index does
    not advance.
    """
    if quoted is None:
        quoted = [False] * len(words)
    index = 0
    limit = len(words)
    previous = -1
    while index < limit:
        if index <= previous:
            raise AssertionError("command scan did not advance")
        previous = index
        if not quoted[index] and words[index] in _COMPOUND_KEYWORDS:
            index += 1
            continue
        if not quoted[index]:
            span = _leading_redirect_span(words, index)
            if span:
                index += span
                continue
        if (
            words[index] in ("command", "builtin")
            and index + 1 < limit
            and not words[index + 1].startswith("-")
        ):
            index += 1
            continue
        break
    return words[index:]


def _directory_update(words: list[str], current: str, stack: list[str]) -> str | None:
    """Return the cwd after cd, pushd, or popd. None when the command is not one of those.

    cd and pushd use the second word. An option in the pushd word is not a
    directory. popd pops the directory stack and does not read a directory word.
    """
    command = words[0]
    if command == "popd":
        if stack:
            return stack.pop()
        return current
    if command == "cd":
        if len(words) > 1:
            return _resolve_shell_operand(words[1], current)
        return current
    if command == "pushd":
        if len(words) > 1 and not words[1].startswith("-"):
            stack.append(current)
            return _resolve_shell_operand(words[1], current)
        return current
    return None


def _has_glob(word: str) -> bool:
    return any(char in word for char in "*?[")


def _glob_directories(word: str, current: str, state: _ShellState | None = None) -> list[str]:
    """Directories under the repo that match one cd or pushd word."""
    if word.startswith("/") or (state is not None and state.noglob):
        return []
    logical = _resolve_shell_operand(word, current)
    if not logical or logical.startswith("/"):
        return []
    extglob = state.extglob if state is not None else False
    nocase = state.nocaseglob if state is not None else False
    found: list[str] = []
    for rel in _glob_repo(logical, extglob=extglob, nocase=nocase):
        if (ROOT / rel).is_dir():
            found.append(rel)
    return found


def _copy_dest_ready(path: str) -> bool:
    """True when a multi-source ``cp`` can write into ``path``.

    The built book is not in the source tree. ``docs/book/dashboard`` is still
    the directory the pages publishers and the bash comparison harness use.
    """
    if path == BOOK_DASHBOARD_DIR:
        return True
    return _repo_dir(path)


def _repo_dir(logical: str) -> bool:
    if not logical or logical.startswith("/"):
        return False
    candidate = (ROOT / logical).resolve()
    try:
        candidate.relative_to(ROOT.resolve())
    except ValueError:
        return False
    return candidate.is_dir()


def _cd_uses_cdpath(word: str, env: dict[str, str]) -> bool:
    if "CDPATH" not in env or not word or word == "-":
        return False
    if word.startswith("/") or word.startswith(".") or "/" in word:
        return False
    return True


def _cdpath_directory(operand: str, cwd: str, cdpath: str) -> str | None:
    """Directory bash selects for a slash-free cd operand when CDPATH is set."""
    for entry in cdpath.split(":"):
        base = cwd if entry == "" else _resolve_run_path(entry, cwd)
        candidate = _posix_norm(f"{base}/{operand}" if base else operand)
        if _repo_dir(candidate):
            return candidate
    local = _resolve_run_path(operand, cwd)
    if _repo_dir(local):
        return local
    return None


def _directory_outcomes(
    rest: list[str],
    quoted: list[bool],
    globs: list[str | None],
    state: _ShellState,
    tilde: list[bool] | None = None,
) -> list[tuple[str, tuple[str, ...]]] | None:
    """Directories one cd, pushd, or popd can leave in place.

    A word with an unquoted ``*``, ``?``, or ``[`` that matches exactly one
    directory uses that directory. A quoted metacharacter stays literal. More
    than one match returns None. The caller keeps the earlier state. While
    errexit is on, an unconditional failure runs no later command in that state.
    ``$(echo ...)`` and backtick echo of one literal path are reduced first
    when that substitution is the whole word.
    """
    words = list(rest)
    pattern = globs[1] if len(globs) > 1 else None
    env = dict(state.env)
    if len(words) > 1:
        original = words[1]
        word_quoted = quoted[1] if len(quoted) > 1 else False
        tilde_open = (tilde or [False])[1] if tilde and len(tilde) > 1 else False
        if tilde_open or (not word_quoted and _known_tilde(original)):
            original = _expand_tilde_word(
                original,
                home=env.get("HOME", ""),
                oldpwd=state.oldpwd,
                oldpwd_set=state.oldpwd_set,
                cwd=state.cwd,
            )
        expanded = _unwrap_echo_literal(
            _expand_assigned_word(original, env, state.positionals)
        )
        if expanded != words[1]:
            words[1] = expanded
            if word_quoted or not (
                _has_glob(expanded) or (state.extglob and _has_extglob(expanded))
            ):
                pattern = None
            else:
                pattern = expanded
        elif (
            not word_quoted
            and state.extglob
            and _has_extglob(words[1])
            and not pattern
        ):
            pattern = words[1]
    word = words[1] if len(words) > 1 else ""
    command = words[0] if words else ""
    if command == "cd" and not word and env.get("HOME", ""):
        return [(_resolve_run_path(env["HOME"], state.cwd), tuple(state.stack))]
    if command == "pushd" and len(word) > 1 and word[0] == "+" and word[1:].isdigit():
        rotated = _pushd_rotation(state.cwd, tuple(state.stack), int(word[1:]))
        if rotated is None:
            return None
        return [rotated]
    if command == "cd" and word == "-":
        if not state.oldpwd_set:
            return None
        return [(state.oldpwd, tuple(state.stack))]
    if command == "cd" and _cd_uses_cdpath(word, env):
        found = _cdpath_directory(word, state.cwd, env["CDPATH"])
        if found is None:
            return None
        return [(found, tuple(state.stack))]
    if (
        command in ("cd", "pushd")
        and pattern
        and not (command == "pushd" and word.startswith("-"))
    ):
        matches = _glob_directories(pattern, state.cwd, state)
        if len(matches) > 1:
            return None
        if len(matches) == 1:
            stack = list(state.stack)
            if command == "pushd":
                stack.append(state.cwd)
            return [(matches[0], tuple(stack))]
    stack = list(state.stack)
    updated = _directory_update(words, state.cwd, stack)
    cwd = state.cwd if updated is None else updated
    return [(cwd, tuple(stack))]


def _next_errexit(words: list[str], quoted: list[bool], enabled: bool) -> bool:
    """Errexit after a set command. Other commands leave it unchanged.

    ``+e``, ``-e``, ``+o errexit``, and ``-o errexit`` apply when the option
    word is quoted. ``set --`` ends option scanning. An assignment,
    ``builtin``, ``command``, or ``eval`` may stand in front of ``set``. A
    following word that itself starts with ``+`` or ``-`` is not the name of
    ``-o``.
    """
    if not words:
        return enabled
    index = 0
    previous = -1
    limit = len(words)
    while index < limit:
        if index <= previous:
            raise AssertionError("errexit scan did not advance")
        previous = index
        if _ASSIGNMENT_WORD.match(words[index]):
            index += 1
            continue
        if (
            words[index] in ("builtin", "command", "eval")
            and index + 1 < limit
            and not words[index + 1].startswith("-")
        ):
            index += 1
            continue
        break
    if index >= limit or words[index] != "set":
        return enabled
    index += 1
    while index < limit:
        if index <= previous:
            raise AssertionError("errexit scan did not advance")
        previous = index
        arg = words[index]
        if arg == "--":
            break
        if arg in ("+o", "-o"):
            nxt = words[index + 1] if index + 1 < limit else ""
            if nxt and nxt[0] not in "+-":
                if nxt == "errexit":
                    enabled = arg == "-o"
                index += 2
                continue
            index += 1
            continue
        if len(arg) >= 2 and arg[0] in "+-" and arg[1:].isalpha() and "e" in arg[1:]:
            enabled = arg[0] == "-"
        index += 1
    return enabled


def _command_basename(word: str) -> str:
    return word.replace("\\", "/").rsplit("/", 1)[-1]


def _recordable_assignment(value: str) -> bool:
    """False when a backtick or an unexpanded ``$name`` remains.

    A single-quoted dollar is stored escaped, so eval and trap can parse it
    again. An unescaped ``$`` is not stored.
    """
    if "`" in value:
        return False
    index = 0
    limit = len(value)
    previous = -1
    while index < limit:
        if index <= previous:
            raise AssertionError("assignment scan did not advance")
        previous = index
        if value[index] == "\\" and index + 1 < limit and value[index + 1] in "$`":
            index += 2
            continue
        if value[index] == "$":
            return False
        index += 1
    return True


def _lookup_parameter(
    name: str, env: dict[str, str], positionals: tuple[str, ...]
) -> str | None:
    """Value of one parameter. None leaves the original token in the word.

    ``$GITHUB_WORKSPACE`` with no assignment is the workspace root. An unset
    positional stays written out, so a word the shell did not set is unchanged.
    """
    if name.isdigit():
        number = int(name)
        if number <= 0 or number > len(positionals):
            return None
        return positionals[number - 1]
    if name == "GITHUB_WORKSPACE" and name not in env:
        return ""
    if name in env:
        return env[name]
    return None


def _expand_parameters(
    word: str,
    env: dict[str, str],
    positionals: tuple[str, ...] = (),
    depth: int = 0,
) -> str:
    """Expand ``$name``, ``${name}``, ``$n``, and ``${n}`` in one word.

    ``$10`` is ``$1`` followed by ``0``. ``${10}`` is positional 10. More text
    after the parameter stays in the word. ``$(...)`` and backticks stay in
    place. A value that still holds a parameter is expanded again. The scan
    raises if its index does not advance.
    """
    if depth > 8 or "$" not in word:
        return word
    out: list[str] = []
    index = 0
    limit = len(word)
    changed = False
    previous = -1
    steps = 0
    while index < limit:
        steps += 1
        if steps > limit + 1 or index <= previous:
            raise AssertionError("parameter scan did not advance")
        previous = index
        char = word[index]
        if char == "\\" and index + 1 < limit and word[index + 1] in "$`":
            # Keep the escape. A single-quoted dollar is not a workspace prefix.
            out.append("\\")
            out.append(word[index + 1])
            index += 2
            continue
        if char == "$" and index + 1 < limit and word[index + 1] == "(":
            end = _closing_paren(word, index + 1)
            out.append(word[index : end + 1])
            index = end + 1
            continue
        if char == "`":
            end = _closing_backtick(word, index)
            out.append(word[index : end + 1])
            index = end + 1
            continue
        if char == "$" and index + 1 < limit:
            nxt = word[index + 1]
            if nxt == "{":
                close = word.find("}", index + 2)
                name = word[index + 2 : close] if close > index + 2 else ""
                if name.isidentifier() or name.isdigit():
                    value = _lookup_parameter(name, env, positionals)
                    if value is None:
                        out.append(word[index : close + 1])
                    else:
                        out.append(value)
                        changed = True
                    index = close + 1
                    continue
            if nxt.isdigit():
                value = _lookup_parameter(nxt, env, positionals)
                if value is None:
                    out.append(word[index : index + 2])
                else:
                    out.append(value)
                    changed = True
                index += 2
                continue
            if nxt.isalpha() or nxt == "_":
                end = index + 2
                previous_end = index + 1
                name_steps = 0
                name_bound = limit + 1
                while end < limit and (word[end].isalnum() or word[end] == "_"):
                    name_steps += 1
                    if name_steps > name_bound or end <= previous_end:
                        raise AssertionError("parameter scan did not advance")
                    previous_end = end
                    end += 1
                name = word[index + 1 : end]
                value = _lookup_parameter(name, env, positionals)
                if value is None:
                    out.append(word[index:end])
                else:
                    out.append(value)
                    changed = True
                index = end
                continue
        out.append(char)
        index += 1
    expanded = "".join(out)
    if changed and expanded != word:
        return _expand_parameters(expanded, env, positionals, depth + 1)
    return expanded


def _expand_assignment_value(
    value: str, env: dict[str, str], positionals: tuple[str, ...]
) -> str:
    """Expand parameters and a workspace prefix in an assignment value.

    A colon separates ``CDPATH`` entries. Each entry is expanded on its own.
    """
    expanded = _expand_parameters(value, env, positionals)
    parts = [
        _strip_workspace(part) if part else "" for part in expanded.split(":")
    ]
    return ":".join(parts)


def _expand_assigned_word(
    word: str, env: dict[str, str], positionals: tuple[str, ...] = ()
) -> str:
    """Expand parameters in a directory or copy word, including a stored value.

    A whole-word ``$name`` or ``${name}`` is included, and so is a parameter
    with more text in the same word. A stored value that holds a parameter is
    expanded again.
    """
    return _expand_parameters(word, env, positionals)


def _reparse_expansion(text: str) -> str:
    """Turn a stored single-quoted dollar into syntax for eval or trap.

    The word scanner keeps that dollar escaped so a later ordinary word does
    not expand it. eval and trap parse the value again, the way bash does.
    """
    return text.replace("\\$", "$").replace("\\`", "`")


def _expand_tilde_word(
    word: str,
    *,
    home: str,
    oldpwd: str,
    oldpwd_set: bool,
    cwd: str,
) -> str:
    """Expand a leading ``~``, ``~-``, or ``~+``, including a slash prefix."""
    if word == "~" or word.startswith("~/"):
        if not home:
            return word
        suffix = word[1:]
        return home + suffix if suffix else home
    if word == "~-" or word.startswith("~-/"):
        if not oldpwd_set:
            return word
        suffix = word[2:]
        if not suffix:
            return "/" + oldpwd if oldpwd else "/"
        return "/" + _posix_norm(f"{oldpwd}{suffix}")
    if word == "~+" or word.startswith("~+/"):
        suffix = word[2:]
        if not suffix:
            return "/" + cwd if cwd else "/"
        return "/" + _posix_norm(f"{cwd}{suffix}")
    return word


def _known_tilde(word: str) -> bool:
    """True for ``~``, ``~-``, ``~+``, and a slash immediately after one of those."""
    return (
        word == "~"
        or word.startswith("~/")
        or word == "~-"
        or word.startswith("~-/")
        or word == "~+"
        or word.startswith("~+/")
    )


def _pushd_rotation(
    cwd: str, stack: tuple[str, ...], count: int
) -> tuple[str, tuple[str, ...]] | None:
    """Rotate the directory stack the way ``pushd +N`` does.

    Index 0 is the current directory. None when ``N`` is past the end of the
    stack, which is how bash fails that rotation.
    """
    dirs = [cwd, *reversed(stack)]
    if count < 0 or count >= len(dirs):
        return None
    if count == 0:
        return cwd, stack
    rotated = dirs[count:] + dirs[:count]
    return rotated[0], tuple(reversed(rotated[1:]))


def _path_from_copy_word(command: str, word: str) -> str | None:
    """Path argument of a copy command, including cp/mv --target-directory= and --target=."""
    if command in ("cp", "mv"):
        for prefix in _TARGET_DIRECTORY_PREFIXES:
            if word.startswith(prefix):
                return word[len(prefix) :]
    if word.startswith("-"):
        return None
    return word


def _run_paths(run_text: str, cwd: str) -> list[str]:
    """Paths copied by cp, mv, or rsync, after cd, pushd, popd, and working-directory.

    The copy command is the basename of the command word. A leading command
    or builtin word is skipped before cd, pushd, popd, and a copy, including
    when that word is quoted, and so is a leading
    { group token. A leading redirection is skipped the same way, including a
    file-descriptor redirection and more than one redirection. A leading
    if, elif, then, else, or fi is skipped when the word is unquoted, so a
    copy or directory change in that branch is read, including when it shares
    the command with then or else. A quoted reserved word stays in place. A
    cd, pushd, popd, or assignment-only command inside an if compound is kept
    together with the state from before that command. A cd or pushd before ||,
    or before && when another command follows, keeps the earlier directory
    beside the new one. A command after && or ||, including an assignment-only
    command, may not run, so the earlier state is kept beside the new one.
    set +e, set "+e", set +o errexit, and set -o errexit change errexit,
    including when the option word is quoted. An assignment, builtin, command,
    or eval prefix may stand in front of set. A set inside an if compound or
    after && or || keeps the earlier errexit beside the new one. set +e does
    the same for a later cd or pushd until set -e. A later copy is checked
    against each of those states. An unconditional cd, pushd, popd, or
    assignment still replaces the state. A relative word is joined onto the
    current directory. A word that begins with / is resolved from the workspace
    root. A cd or pushd directory word with an unquoted *, ?, or [ that matches
    exactly one directory uses that directory. A quoted metacharacter stays
    literal. More than one match fails that directory change and keeps earlier
    copies. While errexit is on, later commands in that state do not run.
    Distinct states
    are capped at 32, and passing that cap raises. A leading command or builtin
    word is skipped even when it is quoted. command followed by an option is
    left in place. A leading NAME=value is skipped. An assignment-only command
    expands a workspace prefix and a stored parameter in the value, then stores
    it when no unexpanded $name and no backtick remain. A single-quoted dollar
    is stored escaped.     A later copy word that is $name, ${name},
    $n, or ${n} uses that value, including a one-character name and more text
    in the same word. An unquoted expansion splits on space, tab, and newline,
    including a function argument. A quoted expansion stays one field. An
    unquoted operand is pathname-expanded after that split, including a
    function argument. A quoted operand stays literal. set stores operands
    that do not start with - or +.
    echo, or echo -n, of one literal path is reduced when $(...) or backticks
    are the whole word, including an assignment value. The assignment scan raises if its index does not advance.
    """
    paths: list[str] = []
    for state in _shell_states(run_text, cwd):
        paths.extend(state.paths)
    return paths


class _ShellState:
    """Cwd, directory stack, assignments, copy paths, and errexit still in play."""

    def __init__(
        self,
        cwd: str,
        stack: tuple[str, ...],
        env: tuple[tuple[str, str], ...],
        paths: list[str],
        errexit: bool = True,
        oldpwd: str = "",
        positionals: tuple[str, ...] = (),
        expand_aliases: bool = False,
        aliases: tuple[tuple[str, str], ...] = (),
        exit_trap: str | None = None,
        stopped: bool = False,
        oldpwd_set: bool = False,
        unmodeled: str = "",
        noglob: bool = False,
        extglob: bool = False,
        nocaseglob: bool = False,
        path_globs: list[bool] | None = None,
        path_live: list[bool] | None = None,
    ) -> None:
        self.cwd = cwd
        self.stack = stack
        self.env = env
        self.paths = paths
        self.errexit = errexit
        self.oldpwd = oldpwd
        self.positionals = positionals
        self.expand_aliases = expand_aliases
        self.aliases = aliases
        self.exit_trap = exit_trap
        self.stopped = stopped
        self.oldpwd_set = oldpwd_set
        self.unmodeled = unmodeled
        self.noglob = noglob
        self.extglob = extglob
        self.nocaseglob = nocaseglob
        self.path_globs = list(path_globs) if path_globs is not None else [False] * len(paths)
        self.path_live = list(path_live) if path_live is not None else [True] * len(self.paths)


def _clone_state(
    state: _ShellState,
    *,
    cwd: str | None = None,
    stack: tuple[str, ...] | None = None,
    env: tuple[tuple[str, str], ...] | None = None,
    paths: list[str] | None = None,
    errexit: bool | None = None,
    oldpwd: str | None = None,
    positionals: tuple[str, ...] | None = None,
    expand_aliases: bool | None = None,
    aliases: tuple[tuple[str, str], ...] | None = None,
    exit_trap: str | None = None,
    exit_trap_set: bool = False,
    stopped: bool | None = None,
    oldpwd_set: bool | None = None,
    unmodeled: str | None = None,
    noglob: bool | None = None,
    extglob: bool | None = None,
    nocaseglob: bool | None = None,
    path_globs: list[bool] | None = None,
    path_live: list[bool] | None = None,
) -> _ShellState:
    return _ShellState(
        state.cwd if cwd is None else cwd,
        state.stack if stack is None else stack,
        state.env if env is None else env,
        list(state.paths) if paths is None else list(paths),
        state.errexit if errexit is None else errexit,
        state.oldpwd if oldpwd is None else oldpwd,
        state.positionals if positionals is None else positionals,
        state.expand_aliases if expand_aliases is None else expand_aliases,
        state.aliases if aliases is None else aliases,
        state.exit_trap if not exit_trap_set else exit_trap,
        state.stopped if stopped is None else stopped,
        state.oldpwd_set if oldpwd_set is None else oldpwd_set,
        state.unmodeled if unmodeled is None else unmodeled,
        state.noglob if noglob is None else noglob,
        state.extglob if extglob is None else extglob,
        state.nocaseglob if nocaseglob is None else nocaseglob,
        list(state.path_globs) if path_globs is None else list(path_globs),
        list(state.path_live) if path_live is None else list(path_live),
    )


def _opening_depth(
    words: list[str],
    body: list[str],
    depth: int,
    quoted: list[bool] | None = None,
) -> int:
    """Count unquoted if and fi in the prefix _command_body removed.

    A quoted if or fi is not counted. A body that is not that prefix's suffix
    is treated as conditional.
    """
    if quoted is None:
        quoted = [False] * len(words)
    if words[len(words) - len(body) :] == body:
        cut = len(words) - len(body)
        prefix = words[:cut]
        prefix_quoted = quoted[:cut]
    else:
        prefix = words
        prefix_quoted = quoted
        depth += 1
    for word, is_quoted in zip(prefix, prefix_quoted):
        if is_quoted:
            continue
        if word == "if":
            depth += 1
        elif word == "fi" and depth > 0:
            depth -= 1
    return depth


def _stored_env(
    env: tuple[tuple[str, str], ...],
    assignments: list[tuple[str, str, bool]],
    positionals: tuple[str, ...] = (),
    quoted: list[bool] | None = None,
    *,
    oldpwd: str = "",
    oldpwd_set: bool = False,
    cwd: str = "",
    tilde: list[bool] | None = None,
) -> tuple[tuple[str, str], ...]:
    """Store assignment values. ``+=`` appends to the stored value.

    An unquoted ``~``, ``~-``, or ``~+`` expands when the value is stored. A
    partially quoted ``~/`` prefix expands too. A quoted assignment keeps that
    tilde. ``echo``, ``echo -n``, ``echo -e``, and ``printf %s`` of literal
    words are reduced. Several echo words join on a space. ``echo`` or ``echo -n`` of one literal
    path is reduced before the recordable check. An unexpanded ``$name`` or a
    backtick is not stored. A single-quoted dollar is kept escaped so a later
    ordinary word does not expand it.
    """
    updated = dict(env)
    flags = list(quoted or [])
    tilde_flags = list(tilde or [])
    if len(flags) < len(assignments):
        flags.extend([False] * (len(assignments) - len(flags)))
    if len(tilde_flags) < len(assignments):
        tilde_flags.extend([False] * (len(assignments) - len(tilde_flags)))
    for index, (name, value, append) in enumerate(assignments):
        if tilde_flags[index] or (not flags[index] and _known_tilde(value)):
            value = _expand_tilde_word(
                value,
                home=updated.get("HOME", ""),
                oldpwd=oldpwd,
                oldpwd_set=oldpwd_set,
                cwd=cwd,
            )
        value = _unwrap_echo_literal(value)
        expanded = _expand_assignment_value(value, updated, positionals)
        if append:
            expanded = updated.get(name, "") + expanded
        if _recordable_assignment(expanded):
            updated[name] = expanded
        else:
            updated.pop(name, None)
    return tuple(sorted(updated.items()))


def _split_ifs_fields(text: str) -> list[str]:
    """Split an unquoted expansion on space, tab, and newline."""
    if text == "":
        return []
    return [part for part in re.split(r"[ \t\n]+", text) if part]


def _component_regex(part: str, *, extglob: bool, nocase: bool) -> re.Pattern[str]:
    """One pathname component, including POSIX classes and optional extglob."""
    classes = {
        "[:alpha:]": "A-Za-z",
        "[:alnum:]": "A-Za-z0-9",
        "[:digit:]": "0-9",
        "[:lower:]": "a-z",
        "[:upper:]": "A-Z",
        "[:word:]": "A-Za-z0-9_",
        "[:space:]": r" \t\r\n\f\v",
        "[:blank:]": r" \t",
    }
    out: list[str] = []
    index = 0
    limit = len(part)
    while index < limit:
        char = part[index]
        if extglob and char in "*+?@!" and index + 1 < limit and part[index + 1] == "(":
            close = part.find(")", index + 2)
            if close > index:
                body = part[index + 2 : close]
                options = "|".join(
                    _component_regex(piece, extglob=True, nocase=nocase).pattern
                    for piece in body.split("|")
                )
                if char == "*":
                    out.append(f"(?:{options})*")
                elif char == "+":
                    out.append(f"(?:{options})+")
                elif char == "?":
                    out.append(f"(?:{options})?")
                elif char == "@":
                    out.append(f"(?:{options})")
                else:
                    out.append(f"(?!{options})[^/]*")
                index = close + 1
                continue
        if char == "*":
            out.append("[^/]*")
            index += 1
            continue
        if char == "?":
            out.append("[^/]")
            index += 1
            continue
        if char == "[":
            end = index + 1
            if end < limit and part[end] in "!^":
                end += 1
            if end < limit and part[end] == "]":
                end += 1
            while end < limit:
                if part.startswith("[:", end):
                    stop = part.find(":]", end)
                    if stop < 0:
                        break
                    end = stop + 2
                    continue
                if part[end] == "]":
                    break
                end += 1
            if end < limit and part[end] == "]":
                body = part[index + 1 : end]
                negate = body[:1] in "!^"
                if negate:
                    body = body[1:]
                translated: list[str] = []
                cursor = 0
                while cursor < len(body):
                    if body.startswith("[:", cursor):
                        stop = body.find(":]", cursor)
                        if stop > cursor:
                            key = body[cursor : stop + 2]
                            translated.append(classes.get(key, ""))
                            cursor = stop + 2
                            continue
                    translated.append(re.escape(body[cursor]))
                    cursor += 1
                piece = "".join(translated)
                out.append(f"[{'^' if negate else ''}{piece}]")
                index = end + 1
                continue
        out.append(re.escape(char))
        index += 1
    flags = re.IGNORECASE if nocase else 0
    return re.compile("".join(out), flags)


def _glob_repo(logical: str, *, extglob: bool, nocase: bool) -> list[str]:
    """Repo-relative matches of one pathname pattern. ``*`` does not cross ``/``."""
    parts = [part for part in logical.split("/") if part not in ("", ".")]
    found: list[str] = []

    def walk(base: Path, remaining: list[str], prefix: str) -> None:
        if not remaining:
            return
        part = remaining[0]
        rest = remaining[1:]
        if any(char in part for char in "*?[") or (extglob and "(" in part):
            if not base.is_dir():
                return
            matcher = _component_regex(part, extglob=extglob, nocase=nocase)
            names = sorted(child.name for child in base.iterdir())
            for name in names:
                if matcher.fullmatch(name) is None:
                    continue
                nxt = f"{prefix}/{name}" if prefix else name
                child = base / name
                if rest:
                    if child.is_dir():
                        walk(child, rest, nxt)
                elif child.exists():
                    found.append(nxt)
            return
        child = base / part
        nxt = f"{prefix}/{part}" if prefix else part
        if rest:
            if child.is_dir():
                walk(child, rest, nxt)
            return
        if child.exists():
            found.append(nxt)

    walk(ROOT, parts, "")
    return found


def _relative_to_cwd(match: str, cwd: str) -> str:
    """Path of ``match`` as bash would print it from ``cwd``."""
    cwd_norm = _posix_shell_norm(cwd)
    if not cwd_norm:
        return match
    prefix = cwd_norm + "/"
    if match.startswith(prefix):
        return match[len(prefix) :]
    cwd_parts = cwd_norm.split("/")
    match_parts = match.split("/")
    common = 0
    while (
        common < len(cwd_parts)
        and common < len(match_parts)
        and cwd_parts[common] == match_parts[common]
    ):
        common += 1
    ups = [".."] * (len(cwd_parts) - common)
    return "/".join(ups + match_parts[common:])


def _pathname_expand_field(field: str, cwd: str, state: _ShellState | None = None) -> list[tuple[str, bool]]:
    """Expand one unquoted field. No match leaves the field literal.

    Each item is the field and whether pathname expansion produced it. An
    absolute pattern is not searched in the workspace. ``noglob`` leaves the
    field literal. The returned field is relative to ``cwd``.
    """
    noglob = state.noglob if state is not None else False
    if noglob or not _has_glob(field) or field.endswith("/*") or field.startswith("/"):
        return [(field, False)]
    logical = _resolve_shell_operand(field, cwd)
    if not logical or logical.startswith("/") or "\\" in field:
        return [(field, False)]
    extglob = state.extglob if state is not None else False
    nocase = state.nocaseglob if state is not None else False
    matches = _glob_repo(logical, extglob=extglob, nocase=nocase)
    if not matches:
        return [(field, False)]
    return [(_relative_to_cwd(match, cwd), True) for match in matches]


def _has_extglob(word: str) -> bool:
    return any(mark in word for mark in ("@(", "*(", "+(", "?(", "!("))


def _operand_meta(
    word: str,
    is_quoted: bool,
    state: _ShellState,
    *,
    tilde_open: bool = False,
) -> list[tuple[str, bool]]:
    """Fields of one operand, and whether pathname expansion produced each one.

    Tilde expansion applies to an unquoted operand and to a partially quoted
    ``~/`` prefix. It does not apply to a value that came from a parameter.
    An unquoted expansion then splits and pathname-expands. A quoted operand
    stays one literal field.
    """
    env = dict(state.env)
    if tilde_open or (not is_quoted and _known_tilde(word)):
        word = _expand_tilde_word(
            word,
            home=env.get("HOME", ""),
            oldpwd=state.oldpwd,
            oldpwd_set=state.oldpwd_set,
            cwd=state.cwd,
        )
    expanded = _unwrap_echo_literal(
        _expand_assigned_word(word, env, state.positionals)
    )
    if is_quoted:
        return [(expanded, False)]
    produced: list[tuple[str, bool]] = []
    for field in _split_ifs_fields(expanded):
        if state.extglob and _has_extglob(field) and not _has_glob(field):
            logical = _resolve_shell_operand(field, state.cwd)
            matches = _glob_repo(logical, extglob=True, nocase=state.nocaseglob)
            if matches and not state.noglob and not field.startswith("/"):
                produced.extend(
                    (_relative_to_cwd(match, state.cwd), True) for match in matches
                )
                continue
        produced.extend(_pathname_expand_field(field, state.cwd, state))
    return produced


def _operand_fields(
    word: str,
    is_quoted: bool,
    state: _ShellState,
    *,
    tilde_open: bool = False,
) -> list[str]:
    """Fields of one command operand after expansion."""
    return [
        field
        for field, _from_glob in _operand_meta(
            word, is_quoted, state, tilde_open=tilde_open
        )
    ]


def _record_copy(
    state: _ShellState,
    rest: list[str],
    quoted: list[bool] | None = None,
    tilde: list[bool] | None = None,
) -> None:
    command_name = _command_basename(rest[0])
    if command_name not in _COPY_COMMANDS:
        return
    flags = list(quoted or [])
    tilde_flags = list(tilde or [])
    recorded: list[tuple[str, bool]] = []
    for index, word in enumerate(rest):
        if index == 0:
            continue
        is_quoted = flags[index] if index < len(flags) else False
        tilde_open = tilde_flags[index] if index < len(tilde_flags) else False
        for field, from_glob in _operand_meta(
            word, is_quoted, state, tilde_open=tilde_open
        ):
            path_word = _path_from_copy_word(command_name, field)
            if path_word is None:
                continue
            recorded.append((_resolve_shell_operand(path_word, state.cwd), from_glob))
    # cp uses the last operand as the destination. Three or more sources fail
    # unless that destination is an existing directory. The book dashboard is
    # that directory in the pages tree even when the built book is not checked in.
    live = True
    if len(recorded) >= 3 and not _copy_dest_ready(recorded[-1][0]):
        live = False
    for path, from_glob in recorded:
        state.paths.append(path)
        state.path_globs.append(from_glob)
        state.path_live.append(live)


def _dedupe_states(states: list[_ShellState]) -> list[_ShellState]:
    seen: set[tuple[object, ...]] = set()
    kept: list[_ShellState] = []
    for state in states:
        key = (
            state.cwd,
            state.stack,
            state.env,
            tuple(state.paths),
            state.errexit,
            state.oldpwd,
            state.positionals,
            state.expand_aliases,
            state.aliases,
            state.exit_trap,
            state.stopped,
            state.oldpwd_set,
            state.unmodeled,
            state.noglob,
            state.extglob,
            state.nocaseglob,
            tuple(state.path_globs),
            tuple(state.path_live),
        )
        if key in seen:
            continue
        seen.add(key)
        kept.append(state)
    if len(kept) > _SHELL_STATE_CAP:
        raise AssertionError(f"shell state cap exceeded: {len(kept)}")
    return kept


def _positional_spans(words: list[str]) -> list[int] | None:
    """Indexes of the operands ``set`` stores. None when it assigns nothing."""
    index = 0
    limit = len(words)
    previous = -1
    while index < limit:
        if index <= previous:
            raise AssertionError("errexit scan did not advance")
        previous = index
        if _ASSIGNMENT_WORD.match(words[index]):
            index += 1
            continue
        if (
            words[index] in ("builtin", "command", "eval")
            and index + 1 < limit
            and not words[index + 1].startswith("-")
        ):
            index += 1
            continue
        break
    if index >= limit or words[index] != "set":
        return None
    index += 1
    spans: list[int] = []
    while index < limit:
        if index <= previous:
            raise AssertionError("errexit scan did not advance")
        previous = index
        arg = words[index]
        if arg == "--":
            return list(range(index + 1, limit))
        if arg in ("+o", "-o"):
            nxt = words[index + 1] if index + 1 < limit else ""
            if nxt and nxt[0] not in "+-":
                index += 2
                continue
            index += 1
            continue
        if arg[:1] in "+-" and arg not in ("-",):
            index += 1
            if "o" in arg[1:] and index < limit and words[index][:1] not in "+-":
                index += 1
            continue
        spans.append(index)
        index += 1
    if not spans:
        return None
    return spans


def _positional_words(words: list[str]) -> list[str] | None:
    """Operands ``set`` stores. None when this command does not assign them.

    ``set --`` returns every following word, including an empty list. Other
    operands are the words that do not start with ``-`` or ``+``. An option
    alone leaves the parameters unchanged. A leading assignment is skipped.
    ``command``, ``builtin``, and ``eval`` are skipped the same way
    ``_next_errexit`` skips them, including when an assignment stands in front
    of ``builtin``. A clustered ``o`` consumes the next word, so
    ``set -euo pipefail ARCHIVE`` stores ``ARCHIVE`` and not ``pipefail``.
    """
    spans = _positional_spans(words)
    if spans is None:
        return None
    return [words[item] for item in spans]


def _next_noglob(words: list[str], enabled: bool) -> bool:
    """Noglob after ``set``. ``-f``, ``+f``, ``-o noglob``, and ``+o noglob`` apply.

    A clustered ``o`` consumes the following option name, so ``set -euo pipefail``
    does not treat ``pipefail`` as ``-o``'s name and does not leave it as ``$1``.
    """
    index = 0
    limit = len(words)
    previous = -1
    while index < limit:
        if index <= previous:
            raise AssertionError("noglob scan did not advance")
        previous = index
        if _ASSIGNMENT_WORD.match(words[index]):
            index += 1
            continue
        if (
            words[index] in ("builtin", "command", "eval")
            and index + 1 < limit
            and not words[index + 1].startswith("-")
        ):
            index += 1
            continue
        break
    if index >= limit or words[index] != "set":
        return enabled
    index += 1
    while index < limit:
        if index <= previous:
            raise AssertionError("noglob scan did not advance")
        previous = index
        arg = words[index]
        if arg == "--":
            break
        if arg in ("+o", "-o"):
            nxt = words[index + 1] if index + 1 < limit else ""
            if nxt and nxt[0] not in "+-":
                if nxt == "noglob":
                    enabled = arg == "-o"
                index += 2
                continue
            index += 1
            continue
        if len(arg) >= 2 and arg[0] in "+-" and arg[1:].isalpha():
            letters = arg[1:]
            if "f" in letters:
                enabled = arg[0] == "-"
            index += 1
            if "o" in letters and index < limit and words[index][:1] not in "+-":
                if words[index] == "noglob":
                    enabled = arg[0] == "-"
                index += 1
            continue
        index += 1
    return enabled


def _apply_errexit(
    states: list[_ShellState],
    words: list[str],
    quoted: list[bool],
    uncertain: bool,
    tilde: list[bool] | None = None,
) -> list[_ShellState]:
    """Apply set to each state. An uncertain set keeps the earlier flag too.

    ``set --`` stores the words after the option end as the positional
    parameters. An uncertain set keeps the earlier parameters too.
    """
    produced: list[_ShellState] = []
    spans = _positional_spans(words)
    tilde_flags = list(tilde or [])
    for state in states:
        new_flag = _next_errexit(words, quoted, state.errexit)
        new_noglob = _next_noglob(words, state.noglob)
        new_pos = state.positionals
        if spans is not None:
            fields: list[str] = []
            for located in spans:
                word = words[located]
                is_quoted = quoted[located] if located < len(quoted) else False
                tilde_open = tilde_flags[located] if located < len(tilde_flags) else False
                fields.extend(
                    _operand_fields(word, is_quoted, state, tilde_open=tilde_open)
                )
            new_pos = tuple(fields)
        changed = (
            new_flag != state.errexit
            or new_pos != state.positionals
            or new_noglob != state.noglob
        )
        if uncertain and changed:
            produced.append(_clone_state(state))
            produced.append(
                _clone_state(
                    state,
                    errexit=new_flag,
                    positionals=new_pos,
                    noglob=new_noglob,
                )
            )
        else:
            state.errexit = new_flag
            state.positionals = new_pos
            state.noglob = new_noglob
            produced.append(state)
    return _dedupe_states(produced)


def _apply_assignment(
    states: list[_ShellState],
    words: list[str],
    quoted: list[bool],
    assignments: list[tuple[str, str, bool]],
    carry: bool,
    uncertain: bool,
    tilde: list[bool] | None = None,
) -> list[_ShellState]:
    produced: list[_ShellState] = []
    for state in states:
        new_env = (
            _stored_env(
                state.env,
                assignments,
                state.positionals,
                quoted[: len(assignments)],
                oldpwd=state.oldpwd,
                oldpwd_set=state.oldpwd_set,
                cwd=state.cwd,
                tilde=(tilde or [])[: len(assignments)],
            )
            if carry
            else state.env
        )
        new_flag = _next_errexit(words, quoted, state.errexit)
        new_old = state.oldpwd
        new_set = state.oldpwd_set
        if carry and any(name == "OLDPWD" for name, _value, _append in assignments):
            raw = dict(new_env).get("OLDPWD", "")
            # An empty value does not name the workspace root. cd - stays here.
            new_old = _resolve_run_path(raw, state.cwd) if raw else state.cwd
            new_set = True
        changed = (
            new_env != state.env
            or new_flag != state.errexit
            or new_old != state.oldpwd
            or new_set != state.oldpwd_set
        )
        if uncertain and changed:
            produced.append(_clone_state(state))
        produced.append(
            _clone_state(
                state,
                env=new_env,
                errexit=new_flag,
                oldpwd=new_old,
                oldpwd_set=new_set,
            )
        )
    return _dedupe_states(produced)


_FUNC_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SHELL_CALL_DEPTH = 8


def _word_edge(text: str, index: int) -> bool:
    return index >= len(text) or not (text[index].isalnum() or text[index] == "_")


def _skip_horizontal_space(text: str, index: int) -> int:
    previous = index - 1
    steps = 0
    bound = len(text) + 1
    while index < len(text) and text[index] in " \t":
        steps += 1
        if steps > bound or index <= previous:
            raise AssertionError("space scan did not advance")
        previous = index
        index += 1
    return index


def _matching_brace(text: str, open_at: int) -> int | None:
    depth = 0
    quote: str | None = None
    index = open_at
    limit = len(text)
    previous = open_at - 1
    while index < limit:
        if index <= previous:
            raise AssertionError("brace scan did not advance")
        previous = index
        char = text[index]
        if quote is not None:
            if quote == '"' and char == "\\" and index + 1 < limit:
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "'\"":
            quote = char
            index += 1
            continue
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return None


def _match_function(text: str, index: int) -> tuple[str, str, int] | None:
    if index > 0 and (text[index - 1].isalnum() or text[index - 1] == "_"):
        return None
    cursor = index
    if text.startswith("function", cursor) and _word_edge(text, cursor + 8):
        cursor = _skip_horizontal_space(text, cursor + 8)
        matched = _FUNC_NAME.match(text, cursor)
        if matched is None:
            return None
        name = matched.group(0)
        cursor = _skip_horizontal_space(text, matched.end())
        if text.startswith("()", cursor):
            cursor = _skip_horizontal_space(text, cursor + 2)
    else:
        matched = _FUNC_NAME.match(text, cursor)
        if matched is None:
            return None
        name = matched.group(0)
        cursor = _skip_horizontal_space(text, matched.end())
        if not text.startswith("()", cursor):
            return None
        cursor = _skip_horizontal_space(text, cursor + 2)
    if cursor >= len(text) or text[cursor] != "{":
        return None
    end = _matching_brace(text, cursor)
    if end is None:
        return None
    return name, text[cursor + 1 : end], end + 1


def _extract_functions(text: str) -> tuple[str, dict[str, str]]:
    """Lift ``name() { body }`` and ``function name { body }`` out of a step."""
    functions: dict[str, str] = {}
    out: list[str] = []
    index = 0
    limit = len(text)
    quote: str | None = None
    subst = 0
    previous = -1
    steps = 0
    while index < limit:
        steps += 1
        if steps > limit + 1 or index <= previous:
            raise AssertionError("function scan did not advance")
        previous = index
        char = text[index]
        if quote is not None:
            out.append(char)
            if quote == '"' and char == "\\" and index + 1 < limit:
                out.append(text[index + 1])
                index += 2
                continue
            if char == quote:
                quote = None
            index += 1
            continue
        if char in "'\"":
            quote = char
            out.append(char)
            index += 1
            continue
        if char == "$" and index + 1 < limit and text[index + 1] == "(":
            subst += 1
        elif char == ")" and subst:
            subst -= 1
        if subst == 0:
            matched = _match_function(text, index)
            if matched is not None:
                name, body, end = matched
                functions[name] = body
                out.append(" ")
                index = end
                continue
        out.append(char)
        index += 1
    return "".join(out), functions


def _read_workspace_file(logical: str) -> str | None:
    if not logical or logical.startswith("/") or ".." in logical.split("/"):
        return None
    root = ROOT.resolve()
    candidate = (ROOT / logical).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    if not candidate.is_file() or candidate.stat().st_size > 1_000_000:
        return None
    try:
        return candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None


def _pad_to_length(items: list, size: int, fill: object, label: str) -> None:
    """Append until items reaches size. Raise if that pad does not advance."""
    steps = 0
    bound = size + 1
    while len(items) < size:
        steps += 1
        if steps > bound:
            raise AssertionError(f"{label} did not advance")
        before = len(items)
        items.append(fill)
        if len(items) <= before:
            raise AssertionError(f"{label} did not advance")


def _strip_trailing_redirects(
    words: list[str],
    quoted: list[bool],
    globs: list[str | None],
    tilde: list[bool] | None = None,
) -> tuple[list[str], list[bool], list[str | None], list[bool]]:
    words = list(words)
    quoted = list(quoted)
    globs = list(globs)
    tilde_flags = list(tilde or [])
    _pad_to_length(quoted, len(words), False, "quoted pad")
    _pad_to_length(globs, len(words), None, "glob pad")
    _pad_to_length(tilde_flags, len(words), False, "tilde pad")

    def _operator(word: str) -> bool:
        return bool(
            word in _REDIRECT_WORDS
            or _REDIRECT_OP.fullmatch(word)
            or _REDIRECT_COMBINED.fullmatch(word)
        )

    previous_len = len(words) + 1
    while words:
        if len(words) >= previous_len:
            raise AssertionError("redirect strip did not advance")
        previous_len = len(words)
        if quoted[-1]:
            break
        if _operator(words[-1]):
            words.pop()
            quoted.pop()
            globs.pop()
            tilde_flags.pop()
            continue
        if (
            len(words) >= 2
            and not quoted[-2]
            and _operator(words[-2])
            and not _REDIRECT_COMBINED.fullmatch(words[-2])
        ):
            del words[-2:]
            del quoted[-2:]
            del globs[-2:]
            del tilde_flags[-2:]
            continue
        break
    return words, quoted, globs, tilde_flags


def _alias_binding(words: list[str]) -> tuple[str, str] | None:
    if len(words) < 2 or "=" not in words[1]:
        return None
    name, value = words[1].split("=", 1)
    if not name.isidentifier():
        return None
    return name, value


def _expand_one_alias(command: str, state: _ShellState) -> str:
    if not state.expand_aliases or not state.aliases:
        return command
    words = _shell_words(command)
    if not words or words[0][1]:
        return command
    value = dict(state.aliases).get(words[0][0])
    if value is None:
        return command
    tail = " ".join(text for text, _quoted, _glob, _tilde in words[1:])
    return value if not tail else f"{value} {tail}"


def _read_shopt(args: list[str], errexit: bool, expand: bool) -> tuple[bool, bool]:
    """Apply ``shopt`` ``-o errexit`` and ``expand_aliases``."""
    mode_set = False
    mode_unset = False
    option_mode = False
    names: list[str] = []
    index = 0
    previous = -1
    while index < len(args):
        if index <= previous:
            raise AssertionError("shopt scan did not advance")
        previous = index
        arg = args[index]
        if arg == "--":
            names.extend(args[index + 1 :])
            break
        if arg.startswith("-") and arg not in ("-",) and not arg.startswith("--"):
            flags = arg[1:]
            if "s" in flags:
                mode_set = True
            if "u" in flags:
                mode_unset = True
            if "o" in flags:
                option_mode = True
            index += 1
            continue
        names.append(arg)
        index += 1
    if mode_set and mode_unset:
        return errexit, expand
    if option_mode and "errexit" in names:
        if mode_unset:
            errexit = False
        elif mode_set:
            errexit = True
    if "expand_aliases" in names:
        if mode_set:
            expand = True
        elif mode_unset:
            expand = False
    return errexit, expand


def _read_shopt_globs(args: list[str], extglob: bool, nocase: bool) -> tuple[bool, bool]:
    """Apply ``shopt -s/-u extglob`` and ``nocaseglob``. ``-o`` names are ignored."""
    mode_set = False
    mode_unset = False
    names: list[str] = []
    index = 0
    previous = -1
    while index < len(args):
        if index <= previous:
            raise AssertionError("shopt scan did not advance")
        previous = index
        arg = args[index]
        if arg == "--":
            names.extend(args[index + 1 :])
            break
        if arg.startswith("-") and arg not in ("-",) and not arg.startswith("--"):
            flags = arg[1:]
            if "s" in flags:
                mode_set = True
            if "u" in flags:
                mode_unset = True
            index += 1
            continue
        names.append(arg)
        index += 1
    if mode_set and mode_unset:
        return extglob, nocase
    for name, current in (("extglob", extglob), ("nocaseglob", nocase)):
        if name not in names:
            continue
        if mode_set:
            current = True
        elif mode_unset:
            current = False
        if name == "extglob":
            extglob = current
        else:
            nocase = current
    return extglob, nocase


def _keep_and_run(
    states: list[_ShellState],
    uncertain: bool,
    follows: bool,
    runner,
) -> list[_ShellState]:
    produced: list[_ShellState] = []
    for state in states:
        if uncertain or follows:
            produced.append(_clone_state(state))
        produced.extend(runner(_clone_state(state)))
    return _dedupe_states(produced)


def _shell_states(run_text: str, cwd: str, *, errexit: bool = True) -> list[_ShellState]:
    """Shell states after one step.

    A conditional cd or assignment keeps the earlier state. A command after
    && or || may not run, so the earlier state is kept beside the new one. A
    cd or pushd before ||, before && when another command follows, or while
    errexit is off, keeps the earlier directory beside the new one. A failed
    directory change keeps the state. While errexit is on and the command is
    unconditional, later commands in that state do not run. A set inside an
    if compound or after && or || keeps the earlier errexit beside the new
    one. Distinct states are capped at 32.
    """
    text, functions = _extract_functions(run_text)
    initial = _ShellState(_posix_norm(cwd), (), (), [], errexit)
    return _interpret([initial], text, functions, 0)


def _interpret(
    states: list[_ShellState],
    text: str,
    functions: dict[str, str],
    depth: int,
) -> list[_ShellState]:
    if depth > _SHELL_CALL_DEPTH:
        return [_clone_state(state, unmodeled="call-depth") for state in states]
    text, found = _extract_functions(text)
    if found:
        functions.update(found)
    compound = 0
    for command, carry, may_fail, follows in _split_shell_commands(text):
        parked = [state for state in states if state.stopped]
        live = [state for state in states if not state.stopped]
        if not live:
            states = parked
            break
        live, compound = _apply_command(
            live, command, carry, may_fail, follows, functions, depth, compound
        )
        states = _dedupe_states(parked + live)
    if depth == 0:
        states = _run_exit_traps(states, functions)
    return states


def _run_exit_traps(
    states: list[_ShellState], functions: dict[str, str]
) -> list[_ShellState]:
    produced: list[_ShellState] = []
    for state in states:
        if not state.exit_trap:
            produced.append(state)
            continue
        cleared = _clone_state(state, exit_trap=None, exit_trap_set=True)
        produced.extend(_interpret([cleared], state.exit_trap, functions, 1))
    return _dedupe_states(produced)


def _apply_command(
    states: list[_ShellState],
    command: str,
    carry: bool,
    may_fail: bool,
    follows: bool,
    functions: dict[str, str],
    depth: int,
    compound: int,
) -> tuple[list[_ShellState], int]:
    if depth <= _SHELL_CALL_DEPTH and any(
        state.expand_aliases and state.aliases for state in states
    ):
        groups: dict[str, list[_ShellState]] = {}
        order: list[str] = []
        for state in states:
            expanded = _expand_one_alias(command, state)
            if expanded not in groups:
                groups[expanded] = []
                order.append(expanded)
            groups[expanded].append(state)
        if order != [command]:
            produced: list[_ShellState] = []
            for expanded in order:
                group = groups[expanded]
                if expanded == command:
                    applied, compound = _apply_command(
                        group,
                        command,
                        carry,
                        may_fail,
                        follows,
                        functions,
                        depth,
                        compound,
                    )
                    produced.extend(applied)
                    continue
                pieces = _split_shell_commands(expanded)
                if len(pieces) == 1:
                    applied, compound = _apply_command(
                        group,
                        pieces[0][0],
                        carry,
                        may_fail,
                        follows,
                        functions,
                        depth + 1,
                        compound,
                    )
                    produced.extend(applied)
                    continue
                produced.extend(
                    _keep_and_run(
                        group,
                        False,
                        follows,
                        lambda state, body=expanded: _interpret(
                            [state], body, functions, depth + 1
                        ),
                    )
                )
            return _dedupe_states(produced), compound
    triples = _shell_words(command)
    raw = [text for text, _quoted, _glob, _tilde in triples]
    raw_quoted = [is_quoted for _text, is_quoted, _glob, _tilde in triples]
    raw_globs = [glob for _text, _quoted, glob, _tilde in triples]
    raw_tilde = [tilde for _text, _quoted, _glob, tilde in triples]
    body = _command_body(raw, raw_quoted)
    compound = _opening_depth(raw, body, compound, raw_quoted)
    uncertain = compound > 0 or follows
    if not body:
        return states, compound
    body, body_quoted, body_globs, body_tilde = _strip_trailing_redirects(
        body,
        raw_quoted[len(raw) - len(body) :],
        raw_globs[len(raw) - len(body) :],
        raw_tilde[len(raw) - len(body) :],
    )
    if not body:
        return states, compound
    assignments: list[tuple[str, str, bool]] = []
    index = 0
    previous = -1
    while index < len(body):
        if index <= previous:
            raise AssertionError("assignment scan did not advance")
        previous = index
        match = _ASSIGNMENT_WORD.match(body[index])
        if match is None:
            break
        assignments.append((match.group(1), match.group(3), match.group(2) == "+="))
        index += 1
    rest = body[index:]
    rest_quoted = body_quoted[index:]
    rest_globs = body_globs[index:]
    rest_tilde = body_tilde[index:]
    if rest and rest[0] in functions and not (rest_quoted and rest_quoted[0]):
        arg_words = rest[1:]
        arg_quoted = rest_quoted[1:]
        arg_tilde = rest_tilde[1:]
        body_text = functions[rest[0]]

        def _call(
            state: _ShellState,
            args: list[str] = arg_words,
            arg_flags: list[bool] = arg_quoted,
            arg_tildes: list[bool] = arg_tilde,
            inner: str = body_text,
        ) -> list[_ShellState]:
            bound_args_list: list[str] = []
            for arg_index, word in enumerate(args):
                is_quoted = (
                    arg_flags[arg_index] if arg_index < len(arg_flags) else False
                )
                tilde_open = (
                    arg_tildes[arg_index] if arg_index < len(arg_tildes) else False
                )
                bound_args_list.extend(
                    _operand_fields(word, is_quoted, state, tilde_open=tilde_open)
                )
            bound_args = tuple(bound_args_list)
            bound = _clone_state(state, positionals=bound_args)
            result = _interpret([bound], inner, functions, depth + 1)
            return [
                _clone_state(item, positionals=state.positionals) for item in result
            ]

        return _keep_and_run(states, uncertain, follows, _call), compound
    if rest and rest[0] == "eval" and len(rest) >= 2:
        arg_words = rest[1:]

        def _eval(
            state: _ShellState, args: list[str] = arg_words
        ) -> list[_ShellState]:
            env = dict(state.env)
            parts = [
                _reparse_expansion(_expand_parameters(word, env, state.positionals))
                for word in args
            ]
            return _interpret([state], " ".join(parts), functions, depth + 1)

        return _keep_and_run(states, uncertain, follows, _eval), compound
    if rest and rest[0] in (".", "source") and len(rest) >= 2:
        def _source(
            state: _ShellState,
            word: str = rest[1],
            args: list[str] = rest[2:],
        ) -> list[_ShellState]:
            env = dict(state.env)
            expanded = _expand_assigned_word(word, env, state.positionals)
            script = _read_workspace_file(_resolve_run_path(expanded, state.cwd))
            if script is None:
                return [state]
            bound_args = tuple(
                _expand_parameters(item, env, state.positionals) for item in args
            )
            bound = _clone_state(state, positionals=bound_args)
            result = _interpret([bound], script, functions, depth + 1)
            return [
                _clone_state(item, positionals=state.positionals) for item in result
            ]

        return _keep_and_run(states, uncertain, follows, _source), compound
    if rest and rest[0] == "trap":
        trap_args = list(rest[1:])
        if trap_args and trap_args[0] == "--":
            trap_args = trap_args[1:]
        if (
            len(trap_args) >= 2
            and not trap_args[0].startswith("-")
            and any(signal in ("EXIT", "exit", "0") for signal in trap_args[1:])
        ):
            trap_body = trap_args[0]

            def _trap(
                state: _ShellState, body_text: str = trap_body
            ) -> list[_ShellState]:
                env = dict(state.env)
                expanded = _reparse_expansion(
                    _expand_parameters(body_text, env, state.positionals)
                )
                return [_clone_state(state, exit_trap=expanded, exit_trap_set=True)]

            return _keep_and_run(states, uncertain, follows, _trap), compound
    if rest and rest[0] == "alias":
        binding = _alias_binding(rest)

        def _alias(state: _ShellState, found: tuple[str, str] | None = binding) -> list[_ShellState]:
            if found is None:
                return [state]
            updated = dict(state.aliases)
            updated[found[0]] = found[1]
            return [_clone_state(state, aliases=tuple(sorted(updated.items())))]

        return _keep_and_run(states, uncertain, follows, _alias), compound
    if rest and rest[0] == "shopt":
        args = rest[1:]

        def _shopt(state: _ShellState, shopt_args: list[str] = args) -> list[_ShellState]:
            errexit, expand = _read_shopt(shopt_args, state.errexit, state.expand_aliases)
            extglob, nocase = _read_shopt_globs(
                shopt_args, state.extglob, state.nocaseglob
            )
            return [
                _clone_state(
                    state,
                    errexit=errexit,
                    expand_aliases=expand,
                    extglob=extglob,
                    nocaseglob=nocase,
                )
            ]

        return _keep_and_run(states, uncertain, follows, _shopt), compound
    if rest and rest[0] == "shift":
        shift_arg = rest[1] if len(rest) > 1 else "1"

        def _shift(state: _ShellState, count_word: str = shift_arg) -> list[_ShellState]:
            if count_word.isdigit():
                count = int(count_word)
            else:
                count = -1
            if count < 0 or count > len(state.positionals):
                cloned = _clone_state(state)
                if state.errexit and not uncertain:
                    cloned.stopped = True
                return [cloned]
            return [
                _clone_state(state, positionals=state.positionals[count:])
            ]

        return _keep_and_run(states, uncertain, follows, _shift), compound
    if not rest:
        return (
            _apply_assignment(
                states, body, body_quoted, assignments, carry, uncertain, body_tilde
            ),
            compound,
        )
    if _directory_update(rest, "", []) is None:
        for state in states:
            _record_copy(state, rest, rest_quoted, rest_tilde)
        return _apply_errexit(states, body, body_quoted, uncertain, rest_tilde), compound
    if not carry:
        return _apply_errexit(states, body, body_quoted, uncertain, rest_tilde), compound
    produced: list[_ShellState] = []
    for state in states:
        keep_old = uncertain or may_fail or not state.errexit
        lookup = state
        if assignments:
            lookup = _clone_state(
                state,
                env=_stored_env(
                    state.env,
                    assignments,
                    state.positionals,
                    body_quoted[: len(assignments)],
                    oldpwd=state.oldpwd,
                    oldpwd_set=state.oldpwd_set,
                    cwd=state.cwd,
                    tilde=body_tilde[: len(assignments)],
                ),
            )
        outcomes = _directory_outcomes(rest, rest_quoted, rest_globs, lookup, rest_tilde)
        if outcomes is None:
            cloned = _clone_state(state)
            if not keep_old:
                cloned.stopped = True
            produced.append(cloned)
            continue
        if keep_old:
            produced.append(_clone_state(state))
        for updated_cwd, stack in outcomes:
            new_old = state.oldpwd
            new_env = state.env
            new_set = state.oldpwd_set
            if updated_cwd != state.cwd:
                new_old = state.cwd
                new_set = True
                stored = dict(state.env)
                stored["OLDPWD"] = "/" + state.cwd if state.cwd else "/"
                new_env = tuple(sorted(stored.items()))
            produced.append(
                _clone_state(
                    state,
                    cwd=updated_cwd,
                    stack=stack,
                    env=new_env,
                    paths=list(state.paths),
                    oldpwd=new_old,
                    oldpwd_set=new_set,
                )
            )
    return (
        _apply_errexit(
            _dedupe_states(produced), body, body_quoted, uncertain, body_tilde
        ),
        compound,
    )


class _CmdToken:
    """One parsed command word after quote removal and ANSI-C decoding."""

    __slots__ = (
        "text",
        "plain",
        "glob",
        "brace",
        "backslash",
        "here",
        "proc",
        "subshell",
    )

    def __init__(
        self,
        text: str,
        plain: bool,
        *,
        glob: bool = False,
        brace: bool = False,
        backslash: bool = False,
        here: bool = False,
        proc: bool = False,
        subshell: bool = False,
    ) -> None:
        self.text = text
        self.plain = plain
        self.glob = glob
        self.brace = brace
        self.backslash = backslash
        self.here = here
        self.proc = proc
        self.subshell = subshell


_ANSI_C_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}
_BINDING_COMMANDS = frozenset(
    {
        "printf",
        "read",
        "mapfile",
        "readarray",
        "declare",
        "typeset",
        "local",
        "readonly",
        "export",
        "getopts",
    }
)
_UNMODELED_ORDER = (
    "command-word",
    "eval",
    "trap",
    "alias",
    "source",
    "glob",
    "backslash",
    "set--",
    "brace",
    "subshell",
    "wrapper",
    "command-option",
    "cd-option",
    "binding",
    "ifs",
    "here-string",
    "process-substitution",
    "shell-c",
    "for-binding",
    "case",
    "coproc",
    "tilde",
)
_ALLOWLIST_PATH = ROOT / "scripts" / "ci" / "pages_unmodeled_allowlist.txt"


def _ansi_c_decode(body: str) -> str:
    """Decode the inside of an ANSI-C ``$'...'`` quote."""
    out: list[str] = []
    index = 0
    limit = len(body)
    previous = -1
    while index < limit:
        if index <= previous:
            raise AssertionError("ansi-c scan did not advance")
        previous = index
        char = body[index]
        if char != "\\" or index + 1 >= limit:
            out.append(char)
            index += 1
            continue
        nxt = body[index + 1]
        mapped = _ANSI_C_ESCAPES.get(nxt)
        if mapped is not None:
            out.append(mapped)
            index += 2
            continue
        if nxt in "01234567":
            end = index + 2
            while end < limit and end < index + 4 and body[end] in "01234567":
                end += 1
            out.append(chr(int(body[index + 1 : end], 8) & 0xFF))
            index = end
            continue
        if nxt == "x":
            end = index + 2
            while end < limit and end < index + 4 and body[end] in "0123456789abcdefABCDEF":
                end += 1
            if end == index + 2:
                out.append("x")
                index += 2
                continue
            out.append(chr(int(body[index + 2 : end], 16)))
            index = end
            continue
        if nxt in "uU":
            width = 4 if nxt == "u" else 8
            end = index + 2
            while end < limit and end < index + 2 + width and body[end] in "0123456789abcdefABCDEF":
                end += 1
            if end == index + 2:
                out.append(nxt)
                index += 2
                continue
            out.append(chr(int(body[index + 2 : end], 16)))
            index = end
            continue
        out.append(nxt)
        index += 2
    return "".join(out)


def _ansi_c_rejected_escape(body: str) -> bool:
    """True for hex, octal, or unicode escapes inside an ANSI-C quote.

    ``\\u`` and ``\\U`` are the two unicode widths. A backslash that does not
    introduce one of those three forms is not this rejection.
    """
    index = 0
    limit = len(body)
    hex_digits = "0123456789abcdefABCDEF"
    previous = -1
    while index < limit:
        if index <= previous:
            raise AssertionError("ansi-c scan did not advance")
        previous = index
        if body[index] != "\\" or index + 1 >= limit:
            index += 1
            continue
        nxt = body[index + 1]
        if nxt in "01234567":
            return True
        if nxt == "x" and index + 2 < limit and body[index + 2] in hex_digits:
            return True
        if nxt in "uU" and index + 2 < limit and body[index + 2] in hex_digits:
            return True
        index += 2
    return False


def _closing_ansi_quote(text: str, start: int) -> int:
    """Index of the closing quote of an ANSI-C string. Last index when unclosed."""
    index = start
    limit = len(text)
    previous = start - 1
    while index < limit:
        if index <= previous:
            raise AssertionError("ansi-c scan did not advance")
        previous = index
        if text[index] == "\\" and index + 1 < limit:
            index += 2
            continue
        if text[index] == "'":
            return index
        index += 1
    return max(limit - 1, 0)


def _scan_command_tokens(command: str) -> list[_CmdToken]:
    """Words of one command after quote removal and ANSI-C decoding.

    ``plain`` is true only when the word was a bare literal: no quotes, no
    ANSI-C quote, no parameter, no substitution, no glob, no brace, and no
    backslash. A quoted reserved word is not plain, so it is not a keyword.
    """
    tokens: list[_CmdToken] = []
    index = 0
    limit = len(command)
    previous = -1
    while index < limit:
        if index <= previous:
            raise AssertionError("command token scan did not advance")
        previous = index
        while index < limit and command[index].isspace():
            index += 1
        if index >= limit:
            break
        buf: list[str] = []
        plain = True
        glob = False
        brace = False
        escaped = False
        here = False
        proc = False
        subshell = False
        saw_char = False
        word_at = index
        while index < limit:
            if index < word_at:
                raise AssertionError("command token scan did not advance")
            word_at = index + 1
            char = command[index]
            if char.isspace():
                break
            saw_char = True
            if char == "\\" and index + 1 < limit and command[index + 1] == "\n":
                index += 2
                continue
            if char == "$" and index + 1 < limit and command[index + 1] == "'":
                plain = False
                end = _closing_ansi_quote(command, index + 2)
                ansi_body = command[index + 2 : end]
                if _ansi_c_rejected_escape(ansi_body):
                    escaped = True
                buf.append(_ansi_c_decode(ansi_body))
                index = end + 1
                continue
            if char == "'":
                plain = False
                end = command.find("'", index + 1)
                if end < 0:
                    buf.append(command[index + 1 :])
                    index = limit
                    continue
                buf.append(command[index + 1 : end])
                index = end + 1
                continue
            if char == '"':
                plain = False
                end = index + 1
                while end < limit:
                    if command[end] == "\\" and end + 1 < limit:
                        end += 2
                        continue
                    if command[end] == '"':
                        break
                    end += 1
                inner = command[index + 1 : end if end < limit else limit]
                buf.append(inner.replace("\\", ""))
                index = end + 1 if end < limit else limit
                continue
            if char == "$" and index + 1 < limit and command[index + 1] == "(":
                plain = False
                end = _closing_paren(command, index + 1)
                buf.append(command[index : end + 1])
                index = end + 1
                continue
            if char == "`":
                plain = False
                end = _closing_backtick(command, index)
                buf.append(command[index : end + 1])
                index = end + 1
                continue
            if char == "$" and index + 1 < limit and command[index + 1] == "{":
                plain = False
                end = command.find("}", index + 2)
                if end < 0:
                    buf.append(command[index:])
                    index = limit
                    continue
                buf.append(command[index : end + 1])
                index = end + 1
                continue
            if char == "$" and index + 1 < limit and (
                command[index + 1].isalnum() or command[index + 1] == "_"
            ):
                plain = False
                end = index + 2
                while end < limit and (command[end].isalnum() or command[end] == "_"):
                    end += 1
                buf.append(command[index:end])
                index = end
                continue
            if char == "\\":
                plain = False
                escaped = True
                if index + 1 < limit:
                    buf.append(command[index + 1])
                    index += 2
                else:
                    buf.append("\\")
                    index += 1
                continue
            if char == "<" and command.startswith("<<<", index):
                plain = False
                here = True
                buf.append("<<<")
                index += 3
                continue
            if char in "<>" and index + 1 < limit and command[index + 1] == "(":
                plain = False
                proc = True
                end = _closing_paren(command, index + 1)
                buf.append(command[index : end + 1])
                index = end + 1
                continue
            if char == "(" and not buf:
                plain = False
                subshell = True
                buf.append("(")
                index += 1
                continue
            if char in "*?" or (char == "[" and (buf or index + 1 >= limit or not command[index + 1].isspace())):
                # A lone "[" is the test builtin, not a glob.
                if not (char == "[" and not buf and (index + 1 >= limit or command[index + 1].isspace())):
                    plain = False
                    glob = True
            if char == "{" and (buf or index + 1 < limit and command[index + 1] != "}"):
                # A lone "{" is the group keyword. Any other "{" starts a brace word.
                if "".join(buf) + command[index:] != "{" and not (
                    not buf and index + 1 < limit and command[index + 1].isspace()
                ):
                    brace = True
                    plain = False
                elif buf:
                    brace = True
                    plain = False
            if char == "{" and buf:
                brace = True
                plain = False
            buf.append(char)
            index += 1
        if not saw_char:
            continue
        text = "".join(buf)
        if text == "{" or text == "}":
            brace = False
            plain = True
        if text == "(" :
            subshell = True
            plain = False
        tokens.append(
            _CmdToken(
                text,
                plain,
                glob=glob,
                brace=brace,
                backslash=escaped,
                here=here,
                proc=proc,
                subshell=subshell,
            )
        )
    return tokens


def _unmodeled_constructs(run_text: str) -> tuple[str, ...]:
    """Constructs this checker does not model, found on parsed command words.

    Quote removal, ANSI-C ``$'...'`` decoding, locale quotes, and empty-quote
    joins run first, including on operand words. Compound keywords
    (``if``, ``then``, ``do``, ``{``, and the rest of ``_COMPOUND_KEYWORDS``)
    are not commands. A command name that is not a plain literal is
    ``command-word``. The other names are ``eval``, ``trap``, ``alias``,
    ``source``, ``glob``, ``backslash``, ``set--``, ``brace``, ``subshell``,
    ``wrapper``, ``command-option``, ``cd-option``, ``binding``, ``ifs``,
    ``here-string``, ``process-substitution``, ``shell-c``, ``for-binding``,
    ``case``, ``coproc``, and ``tilde``. A hex, octal, or unicode escape
    inside an ANSI-C quote is ``backslash``. A function body written as
    parentheses is ``subshell``. Call depth over the cap is recorded on the
    shell state instead of here.
    """
    found: set[str] = set()
    for command, _carry, _may_fail, _follows in _split_shell_commands(run_text):
        if command.lstrip().startswith("#"):
            continue
        tokens = _scan_command_tokens(command)
        for tok in tokens:
            if tok.glob:
                found.add("glob")
            if tok.backslash:
                found.add("backslash")
            if tok.brace:
                found.add("brace")
            if tok.here:
                found.add("here-string")
            if tok.proc:
                found.add("process-substitution")
            if tok.subshell:
                found.add("subshell")
            if tok.text.startswith("~") and not _known_tilde(tok.text):
                found.add("tilde")
        texts = [tok.text for tok in tokens]
        index = 0
        limit = len(tokens)
        previous = -1
        while index < limit:
            if index <= previous:
                raise AssertionError("command token scan did not advance")
            previous = index
            tok = tokens[index]
            if tok.plain and tok.text == "for":
                found.add("for-binding")
            if tok.plain and tok.text == "case":
                found.add("case")
            if tok.plain and tok.text in _COMPOUND_KEYWORDS:
                index += 1
                continue
            if tok.plain:
                span = _leading_redirect_span(texts, index)
                if span:
                    index += span
                    continue
            matched = _ASSIGNMENT_WORD.match(tok.text)
            if matched:
                if matched.group(1) == "IFS":
                    found.add("ifs")
                index += 1
                continue
            break
        previous = index - 1
        while index < limit:
            if index <= previous:
                raise AssertionError("command token scan did not advance")
            previous = index
            tok = tokens[index]
            nxt = tokens[index + 1].text if index + 1 < limit else ""
            if tok.plain and tok.text in ("command", "builtin") and nxt and not nxt.startswith("-"):
                index += 1
                continue
            if (
                tok.plain
                and tok.text in ("command", "builtin")
                and nxt.startswith("-")
                and nxt not in ("-v", "-V")
            ):
                found.add("command-option")
            break
        if index >= limit:
            continue
        cmd = tokens[index]
        if cmd.subshell:
            found.add("subshell")
        if not cmd.plain:
            found.add("command-word")
            continue
        name = cmd.text
        if name == "eval":
            found.add("eval")
        elif name == "trap":
            found.add("trap")
        elif name == "alias":
            found.add("alias")
        elif name in (".", "source"):
            found.add("source")
        elif name in ("exec", "env"):
            found.add("wrapper")
        elif name == "coproc":
            found.add("coproc")
        elif name in _BINDING_COMMANDS:
            found.add("binding")
        elif name == "set" and any(item.text == "--" for item in tokens[index + 1 :]):
            found.add("set--")
        elif name == "cd" and any(
            item.text == "--" or (item.text.startswith("-") and item.text != "-")
            for item in tokens[index + 1 :]
        ):
            found.add("cd-option")
        elif name in ("bash", "sh", "dash") and any(
            item.text == "-c" or not item.plain for item in tokens[index + 1 :]
        ):
            found.add("shell-c")
    return tuple(name for name in _UNMODELED_ORDER if name in found)


def _run_digest(run_text: str) -> str:
    """sha256 of one step's run text. The allowlist pins this digest."""
    return hashlib.sha256(run_text.encode("utf-8")).hexdigest()


def _unmodeled_allowlist() -> dict[tuple[str, str, str], str]:
    """Map (workflow, job, step) to the pinned sha256 of that step's run text."""
    rows: dict[tuple[str, str, str], str] = {}
    text = _ALLOWLIST_PATH.read_text(encoding="utf-8")
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        path, job, step, digest = stripped.split("\t")
        rows[(path, job, step)] = digest
    return rows


def _unmodeled_allowed(path: str, job: str, step: str, run_text: str) -> bool:
    """True when this step's row pins the digest of ``run_text``.

    Any other run text, including a stale row, is not exempt.
    """
    digest = _unmodeled_allowlist().get((path, job, step))
    if digest is None:
        return False
    return digest == _run_digest(run_text)


def _archive_copied_onto_book(
    run_text: str,
    cwd: str,
    *,
    errexit: bool = True,
    allow_unmodeled: bool = False,
) -> bool:
    """True when a kept state copies the archive onto the book, or the run is rejected.

    A run that contains an unmodeled construct is rejected. Call depth over the
    cap is rejected the same way. ``allow_unmodeled`` skips that rejection and
    still reports a modeled copy. The checker sets the flag only when the
    step's run text matches its allowlist digest.
    """
    if not allow_unmodeled and _unmodeled_constructs(run_text):
        return True
    for state in _shell_states(run_text, cwd, errexit=errexit):
        if state.unmodeled and not allow_unmodeled:
            return True
        archive = any(
            _path_is_archive(item, from_glob)
            for item, from_glob, live in zip(
                state.paths, state.path_globs, state.path_live
            )
            if live
        )
        book = any(
            _is_book_dashboard_target(item)
            for item, live in zip(state.paths, state.path_live)
            if live
        )
        if archive and book:
            return True
    return False


def _path_is_archive(path: str, from_glob: bool) -> bool:
    """True when ``path`` names the archive, a file inside it, or a literal ancestor.

    A pathname expansion that matched only an ancestor directory does not copy
    the archive. ``docs/archive/*`` and ``docs/archive/.`` are not that case:
    the shell copies the directory contents, and those operands are not globs.
    """
    if path == ARCHIVE_BENCHMARK_DASHBOARD or path.startswith(
        ARCHIVE_BENCHMARK_DASHBOARD + "/"
    ):
        return True
    if ARCHIVE_BENCHMARK_DASHBOARD.startswith(path + "/"):
        return not from_glob
    return False


def _is_archive_path(path: str) -> bool:
    if path == ARCHIVE_BENCHMARK_DASHBOARD or path.startswith(
        ARCHIVE_BENCHMARK_DASHBOARD + "/"
    ):
        return True
    return ARCHIVE_BENCHMARK_DASHBOARD.startswith(path + "/")


def _is_book_dashboard_target(path: str) -> bool:
    return (
        path == BOOK_DASHBOARD_DIR
        or path == BOOK_BENCHMARK_DASHBOARD
        or path.startswith(BOOK_BENCHMARK_DASHBOARD + "/")
    )


def _folded_action_inputs(with_block: dict) -> dict[str, object]:
    """Map with-keys onto action input names.

    A lone key matches ignoring case, and spaces in the key become underscores.
    Actions rejects a second key that repeats an earlier key ignoring case, so
    publish_dir together with Publish_Dir never runs. Keeping the later value is
    defensive only. Keys that are not equal ignoring case, such as publish_dir
    and "Publish Dir", both load and share one input name, and the later value
    is the one recorded here.
    """
    folded: dict[str, object] = {}
    for key, value in with_block.items():
        folded[str(key).replace(" ", "_").lower()] = value
    return folded


def _known_false(value: object) -> bool:
    """Unset and false are the only allowed force_orphan and single-commit values."""
    if value is None or value is False:
        return True
    if isinstance(value, str):
        return value.strip().upper() == "FALSE"
    return False


def _known_true(value: object) -> bool:
    """True when an Actions boolean input is the YAML bool or the string TRUE."""
    if value is True:
        return True
    if isinstance(value, str):
        return value.strip().upper() == "TRUE"
    return False


def _is_pages_publisher(step: dict) -> bool:
    uses = str(step.get("uses") or "").lower()
    return any(marker in uses for marker in _PAGES_USE_MARKERS)


def _normalize_cwd(raw: object) -> str:
    if not isinstance(raw, str) or not raw.strip():
        return ""
    return _posix_norm(_strip_workspace(raw.strip()))


def _defaults_cwd(defaults: object) -> str:
    if not isinstance(defaults, dict):
        return ""
    run = defaults.get("run")
    if not isinstance(run, dict):
        return ""
    return _normalize_cwd(run.get("working-directory"))


def _job_cwd(data: dict, job: dict) -> str:
    workflow_cwd = _defaults_cwd(data.get("defaults"))
    job_cwd = _defaults_cwd(job.get("defaults"))
    if job_cwd:
        return job_cwd
    return workflow_cwd


def _step_cwd(step: dict, job_cwd: str) -> str:
    raw = step.get("working-directory")
    if not isinstance(raw, str) or not raw.strip():
        return job_cwd
    return _normalize_cwd(raw)


def _defaults_shell(defaults: object) -> str:
    if not isinstance(defaults, dict):
        return ""
    run = defaults.get("run")
    if not isinstance(run, dict):
        return ""
    shell = run.get("shell")
    if isinstance(shell, str) and shell.strip():
        return shell.strip()
    return ""


def _step_shell(step: dict, job: dict, data: dict) -> str:
    """Shell template from the step, then the job defaults, then the workflow."""
    raw = step.get("shell")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    job_shell = _defaults_shell(job.get("defaults"))
    if job_shell:
        return job_shell
    return _defaults_shell(data.get("defaults"))


def _template_errexit(shell: str) -> bool:
    """Errexit at the start of a step.

    An unset shell is the GitHub bash template and starts on. ``bash {0}``
    does not pass ``-e`` and starts off. Words after ``{0}`` are script
    arguments. A template whose program is not bash, sh, or dash starts off.
    """
    if not shell.strip():
        return True
    parts = shell.split()
    if "{0}" in parts:
        # Words after the script placeholder are arguments to the script.
        words = parts[: parts.index("{0}")]
    else:
        words = parts
    if not words:
        return True
    base = words[0].replace("\\", "/").rsplit("/", 1)[-1]
    if base not in ("bash", "sh", "dash"):
        return False
    enabled = False
    index = 1
    previous = 0
    while index < len(words):
        if index <= previous:
            raise AssertionError("shell template scan did not advance")
        previous = index
        arg = words[index]
        if arg == "--":
            break
        if arg in ("+o", "-o"):
            nxt = words[index + 1] if index + 1 < len(words) else ""
            if nxt and nxt[0] not in "+-":
                if nxt == "errexit":
                    enabled = arg == "-o"
                index += 2
                continue
            index += 1
            continue
        if len(arg) >= 2 and arg[0] in "+-" and arg[1:].isalpha() and "e" in arg[1:]:
            enabled = arg[0] == "-"
        index += 1
    return enabled


def _quoted_literal(inner: str) -> str | None:
    text = inner.strip()
    if len(text) < 2:
        return None
    quote = text[0]
    if quote not in "'\"" or text[-1] != quote:
        return None
    body = text[1:-1]
    if "\\" in body or quote in body:
        return None
    return body


def _reduce_literal_expressions(value: str) -> str | None:
    """Concatenate literal text and quoted-literal expressions.

    Returns None when an expression is not a quoted literal, or is unclosed.
    The scan raises if its index does not advance.
    """
    if "${{" not in value:
        return value
    parts: list[str] = []
    index = 0
    previous = -1
    steps = 0
    bound = len(value) + 1
    while True:
        steps += 1
        if steps > bound or index <= previous:
            raise AssertionError("expression scan did not advance")
        previous = index
        start = value.find("${{", index)
        if start < 0:
            parts.append(value[index:])
            return "".join(parts)
        parts.append(value[index:start])
        end = value.find("}}", start + 3)
        if end < 0:
            return None
        literal = _quoted_literal(value[start + 3 : end])
        if literal is None:
            return None
        parts.append(literal)
        next_index = end + 2
        if next_index <= index:
            raise AssertionError("expression scan did not advance")
        index = next_index


def _pages_input_path(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    reduced = _reduce_literal_expressions(value)
    if reduced is None:
        return None
    return _posix_norm(reduced.strip())


def _docs_destination_forbidden(norm: str) -> bool:
    if norm == "dashboard":
        return True
    return norm == _LIVE_DASHBOARD_DEST or norm.startswith(_LIVE_DASHBOARD_DEST + "/")


def _publish_dir_hits_archive(norm: str) -> bool:
    return norm == ARCHIVE_BENCHMARK_DASHBOARD or norm.startswith(
        ARCHIVE_BENCHMARK_DASHBOARD + "/"
    )


def _same_repo_path(value: object, expected: str) -> bool:
    """True when value is the expected workspace path.

    A value whose first non-space character is `/` is a different directory.
    `./` and a trailing slash still match.
    """
    if not isinstance(value, str):
        return False
    text = value.strip()
    if text.startswith("/"):
        return False
    return _posix_norm(text) == _posix_norm(expected)


def _explicit_false(value: object) -> bool:
    """YAML false or the string false. Unset is not false."""
    if value is False:
        return True
    if isinstance(value, str):
        return value.strip().upper() == "FALSE"
    return False


def _jamesives_branch_ok(value: object) -> bool:
    """Unset, blank, or gh-pages. Any other branch name is not."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() in ("", "gh-pages")
    return False


def _repository_name_unset(value: object) -> bool:
    return value is None or value == ""


def _is_jamesives_deploy(step: dict) -> bool:
    uses = str(step.get("uses") or "").lower()
    return _JAMESIVES_DEPLOY in uses


def _jamesives_target_root(value: object) -> bool:
    """True when target-folder deploys onto the worktree root.

    A missing value is the action's empty target. `.`, `/`, and a path that
    normalizes to empty are that same root. A non-string, and an expression
    that is not a quoted literal, are not judged here.
    """
    if value is None:
        return True
    return _pages_input_path(value) == ""


def _jamesives_alert_data(norm: str) -> bool:
    return norm == BENCHMARK_ALERT_DESTINATION_DIR or norm.startswith(
        BENCHMARK_ALERT_DESTINATION_DIR + "/"
    )


def _assert_docs_jamesives_publish(
    inputs: dict[str, object], *, path: str, step_name: str
) -> None:
    """folder, target-folder, single-commit, branch, and force are what this action deploys.

    target-folder must name a directory other than the worktree root, the
    published dashboard, and the alert data directory. single-commit must be
    unset or a known false. branch must be unset, blank, or gh-pages. force
    must be an explicit false. Other inputs on a documentation step are not
    read.
    """
    folder = _pages_input_path(inputs.get("folder"))
    if folder is not None and _publish_dir_hits_archive(folder):
        raise AssertionError(
            f"{path}: {step_name} folder must stay off {ARCHIVE_BENCHMARK_DASHBOARD}"
        )
    raw_target = inputs.get("target-folder")
    if _jamesives_target_root(raw_target):
        raise AssertionError(
            f"{path}: {step_name} target-folder must not be the worktree root"
        )
    target = _pages_input_path(raw_target)
    if target is not None and _docs_destination_forbidden(target):
        raise AssertionError(
            f"{path}: {step_name} target-folder must not replace the published dashboard"
        )
    if target is not None and _jamesives_alert_data(target):
        raise AssertionError(
            f"{path}: {step_name} target-folder must not replace "
            f"{BENCHMARK_ALERT_DESTINATION_DIR}"
        )
    if not _jamesives_branch_ok(inputs.get("branch")):
        raise AssertionError(
            f"{path}: {step_name} branch must stay unset or "
            f"{BENCHMARK_ALERT_PUBLISH_BRANCH!r}, got {inputs.get('branch')!r}"
        )
    if not _known_false(inputs.get("single-commit")):
        raise AssertionError(
            f"{path}: {step_name} single-commit must stay unset or false"
        )
    if not _explicit_false(inputs.get("force")):
        raise AssertionError(f"{path}: {step_name} force must be false")


def _assert_docs_pages_publish(step: dict, *, path: str) -> None:
    step_name = str(step.get("name") or "<unnamed>")
    with_block = step.get("with")
    if not isinstance(with_block, dict):
        raise AssertionError(f"{path}: {step_name} missing with:")
    inputs = _folded_action_inputs(with_block)
    if _is_jamesives_deploy(step):
        _assert_docs_jamesives_publish(inputs, path=path, step_name=step_name)
        return
    if not _known_false(inputs.get("force_orphan")):
        raise AssertionError(
            f"{path}: {step_name} force_orphan must stay unset or false"
        )
    destination = inputs.get("destination_dir")
    if destination is not None:
        reduced = _pages_input_path(destination)
        if reduced is not None and _docs_destination_forbidden(reduced):
            raise AssertionError(
                f"{path}: {step_name} destination_dir must not replace the published dashboard"
            )
    publish_dir = _pages_input_path(inputs.get("publish_dir"))
    if publish_dir is not None and _publish_dir_hits_archive(publish_dir):
        raise AssertionError(
            f"{path}: {step_name} publish_dir must stay off {ARCHIVE_BENCHMARK_DASHBOARD}"
        )
    if not _known_true(inputs.get("keep_files")):
        raise AssertionError(f"{path}: {step_name} keep_files must stay true")


def _assert_jamesives_alert_publish(
    inputs: dict[str, object], *, path: str, step_name: str
) -> None:
    """Keys github-pages-deploy-action reads for the alert publish.

    folder and target-folder must be the benchmark_data paths. A leading `/`
    does not match. single-commit must be unset or a known false. branch must
    be unset, blank, or gh-pages. repository-name must be unset or the empty
    string. A value that is only space does not pass. force must be
    an explicit false; unset is not false.
    """
    folder = inputs.get("folder")
    target = inputs.get("target-folder")
    if not _same_repo_path(folder, _JAMESIVES_FOLDER):
        raise AssertionError(
            f"{path}: {step_name} folder must be {_JAMESIVES_FOLDER}, got {folder!r}"
        )
    if not _same_repo_path(target, _JAMESIVES_TARGET):
        raise AssertionError(
            f"{path}: {step_name} target-folder must be {_JAMESIVES_TARGET}, "
            f"got {target!r}"
        )
    if not _known_false(inputs.get("single-commit")):
        raise AssertionError(
            f"{path}: {step_name} single-commit must stay unset or false"
        )
    if not _jamesives_branch_ok(inputs.get("branch")):
        raise AssertionError(
            f"{path}: {step_name} branch must stay unset or {BENCHMARK_ALERT_PUBLISH_BRANCH!r}, "
            f"got {inputs.get('branch')!r}"
        )
    if not _repository_name_unset(inputs.get("repository-name")):
        raise AssertionError(f"{path}: {step_name} repository-name must stay unset")
    if not _explicit_false(inputs.get("force")):
        raise AssertionError(f"{path}: {step_name} force must be false")


def assert_benchmark_alert_gh_pages_publish(
    text: str, *, path: str = "benchmark_alert.yml"
) -> None:
    """A step whose uses contains gh-pages or github-pages is checked.

    When that uses also contains github-pages-deploy-action, the step is held to folder,
    target-folder, single-commit, branch, repository-name, and force. folder
    and target-folder must be the benchmark_data paths, and a leading slash
    does not match. single-commit must be unset or a known false. branch must
    be unset, blank, or gh-pages. repository-name must be unset or the empty
    string. A value that is only space does not pass. force must be
    an explicit false. The peaceiris input names on that step are not read.

    Otherwise the step is read as peaceiris. publish_dir must be
    ./docs/benchmark_data, destination_dir must be dashboard/benchmark_data,
    and publish_branch must be gh-pages. external_repository must be unset or
    the empty string. force_orphan must be unset or a known false. Known false
    is YAML false, or a string that is false after surrounding space is removed
    and the letters are uppercased.
    """
    jobs = _workflow_jobs(text, path=path)
    gh_pages_steps: list[dict] = []
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            raise AssertionError(f"{path}: job {job_name!r} is not a mapping")
        steps = job.get("steps")
        if not isinstance(steps, list):
            raise AssertionError(f"{path}: job {job_name!r} missing steps")
        for step in steps:
            if isinstance(step, dict) and _is_pages_publisher(step):
                gh_pages_steps.append(step)
    if not gh_pages_steps:
        raise AssertionError(
            f"{path}: missing {PEACEIRIS_GH_PAGES} publish step "
            f"({BENCHMARK_ALERT_GH_PAGES_STEP!r})"
        )
    if not any(
        BENCHMARK_ALERT_GH_PAGES_STEP in str(step.get("name") or "")
        for step in gh_pages_steps
    ):
        raise AssertionError(
            f"{path}: missing step named {BENCHMARK_ALERT_GH_PAGES_STEP!r}"
        )
    for step in gh_pages_steps:
        step_name = str(step.get("name") or "<unnamed>")
        with_block = step.get("with")
        if not isinstance(with_block, dict):
            raise AssertionError(f"{path}: {step_name} missing with:")
        inputs = _folded_action_inputs(with_block)
        if _is_jamesives_deploy(step):
            _assert_jamesives_alert_publish(inputs, path=path, step_name=step_name)
            continue
        publish_dir = inputs.get("publish_dir")
        destination_dir = inputs.get("destination_dir")
        if publish_dir in ("./docs", "./docs/"):
            raise AssertionError(
                f"{path}: publish_dir must not be ./docs (would publish the whole tree)"
            )
        if destination_dir in ("dashboard",):
            raise AssertionError(
                f"{path}: destination_dir must not be bare dashboard "
                "(overwrites doc subtree)"
            )
        if publish_dir != BENCHMARK_ALERT_PUBLISH_DIR:
            raise AssertionError(
                f"{path}: expected publish_dir {BENCHMARK_ALERT_PUBLISH_DIR!r}, "
                f"got {publish_dir!r}"
            )
        if destination_dir != BENCHMARK_ALERT_DESTINATION_DIR:
            raise AssertionError(
                f"{path}: expected destination_dir {BENCHMARK_ALERT_DESTINATION_DIR!r}, "
                f"got {destination_dir!r}"
            )
        if inputs.get("publish_branch") != BENCHMARK_ALERT_PUBLISH_BRANCH:
            raise AssertionError(
                f"{path}: publish_branch must be {BENCHMARK_ALERT_PUBLISH_BRANCH!r}, "
                f"got {inputs.get('publish_branch')!r}"
            )
        external = inputs.get("external_repository")
        if external not in (None, ""):
            raise AssertionError(f"{path}: external_repository must stay unset")
        if not _known_false(inputs.get("force_orphan")):
            raise AssertionError(f"{path}: force-push input must stay unset or false")


def assert_docs_no_archive_benchmark_dashboard_copy(
    text: str, *, path: str = "docs.yml"
) -> None:
    """Documentation must not copy the archived dashboard onto the book dashboard directory.

    A step whose uses contains gh-pages or github-pages is checked. When that
    uses also contains github-pages-deploy-action, the step is held to folder,
    target-folder, single-commit, branch, and force. folder and target-folder use the same
    normalization as publish_dir, including a dropped leading slash. folder
    must stay off docs/archive/benchmark_dashboard and files under it.
    Ancestors are not that check. A missing folder does not raise.
    target-folder must be present. A missing value, a blank value, and a path
    that normalizes to empty are the worktree root, and that root raises.
    ".", "/", and dashboard/benchmark_dashboard/../.. are that root.
    target-folder must not be dashboard or dashboard/benchmark_dashboard, or a
    path under that directory, and must not be dashboard/benchmark_data or a
    path under it. single-commit must be unset or a known false. branch must
    be unset, blank, or gh-pages. force must be YAML false or the false
    string. Unset force is not false. Other inputs on that step are not read.

    Otherwise the step is read as peaceiris. force_orphan must stay unset or a
    known false. Known false is YAML false, or a string that is false after
    surrounding space is removed and the letters are uppercased. publish_dir
    must stay off the archive directory and files under it. Ancestors such as
    docs and docs/archive are not that check. destination_dir must not be
    dashboard or dashboard/benchmark_dashboard, or a path under that directory.
    A quoted literal expression is reduced before those path checks. Another
    destination stays allowed while keep_files is true. keep_files must stay
    true.

    working-directory is read from the step, then the job defaults, then the
    workflow defaults. A github.workspace expression and the GITHUB_WORKSPACE
    prefixes are stripped before that directory is used. cd and pushd use the
    second word. An option in the pushd word is not a directory. popd pops the
    directory stack and does not read a directory word. A directory change
    before a newline or ; replaces the directory for later commands. A
    directory change before ||, or before && when another command follows,
    keeps the earlier directory beside the new one, including when the next
    command is flush against && or ||. A command after && or ||, including an
    assignment-only command, may not run, so the earlier state is kept beside
    the new one. A directory change before a single |
    or a single & does not apply. set +e, set "+e", set +o errexit, and
    set -o errexit change errexit, including when the option word is quoted.
    An assignment, builtin, or command prefix may stand in front of set.
    A set inside an if compound or after && or || keeps the earlier errexit
    beside the new one. set +e keeps the earlier directory beside a
    later cd or pushd until set -e. The shell template is read from the step,
    then the job defaults.run, then the workflow defaults.run. An unset shell
    starts with errexit on. A bash, sh, or dash template starts with errexit
    on only when it passes -e or -o errexit. bash {0} starts with errexit off.
    Words after {0} are script arguments and do not change errexit.
    shopt -u -o errexit and shopt -uo errexit turn errexit off, and
    shopt -s -o errexit turns it on. A redirection operator that contains & or |
    is not a command separator. A function body runs when that function is
    called, and the call binds the function's arguments. cd - uses the
    previous directory, including the workspace root. Distinct previous
    directories stay in their states. An OLDPWD assignment sets that directory when the value is not empty.
    An empty value does not name the workspace root, and cd - stays in the
    current directory. A cd stores the previous directory in OLDPWD, and a
    later cd of that parameter uses it. CDPATH is searched for a cd operand
    with no slash, including a CDPATH prefix assignment on that cd. A
    workspace prefix in that value is resolved from the workspace root. A
    stored variable in a directory word is expanded, including when the word
    is quoted, when the value holds a parameter, and when more text follows
    the parameter in the word. A single-quoted assignment value is not
    expanded, and a workspace prefix inside that value is not stripped. A
    $GITHUB_WORKSPACE, ${GITHUB_WORKSPACE}, or GITHUB_WORKSPACE prefix is
    resolved from the workspace root.     cd with no operand uses HOME when HOME
    is set. ~, ~-, and ~+ expand when an unquoted assignment is stored, and
    on an unquoted cd operand or an unquoted copy operand, including a slash
    after the tilde. A quoted tilde stays literal. A tilde that came from a
    parameter stays literal. pushd +N rotates the directory stack. A run
    block that contains an unmodeled construct is rejected. The constructs
    are found on parsed command words after quote removal, ANSI-C $'...'
    decoding, locale $"..." quotes, and empty-quote joins. Those quote forms
    are also decoded on operand words before the path is resolved. Locale
    quotes use double-quote escapes and keep a backslash bash keeps. A decoded
    ANSI-C backslash stays in the path word, and a quoted trailing space or
    tab stays on that word. Compound
    keywords if, then, else, elif, fi, do, done, for, while, until, case,
    esac, in, !, {, and } are not commands. They are: a command name that is
    not a plain literal (command-word); eval; trap; alias; source (. or
    source); an unquoted glob character (*, ?, or [); an unquoted backslash,
    and a hex, octal, or unicode \\u or \\U escape inside an ANSI-C quote;
    set --; brace expansion; a subshell, including a function body written
    as parentheses; exec or env (wrapper); command or builtin followed by an
    option other than -v or -V (command-option); cd -P, cd --, or another cd
    option (cd-option); printf, read, mapfile, readarray, declare, typeset,
    local, readonly, export, or getopts (binding); an IFS assignment or an
    IFS append; a here-string; a process substitution; bash, sh, or dash
    with -c or a non-literal argument (shell-c); a for-loop variable binding
    (for-binding); a case statement (case); a coproc prefix (coproc); and a
    tilde form other than ~, ~-, ~+, or a slash after one of those (tilde).
    Call depth over the cap is rejected the same way.
    A row in scripts/ci/pages_unmodeled_allowlist.txt exempts one step only
    while the sha256 of that step's run text equals the digest in the row.
    The columns are the workflow path, the job key, the step name, and the
    digest. The exemption skips the unmodeled-construct rejection and the
    call-depth rejection. An edit voids the exemption. A copy the checker
    models is still reported. The entries are docs.yml build-and-deploy Build API
    documentation, docs.yml build-and-deploy Check for broken links,
    benchmark-dashboard.yml benchmark-and-deploy Prepare Dashboard Assets,
    and benchmark-dashboard.yml benchmark-and-deploy Verify deployed assets.
    The errexit scan, the paren scan, the backtick scan, the shell word scan,
    and the shell template scan raise if the index does not advance. The shell scan raises if its index does not
    advance. A quoted if, elif, then, else, or fi is not a reserved word. A
    relative word is joined onto the current directory. A word that begins
    with / is resolved from the workspace root. A quoted metacharacter stays
    literal. More than one match fails that
    directory change and keeps earlier copies. While errexit is on, later
    commands in that state do not run. Distinct shell states are capped at 32, and passing that
    cap raises. 32 states do not raise. 33 states raise. A quoted literal expression scan raises if its index does not
    advance. The
    copy command is cp, mv, or rsync, matched by basename. A leading command
    or builtin word is skipped before
    cd, pushd, popd, and a copy, including when that word is quoted. A leading
    { group token is skipped the same way. A leading redirection is skipped
    the same way, including a file-descriptor redirection and more than one
    redirection. A
    leading if, elif, then, else, fi, do, done, for, while, until, case,
    esac, in, !, or a brace-group token is skipped when the word is
    unquoted, so a copy or directory change after then or do is read,
    including when it shares the command with then or else. A cd, pushd, popd, or
    assignment-only command inside an if compound is kept together with the
    state from before that command. A later copy is checked against each of
    those states. An unconditional cd, pushd, popd, or assignment still
    replaces the state. That scan raises if its index does not advance.
    command
    followed by an option is left in place. A leading NAME=value is skipped.
    An assignment-only command expands a workspace prefix and a stored
    parameter in the value, then stores it when no unexpanded $name and no
    backtick remain. A single-quoted dollar is stored escaped. += appends
    to the stored value. A single-quoted dollar stays escaped in a later
    ordinary word. eval of a parameter, and a trap body taken from a
    parameter, parse that value again, so a modeled copy on an exempt step
    is still reported.
    A later copy word that is $name, ${name}, $n, or ${n} uses it, including
    a one-character name and more text in the same word. An unquoted expansion
    splits on space, tab, and newline, including a function argument. A quoted
    expansion stays one field. An unquoted operand is pathname-expanded after
    that split, including a function argument. A quoted operand stays literal.
    set stores operands that do not start with - or +. set -- still ends
    options. cp and mv contribute a
    --target-directory= or --target= value. echo, or echo -n, of one literal
    path is reduced when $(...) or backticks are the whole word, including an
    assignment value before the recordable check. The check
    reads one step at a time.

    Untested classes: a copy split across multiple steps; a copy performed by a
    uses: action; a command word other than cp, mv, or rsync, aside from the
    rejected constructs named above; a |, &, or ; inside a command
    substitution; actions/deploy-pages; actions/upload-pages-artifact; a
    destination_dir, publish_dir, folder, or target-folder expression that is
    not a quoted literal; a command substitution other than echo or echo -n
    of one literal path; a pushd directory that is not the second word; a
    glued -t destination; a working-directory expression other than
    github.workspace; any input other than folder, target-folder,
    single-commit, branch, and force on a documentation step whose uses
    contains github-pages-deploy-action; a folder or target-folder that
    begins with a backslash; a parameter expansion other than $name,
    ${name}, $n, and ${n}; a cd of $RUNNER_TEMP; a copy run through sudo,
    time, xargs, or nohup; an assignment prefix in front of command cd. The
    allowlist exemption covers one step only while the sha256 of its run
    text matches scripts/ci/pages_unmodeled_allowlist.txt. It skips the
    unmodeled-construct rejection and the call-depth rejection. A modeled
    copy on an exempt step is still reported. A stale or edited row is not
    exempt.
    """
    data = _workflow_document(text, path=path)
    jobs = _require_jobs(data, path=path)
    for job_name, job in jobs.items():
        if not isinstance(job, dict):
            raise AssertionError(f"{path}: job {job_name!r} is not a mapping")
        steps = job.get("steps")
        if not isinstance(steps, list):
            raise AssertionError(f"{path}: job {job_name!r} missing steps")
        job_cwd = _job_cwd(data, job)
        for step in steps:
            if not isinstance(step, dict):
                continue
            if _is_pages_publisher(step):
                _assert_docs_pages_publish(step, path=path)
            run_text = _step_run_text(step)
            if not run_text.strip():
                continue
            if _archive_copied_onto_book(
                run_text,
                _step_cwd(step, job_cwd),
                errexit=_template_errexit(_step_shell(step, job, data)),
                allow_unmodeled=_unmodeled_allowed(
                    path, job_name, str(step.get("name", "")), run_text
                ),
            ):
                step_name = step.get("name", "<unnamed>")
                raise AssertionError(
                    f"{path}: step {step_name!r} copies {ARCHIVE_BENCHMARK_DASHBOARD} "
                    f"onto {BOOK_DASHBOARD_DIR}"
                )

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
    if shutil.which("pwsh") is None:
        raise AssertionError("pwsh is required to run the Actions runner wrapper")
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


LOCKFILE_SCRIPT = ROOT / "scripts" / "ci" / "check-committed-lockfiles.sh"
ROOT_DENY = ROOT / "deny.toml"
# Stand-in cargo exits 7 when an invocation targets this lockfile.
FAIL_LOCK_ENV = "CHECK_LOCKFILES_FAIL"


def committed_lockfiles() -> list[str]:
    listed = subprocess.check_output(
        ["git", "ls-files", "*Cargo.lock"],
        cwd=ROOT,
        text=True,
    ).split()
    return listed


def write_fake_cargo(directory: Path) -> Path:
    cargo = directory / "cargo"
    cargo.write_text(
        """#!/usr/bin/env python3
import os
import sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["CARGO_ARGS_LOG"], "a", encoding="utf-8") as handle:
    handle.write(" ".join(args) + "\\n")
fail = os.environ.get("CHECK_LOCKFILES_FAIL", "")
if not fail:
    raise SystemExit(0)
joined = " ".join(args)
if f"--file {fail}" in joined:
    raise SystemExit(7)
parent = Path(fail).parent
manifest = "Cargo.toml" if str(parent) == "." else f"{parent.as_posix()}/Cargo.toml"
if "--manifest-path" in args:
    index = args.index("--manifest-path")
    if index + 1 < len(args) and args[index + 1] == manifest:
        raise SystemExit(7)
raise SystemExit(0)
""",
        encoding="utf-8",
    )
    cargo.chmod(0o755)
    return cargo


def run_lockfile_script(
    mode: str,
    *,
    log_path: Path,
    fake_dir: Path,
    fail_lock: str = "",
    script: Path = LOCKFILE_SCRIPT,
    cwd: Path = ROOT,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PATH"] = f"{fake_dir}:{env.get('PATH', '')}"
    env["CARGO_ARGS_LOG"] = str(log_path)
    if fail_lock:
        env[FAIL_LOCK_ENV] = fail_lock
    else:
        env.pop(FAIL_LOCK_ENV, None)
    return subprocess.run(
        ["bash", str(script), mode],
        cwd=cwd,
        env=env,
        check=False,
        text=True,
        capture_output=True,
    )


def install_script_copy(repo: Path, script_text: str) -> Path:
    dest = repo / "scripts" / "ci"
    dest.mkdir(parents=True)
    target = dest / "check-committed-lockfiles.sh"
    target.write_text(script_text, encoding="utf-8")
    target.chmod(0o755)
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
    return target


def _call_checker(fn, *args, **kwargs):
    """Turn a non-assertion exception from the checker into AssertionError."""
    try:
        return fn(*args, **kwargs)
    except AssertionError:
        raise
    except Exception as exc:
        raise AssertionError(
            f"{getattr(fn, '__name__', fn)} raised {type(exc).__name__}: {exc}"
        ) from exc


_PAGES_BRANCH_ORACLE = 'peace=\'peaceiris/actions-gh-pages\'\nrun-none=\'\'\nrun-str=\'abc\'\nrun-list=\'a\\nb\'\nrun-miss=\'\'\nrun-int=\'1\'\nrun-blank=\'  \'\nres:docs/book/*:=\'docs/book\'\nres:docs/book/:=\'docs/book\'\nres:file:=\'file\'\nres:../x:docs/a=\'docs/x\'\nres:/*:=\'\'\nres:./a:=\'a\'\nres:a\\b:c=\'c/a/b\'\nres:  a  :=\'a\'\nres:docs/book/dashboard/*:docs=\'docs/docs/book/dashboard\'\npar:("\\")"):0=6\npar:("\\"):0=4\npar:("\\:0=2\npar:(:0=0\npar:(abc):0=4\npar:(\')\'):0=4\npar:("a\\nb"):0=7\npar:(()):0=3\npar:(a):1=2\ntick:`a`=2\ntick:`\\``=3\ntick:`=0\ntick:`a\\=2\ntick:`a\\b`=4\ntick:`\\n`=3\nwords:a b=[(\'a\', False, None, False), (\'b\', False, None, False)]\nwords:$(echo *)=[(\'$(echo *)\', False, None, False)]\nwords:`echo *`=[(\'`echo *`\', False, None, False)]\nwords:$(a=[(\'$(a\', False, None, False)]\nwords:a$(b)c=[(\'a$(b)c\', False, None, False)]\nwords:$()=[(\'$()\', False, None, False)]\nwords: \t=[]\nwords:a*=[(\'a*\', False, \'a*\', False)]\nwords:\'a*\'=[(\'a*\', True, None, False)]\nwords:"a*"=[(\'a*\', True, None, False)]\nwords:Z=[(\'Z\', False, None, False)]\nwords:$(*)=[(\'$(*)\', False, None, False)]\nwords:a$(b*)c=[(\'a$(b*)c\', False, None, False)]\nwords:`*`=[(\'`*`\', False, None, False)]\nwords:cmd $(echo a)=[(\'cmd\', False, None, False), (\'$(echo a)\', False, None, False)]\nwords:\'if\' cp=[(\'if\', True, None, False), (\'cp\', False, None, False)]\nwords:if cp=[(\'if\', False, None, False), (\'cp\', False, None, False)]\nwords:=[]\nwords:a\\ b=[(\'a\\\\\', False, None, False), (\'b\', False, None, False)]\nend:&>:0:=2\nend:&>:0:>=2\nend:&>>:0:=3\nend:&:0:=0\nend:|:0:=0\nend:|&:0:=0\nend:|&:1:a=1\nend:a& b:1:a=1\nend:>& x:1:>=2\nend:echo>&2:5:echo>=7\nend:echo&>f:5:echo=5\nend:echo&>>f:5:echo=5\nend:a>&&b:2:a>=2\nend:Z>&1:1:Z>=1\nend:2>&-:2:2>=4\nend:<&0:1:<=1\nend:echo> &:5:echo> =5\nend:echo>\t&:6:echo>\t=7\nend:&\n:0:=0\nend:&>file:0:=6\nend:a&>&b:2:a>=2\nend:foo>&:4:foo>=5\nend:x|&y:1:x=1\nend:&:5:=5\nend:|:1:ab=1\nsplit:a&&b=[(\'a\', True, True, False), (\'b\', True, False, True)]\nsplit:a||b=[(\'a\', True, True, False), (\'b\', True, False, True)]\nsplit:a|b=[(\'a\', False, False, False), (\'b\', True, False, False)]\nsplit:a&b=[(\'a\', False, False, False), (\'b\', True, False, False)]\nsplit:a;b=[(\'a\', True, False, False), (\'b\', True, False, False)]\nsplit:a\nb=[(\'a\', True, False, False), (\'b\', True, False, False)]\nsplit:ab&&cd=[(\'ab\', True, True, False), (\'cd\', True, False, True)]\nsplit:true&&=[(\'true\', True, False, False)]\nsplit:true||=[(\'true\', True, True, False)]\nsplit:a|&b=[(\'a\', False, False, False), (\'b\', True, False, False)]\nsplit:echo foo>&2=[(\'echo foo>&2\', True, False, False)]\nsplit:echo foo&>bar=[(\'echo foo&>bar\', True, False, False)]\nsplit:cmd>file=[(\'cmd>file\', True, False, False)]\nsplit:\'a&&b\'=[("\'a&&b\'", True, False, False)]\nsplit:a\\\nb=[(\'ab\', True, False, False)]\nsplit:a&=[(\'a\', False, False, False)]\nsplit:&b=[(\'b\', True, False, False)]\nsplit:a&&=[(\'a\', True, False, False)]\nsplit:a\n\nb=[(\'a\', True, False, False), (\'b\', True, False, False)]\nsplit:a; ;b=[(\'a\', True, False, False), (\'b\', True, False, False)]\nsplit:>& x && y=[(\'>& x\', True, True, False), (\'y\', True, False, True)]\nsplit:echo> & z=[(\'echo> & z\', True, False, False)]\nsplit:a>&&b=[(\'a>\', True, True, False), (\'b\', True, False, True)]\ndu-cd=\'.\'\ndu-cd2=\'docs\'\ndu-push=\'.\'\ndu-pushopt=\'.\'\ndu-pushd=\'docs\'\ndu-pop=\'prev\'\ndu-pop0=\'here\'\ndu-other=None\ndu-empty!IndexError:list index out of range\nrepo:=False\nrepo:/tmp=False\nrepo:docs=True\nrepo:no-such-dir-xyz=False\nrepo:..=False\nrepo:docs/archive=True\nrepo:scripts=True\nuses:=False\nuses:-=False\nuses:.=False\nuses:/=False\nuses:a/b=False\nuses:archive=True\nuses:Archive=True\nuses:docs=True\nuses-miss=False\nuses-Z=False\ncdpath:docs=\'docs/archive\'\ncdpath::docs=\'docs/archive\'\ncdpath:docs:=\'docs/archive\'\ncdpath:=None\ncdpath:/tmp:docs=\'docs/archive\'\ncdpath:nope=None\ncdpath:docs/archive=None\ncdpath-abs=None\nout:[\'cd\']=[(\'docs\', ())]\nout:[\'cd\', \'-\']=[(\'scripts\', ())]\nout:[\'cd\', \'archive\']=[(\'docs/archive\', ())]\nout:[\'pushd\', \'-P\']=[(\'docs\', ())]\nout:[\'pushd\', \'archive\']=[(\'docs/archive\', (\'docs\',))]\nout:[\'popd\']=[(\'docs\', ())]\nout:[\'cd\', \'docs/arch*\']=[(\'docs/docs/arch*\', ())]\nout:[\'cd\', \'nope\']=None\nout:[]!IndexError:list index out of range\nnext:[]:True=True\nnext:[\'builtin\', \'set\', \'-e\']:False=True\nnext:[\'command\', \'set\', \'+e\']:True=False\nnext:[\'eval\', \'set\', \'-e\']:False=True\nnext:[\'FOO=1\', \'set\', \'-e\']:False=True\nnext:[\'set\', \'-e\']:False=True\nnext:[\'set\', \'+e\']:True=False\nnext:[\'set\', \'--\', \'-e\']:False=False\nnext:[\'set\', \'-ex\']:False=True\nnext:[\'set\', \'-x\']:True=True\nnext:[\'set\', \'+o\', \'errexit\']:True=False\nnext:[\'set\', \'-o\', \'errexit\']:False=True\nnext:[\'set\', \'-o\', \'-e\']:True=True\nnext:[\'set\', \'-Z\']:True=True\nnext:[\'set\', \'-e\', \'--\', \'+e\']:False=True\nnext:[\'builtin\', \'set\', \'--\', \'a\']:True=True\nnext:[\'set\']:True=True\nnext:[\'command\', \'-v\', \'set\', \'-e\']:False=False\nbase:bin/cp=\'cp\'\nbase:cp=\'cp\'\nbase:a\\b\\cp=\'cp\'\nbase:a/b/c=\'c\'\nbase:/cp=\'cp\'\nbase:C:\\Windows\\bash=\'bash\'\nexp:$A=\'b\'\nexp:${A}=\'b\'\nexp:$1=\'one\'\nexp:${10}=\'${10}\'\nexp:$10=\'one0\'\nexp:$_=\'u\'\nexp:${}=\'${}\'\nexp:$(echo $A)=\'$(echo $A)\'\nexp:`echo`=\'`echo`\'\nexp:$A$B=\'bb\'\nexp:${A}x=\'bx\'\nexp:$Ax=\'$Ax\'\nexp:plain=\'plain\'\nexp:$=\'$\'\nexp:${A=\'${A\'\nexp:$1x=\'onex\'\nexp:${1}=\'one\'\nexp:${B}=\'b\'\nexp:pre${A}post=\'prebpost\'\nexp:${_}=\'u\'\nasg:a:b=\'a:b\'\nasg::docs=\':docs\'\nasg:docs:=\'docs:\'\nasg:$A:b=\'b:b\'\nasg:docs=\'docs\'\nasg:=\'\'\nasg:a::b=\'a::b\'\npos:[\'set\', \'--\', \'a\']=[\'a\']\npos:[\'FOO=1\', \'set\', \'--\', \'a\']=[\'a\']\npos:[\'builtin\', \'set\', \'--\', \'a\']=[\'a\']\npos:[\'command\', \'set\', \'--\', \'$1\']=[\'$1\']\npos:[\'eval\', \'set\', \'--\', \'a\']=[\'a\']\npos:[\'notset\']=None\npos:[\'set\', \'-e\']=None\npos:[\'set\', \'--\']=[]\npos:[\'builtin\', \'command\', \'set\', \'--\', \'z\']=[\'z\']\nedge:abc:3=True\nedge:abc:1=False\nedge:abc:0=False\nedge:a_b:1=False\nedge:a_b:2=False\nedge::0=True\nskip:\'  a\'=2\nskip:\'\\ta\'=1\nskip:\'a\'=0\nskip:\' \\t \'=3\nskip:\'\'=0\nbrace:{a}=2\nbrace:{a{b}c}=6\nbrace:{=None\nbrace:a{b=None\nbrace:{a\'}\'b}=6\nbrace:{a"}"b}=6\nbrace:{a\\}b}=3\nbrace:x=None\nmatch:publish() { cp a b; }=(\'publish\', \' cp a b; \', 21)\nmatch:function publish { cp a b; }=(\'publish\', \' cp a b; \', 28)\nmatch:function  publish  ()  { body }=(\'publish\', \' body \', 31)\nmatch:not a function=None\nmatch:xpublish() { }=(\'xpublish\', \' \', 14)\nmatch:publish () { cp; }=(\'publish\', \' cp; \', 18)\nmatch:Date().toISOString()=None\nmatch:a_b() { z }=(\'a_b\', \' z \', 11)\nmatch:function() { }=None\nmatch: pre() { }=None\nread:=False\nread:/=False\nread:..=False\nread:docs/../scripts=False\nread:scripts/ci/test_workflow_policy.py=True\nread:missing-file-xyz=False\nstrip:[\'cp\', \'a\', \'>\', \'f\']=([\'cp\', \'a\'], [False, False], [None, None], [False, False])\nstrip:[\'cp\', \'>&2\']=([\'cp\'], [False], [None], [False])\nstrip:[\'cp\', \'"f"\']=([\'cp\', \'"f"\'], [False, True], [None, None], [False, False])\nstrip:[\'2>\', \'f\', \'cp\']=([\'2>\', \'f\', \'cp\'], [False, False, False], [None, None, None], [False, False, False])\nstrip:[\'cp\', \'a\', \'2>&1\']=([\'cp\', \'a\'], [False, False], [None, None], [False, False])\nstrip:[\'>\']=([], [], [], [])\nstrip:[\'cp\']=([\'cp\'], [False], [None], [False])\nalias:[\'alias\']=None\nalias:[\'alias\', \'a=b\']=(\'a\', \'b\')\nalias:[\'alias\', \'a=b=c\']=(\'a\', \'b=c\')\nalias:[\'alias\', \'=b\']=None\nalias:[\'alias\', \'1bad=cd\']=None\nalias:[\'alias\', \'a=\']=(\'a\', \'\')\nex1=\'cd docs extra\'\nex2=\'cd docs\'\nex3="\'e\'"\nex4=\'other\'\nex5=\'e\'\nshopt:[\'--\', \'expand_aliases\']=(True, False)\nshopt:[\'-s\', \'--\']=(False, False)\nshopt:[\'-o\', \'errexit\']=(True, False)\nshopt:[\'-\', \'expand_aliases\']=(True, False)\nshopt:[\'-s\']=(True, False)\nshopt:[\'--\']=(True, False)\nshopt:[\'-so\', \'errexit\']=(True, False)\nshopt:[]=(True, False)\nshopt:[\'-u\', \'expand_aliases\']=(True, False)\nshopt:[\'-s\', \'-u\', \'expand_aliases\']=(True, False)\nshopt:[\'-s\', \'globstar\']=(True, False)\ntmpl:=True\ntmpl:   =True\ntmpl:{0}=True\ntmpl:bash=False\ntmpl:bash -e=True\ntmpl:bash -ex=True\ntmpl:bash +e=False\ntmpl:bash -o errexit=True\ntmpl:bash +o errexit=False\ntmpl:bash -- -e=False\ntmpl:/bin/bash -e=True\ntmpl:bash.exe -e=False\ntmpl:C:\\bin\\bash -e=True\ntmpl:pwsh -e=False\ntmpl:dash -e=True\ntmpl:sh -e=True\ntmpl:Z -e=False\ntmpl:bash -e {0}=True\ntmpl:bash {0} -e=False\ntmpl:bash -o -e=True\ntmpl:bash +o -e=True\ntmpl:bash -e -x=True\ntmpl:dash=False\ntmpl:sh=False\nred:plain=\'plain\'\nred:${{ \'a\' }}=\'a\'\nred:pre${{ \'mid\' }}post=\'premidpost\'\nred:${{ \'a\' }}${{ \'b\' }}=\'ab\'\nred:${{ \'dashboard\'=None\nred:${{=None\nred:no=\'no\'\nred:${{ \'a\\b\' }}=None\nred:${{ github.workspace }}=None\nred:x${{ \'y\' }}z${{ \'w\' }}=\'xyzw\'\nkf:None=True\nkt:None=False\nef:None=False\nbr:None=True\nru:None=True\ntr:None=True\nkf:False=True\nkt:False=False\nef:False=True\nbr:False=False\nru:False=False\ntr:False=False\nkf:True=False\nkt:True=True\nef:True=False\nbr:True=False\nru:True=False\ntr:True=False\nkf:\'false\'=True\nkt:\'false\'=False\nef:\'false\'=True\nbr:\'false\'=False\nru:\'false\'=False\ntr:\'false\'=False\nkf:\' FALSE \'=True\nkt:\' FALSE \'=False\nef:\' FALSE \'=True\nbr:\' FALSE \'=False\nru:\' FALSE \'=False\ntr:\' FALSE \'=False\nkf:\'true\'=False\nkt:\'true\'=True\nef:\'true\'=False\nbr:\'true\'=False\nru:\'true\'=False\ntr:\'true\'=False\nkf:\' TRUE \'=False\nkt:\' TRUE \'=True\nef:\' TRUE \'=False\nbr:\' TRUE \'=False\nru:\' TRUE \'=False\ntr:\' TRUE \'=False\nkf:1=False\nkt:1=False\nef:1=False\nbr:1=False\nru:1=False\ntr:1=False\nkf:\'${{ true }}\'=False\nkt:\'${{ true }}\'=False\nef:\'${{ true }}\'=False\nbr:\'${{ true }}\'=False\nru:\'${{ true }}\'=False\ntr:\'${{ true }}\'=False\nkf:\'\'=False\nkt:\'\'=False\nef:\'\'=False\nbr:\'\'=True\nru:\'\'=True\ntr:\'\'=True\npub:{}=False\njiv:{}=False\npub:{\'uses\': None}=False\njiv:{\'uses\': None}=False\npub:{\'uses\': \'Peaceiris/actions-gh-pages@v4\'}=True\njiv:{\'uses\': \'Peaceiris/actions-gh-pages@v4\'}=False\npub:{\'uses\': \'Z\'}=False\njiv:{\'uses\': \'Z\'}=False\npub:{\'uses\': \'JamesIves/github-pages-deploy-action@v4\'}=True\njiv:{\'uses\': \'JamesIves/github-pages-deploy-action@v4\'}=True\nforb:None!AttributeError:\'NoneType\' object has no attribute \'startswith\'\narch:None!AttributeError:\'NoneType\' object has no attribute \'startswith\'\npip:None=None\nforb:\'\'=False\narch:\'\'=False\npip:\'\'=\'\'\nforb:\'dashboard\'=True\narch:\'dashboard\'=False\npip:\'dashboard\'=\'dashboard\'\nforb:\'dashboard/benchmark_dashboard\'=True\narch:\'dashboard/benchmark_dashboard\'=False\npip:\'dashboard/benchmark_dashboard\'=\'dashboard/benchmark_dashboard\'\nforb:\'other\'=False\narch:\'other\'=False\npip:\'other\'=\'other\'\nforb:\'dashboard/benchmark_dashboard/x\'=True\narch:\'dashboard/benchmark_dashboard/x\'=False\npip:\'dashboard/benchmark_dashboard/x\'=\'dashboard/benchmark_dashboard/x\'\nforb:\'/dashboard\'=False\narch:\'/dashboard\'=False\npip:\'/dashboard\'=\'dashboard\'\nsame1=True\nsame2=False\nsame3=False\nglob1=\'[*]\'\nglob2=\'a\'\nhas1=True\nhas2=False\necho1=\'a\'\necho2=\'a\'\necho3=None\nun1=\'a/b\'\nun2=\'a b\'\nun3="$(echo \'$a\')"\nrec1=True\nrec2=False\nrec3=False\nlook1=\'b\'\nlook2=\'x\'\nlook3=None\nlook4=None\nlook5=\'\'\nlook6=None\nsig:set -- a=[(\'\', True, False, (), \'\', (\'a\',), False, (), None)]\nsig:builtin set +e=[(\'\', False, False, (), \'\', (), False, (), None)]\nsig:command set +e=[(\'\', False, False, (), \'\', (), False, (), None)]\nsig:eval set +e=[(\'\', False, False, (), \'\', (), False, (), None)]\nsig:FOO=1\nset -e=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:cd=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:pushd=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:pushd -P=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:popd=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:OLDPWD=docs\ncd -=[(\'docs\', True, False, (), \'\', (), False, (), None)]\nsig:shopt -s expand_aliases\nalias e=\'true\'\ne=[(\'\', True, False, (), \'\', (), True, ((\'e\', \'true\'),), None)]\nsig:trap \'true\' EXIT=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:trap -- \'true\' EXIT=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:trap \'true\' EXIT INT=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:trap - EXIT=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:. missing-file-xyz=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:f() { true; }\nf a=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:set +e\ncd nope=[(\'\', False, False, (), \'\', (), False, (), None), (\'nope\', False, False, (), \'\', (), False, (), None)]\nsig:true && cd nope=[(\'\', True, False, (), \'\', (), False, (), None), (\'nope\', True, False, (), \'\', (), False, (), None)]\nsig:true || cd nope=[(\'\', True, False, (), \'\', (), False, (), None), (\'nope\', True, False, (), \'\', (), False, (), None)]\nsig:cd nope && true=[(\'\', True, False, (), \'\', (), False, (), None), (\'nope\', True, False, (), \'\', (), False, (), None)]\nsig:alias=[(\'\', True, False, (), \'\', (), False, (), None)]\nsig:alias e=\'cd docs\'\ne=[(\'\', True, False, (), \'\', (), False, ((\'e\', \'cd docs\'),), None)]\nsig:shopt -s expand_aliases\nalias e=\'cd docs && true\'\ne=[(\'\', True, False, (), \'\', (), True, ((\'e\', \'cd docs && true\'),), None), (\'docs\', True, False, (), \'\', (), True, ((\'e\', \'cd docs && true\'),), None)]\nsig:a() { b; }\nb() { c; }\nc() { d; }\nd() { e; }\ne() { f; }\nf() { cd docs; }\na=[(\'docs\', True, False, (), \'\', (), False, (), None)]\ncall!AssertionError:boom raised RuntimeError: crash\ndoc:bad!AssertionError:p.yml: workflow YAML is invalid: invalid\nal:bad!AssertionError:p.yml: workflow YAML is invalid: invalid\ndoc:list!AssertionError:p.yml: workflow root is not a mapping\nal:list!AssertionError:p.yml: workflow root is not a mapping\ndoc:nojobs!AssertionError:p.yml: missing jobs\nal:nojobs!AssertionError:p.yml: missing jobs\ndoc:emptyjobs!AssertionError:p.yml: missing jobs\nal:emptyjobs!AssertionError:p.yml: missing jobs\ndoc:jobscalar!AssertionError:p.yml: job \'j\' is not a mapping\nal:jobscalar!AssertionError:p.yml: job \'j\' is not a mapping\ndoc:nosteps!AssertionError:p.yml: job \'j\' missing steps\nal:nosteps!AssertionError:p.yml: job \'j\' missing steps\ndoc:scalarstep=None\nal:scalarstep!AssertionError:p.yml: missing peaceiris/actions-gh-pages publish step (\'Deploy dashboard to GitHub Pages\')\nal-name!AssertionError:p.yml: missing step named \'Deploy dashboard to GitHub Pages\'\nal-with!AssertionError:p.yml: Deploy dashboard to GitHub Pages missing with:\nal-unnamed!AssertionError:p.yml: missing step named \'Deploy dashboard to GitHub Pages\'\ndocs-keep!AssertionError:p.yml: <unnamed> keep_files must stay true\ndocs-ok=None\npad=(None,)\nspan-gt=2\nspan-Z=0\nspan-empty=0\nspan-lt=2\nspan-ll=2\nspan-gtgt=2\nspan-amp=2\nm-bad=ok\nm-list=p.yml: workflow root is not a mapping\nm-jobs=p.yml: missing jobs\nm-def-alert=benchmark_alert.yml: missing jobs\nm-def-docs=docs.yml: missing jobs\nm-jobscalar=p.yml: job \'build\' is not a mapping\nm-nosteps=p.yml: job \'build\' missing steps\nm-al-job=p.yml: job \'build\' is not a mapping\nm-al-steps=p.yml: job \'build\' missing steps\nm-missing-pub=p.yml: missing peaceiris/actions-gh-pages publish step (\'Deploy dashboard to GitHub Pages\')\nm-name=p.yml: missing step named \'Deploy dashboard to GitHub Pages\'\nm-with=p.yml: Deploy dashboard to GitHub Pages missing with:\nm-whole=p.yml: publish_dir must not be ./docs (would publish the whole tree)\nm-bare=p.yml: destination_dir must not be bare dashboard (overwrites doc subtree)\nm-pub=p.yml: expected publish_dir \'./docs/benchmark_data\', got \'./other\'\nm-dest=p.yml: expected destination_dir \'dashboard/benchmark_data\', got \'other\'\nm-branch=p.yml: publish_branch must be \'gh-pages\', got \'main\'\nm-ext=p.yml: external_repository must stay unset\nm-force=p.yml: force-push input must stay unset or false\nm-keep=p.yml: <unnamed> keep_files must stay true\nm-copy=p.yml: step \'Copy\' copies docs/archive/benchmark_dashboard onto docs/book/dashboard\nm-copy-unnamed=p.yml: step \'<unnamed>\' copies docs/archive/benchmark_dashboard onto docs/book/dashboard\nm-fix=\'ok\'\nm-call=boom raised RuntimeError: crash\nm-cap=shell state cap exceeded: 33\nm-j-folder=p.yml: Deploy folder must stay off docs/archive/benchmark_dashboard\nm-j-root=p.yml: Deploy target-folder must not be the worktree root\nm-j-dash=p.yml: Deploy target-folder must not replace the published dashboard\nm-j-alert=p.yml: Deploy target-folder must not replace dashboard/benchmark_data\nm-j-branch=p.yml: Deploy branch must stay unset or \'gh-pages\', got \'main\'\nm-j-single=p.yml: Deploy single-commit must stay unset or false\nm-j-force=p.yml: Deploy force must be false\nm-orphan=p.yml: Deploy force_orphan must stay unset or false\nm-ddest=p.yml: Deploy destination_dir must not replace the published dashboard\nm-dpub=p.yml: Deploy publish_dir must stay off docs/archive/benchmark_dashboard\nm-a-folder=p.yml: Deploy dashboard to GitHub Pages folder must be docs/benchmark_data, got \'other\'\nm-a-target=p.yml: Deploy dashboard to GitHub Pages target-folder must be dashboard/benchmark_data, got \'other\'\nm-a-single=p.yml: Deploy dashboard to GitHub Pages single-commit must stay unset or false\nm-a-branch=p.yml: Deploy dashboard to GitHub Pages branch must stay unset or \'gh-pages\', got \'main\'\nm-a-repo=p.yml: Deploy dashboard to GitHub Pages repository-name must stay unset\nm-a-force=p.yml: Deploy dashboard to GitHub Pages force must be false\nresolve-star2=\'docs\'\ntick-end=2\nend-amp=5\nchain6=\'done\'\nchain9=\'done\'\ncycle=\'$B\'\nfn-esc=(\' \\n\', {\'a\': \' echo "\\\\""; \'})\nstrip2:([\'cp\', \'>\', \'f\'], [False, False, True])=([\'cp\', \'>\', \'f\'], [False, False, True], [None, None, None], [False, False, False])\nstrip2:([\'cp\', \'>\', \'f\'], [False, True, False])=([\'cp\', \'>\', \'f\'], [False, True, False], [None, None, None], [False, False, False])\nstrip2:([\'x\', \'>\', \'f\'], [True, False, False])=([\'x\'], [True], [None], [False])\nstrip2:([\'>\', \'f\'], [False, False])=([], [], [], [])\nstrip2:([\'cp\', \'>&2\', \'f\'], [False, False, False])=([\'cp\', \'>&2\', \'f\'], [False, False, False], [None, None, None], [False, False, False])\nstrip2:([\'cp\', \'>\', \'f\', \'>\', \'g\'], [False, False, False, False, False])=([\'cp\'], [False], [None], [False])\nalias2=\'cd docs a b\'\nshopt2:[\'-s\', \'expand_aliases\', \'errexit\']=(False, True)\nshopt2:[\'-so\', \'errexit\', \'expand_aliases\']=(True, True)\nshopt2:[\'-s\', \'--\', \'expand_aliases\']=(False, True)\nshopt2:[\'--\', \'-s\', \'expand_aliases\']=(False, False)\ntmpl2:bash -o errexit +e=False\ntmpl2:bash -ex +e=False\ntmpl2:bash +e -o errexit=True\nalert-two=p.yml: expected publish_dir \'./docs/benchmark_data\', got \'./other\'\ndocs-nowith=p.yml: Deploy missing with:\nalert-unnamed=p.yml: <unnamed> folder must be docs/benchmark_data, got \'other\'\nfn-q=(\'("\\\\")\', {})\nfn-after-quote=(\'echo "\\\\""\\n \', {\'a\': \' true; \'})\nfn-after-z=(\'"Z"\\n \', {\'a\': \' true; \'})\nwords-bt=[(\'`echo a`\', False, None, False), (\'b\', False, None, False)]\ntmpl-o=False\nst-def=True\nclone-trap=\'cd\'\ndepth-plain=1\ndepth-q=1\nalias-eq=None\nread-dot=False\nread-abs=False\nread-slash=True\nquote-end=(\'"\\\\\', {})\ndollar-end=[(\'a$\', False, None, False)]\ndollar-scan=(\'a$\', {})\nsubst-fn=(\'$( \\nf() { true; }\', {})\nglued-subst=\'$(echo)x\'\nglued-tick=\'a$b`echo`x\'\nglued-word=[(\'`echo a`b\', False, None, False)]\nparen-escape=5\ntick-escape=4\nunset-brace=\'${NOTSET}x\'\ntemplate-plus=False\nconditional-eval=[\'\', \'scripts\']\nfn-open=(\'f() { true\', {})\nbrace-quote=5\nquote-hides=("\' echo\\nf() { true; }", {})\nfn-gap=(\'f() echo\\n{ true; }\', {})\nquoted-glob=[\'scripts*\']\nconditional-set=[True, False]\nalias-chain=[\'scripts\']\nglob-pushd=[(\'scripts\', (\'\',))]\nconditional-positionals=[(), (\'x\',)]\ntwo-assign=[\'a\']\ndouble-redirect=([\'echo\'], [False], [None], [False])\nexit-trap=[\'scripts\']\npositional-skip=[\'a\', \'b\']\nworkspace-colon=\'/scripts:/docs:\'\nsubst-after=(\'$(echo)\\n \', {\'f\': \' true; \'})\nempty-oldpwd=[\'\']\nalias-groups=[\'scripts\', \'docs\']\nalias-plain=[\'\', \'scripts\']\nalias-pieces=[\'scripts/docs\']'
def _pages_branch_results() -> str:
    out = []
    def add(name, fn):
        try:
            out.append(name + "=" + repr(fn()))
        except Exception as exc:
            text = str(exc)
            marker = "workflow YAML is invalid: "
            if marker in text:
                text = text.split(marker, 1)[0] + marker + "invalid"
            out.append(name + "!" + type(exc).__name__ + ":" + text)
    S = _ShellState
    def st(**kw):
        base = dict(cwd="", stack=(), env=(), paths=[], errexit=True, oldpwd="",
                    positionals=(), expand_aliases=False, aliases=(),
                    exit_trap=None, stopped=False, oldpwd_set=False, unmodeled="")
        base.update(kw)
        return S(base["cwd"], base["stack"], base["env"], list(base["paths"]),
                 base["errexit"], base["oldpwd"], base["positionals"],
                 base["expand_aliases"], base["aliases"], base["exit_trap"],
                 base["stopped"], base["oldpwd_set"], base["unmodeled"])
    add("peace", lambda: PEACEIRIS_GH_PAGES)
    add("run-none", lambda: _step_run_text({"run": None}))
    add("run-str", lambda: _step_run_text({"run": "abc"}))
    add("run-list", lambda: _step_run_text({"run": ["a", "b"]}))
    add("run-miss", lambda: _step_run_text({}))
    add("run-int", lambda: _step_run_text({"run": 1}))
    add("run-blank", lambda: _step_run_text({"run": "  "}))
    for token, cwd in [
        ("docs/book/*", ""), ("docs/book/", ""), ("file", ""),
        ("../x", "docs/a"), ("/*", ""), ("./a", ""), ("a\\b", "c"),
        ("  a  ", ""), ("docs/book/dashboard/*", "docs"),
    ]:
        add("res:"+token+":"+cwd, lambda token=token, cwd=cwd: _resolve_run_path(token, cwd))
    for text, start in [
        ('("\\")")', 0), ('("\\")', 0), ('("\\', 0), ("(", 0), ("(abc)", 0),
        ("(')')", 0), ('("a\\nb")', 0), ("(())", 0), ("(a)", 1),
    ]:
        add("par:"+text+":"+str(start), lambda text=text, start=start: _closing_paren(text, start))
    for text in ["`a`", "`\\``", "`", "`a\\", "`a\\b`", "`\\n`"]:
        add("tick:"+text, lambda text=text: _closing_backtick(text, 0))
    for text in [
        "a b", "$(echo *)", "`echo *`", "$(a", "a$(b)c", "$()", " \t",
        "a*", "'a*'", '"a*"', "Z", "$(*)", "a$(b*)c", "`*`", "cmd $(echo a)",
        "'if' cp", "if cp", "", "a\\ b",
    ]:
        add("words:"+text, lambda text=text: _shell_words(text))
    samples = [
        ("&>", 0, ""), ("&>", 0, ">"), ("&>>", 0, ""), ("&", 0, ""),
        ("|", 0, ""), ("|&", 0, ""), ("|&", 1, "a"), ("a& b", 1, "a"),
        (">& x", 1, ">"), ("echo>&2", 5, "echo>"), ("echo&>f", 5, "echo"),
        ("echo&>>f", 5, "echo"), ("a>&&b", 2, "a>"), ("Z>&1", 1, "Z>"),
        ("2>&-", 2, "2>"), ("<&0", 1, "<"), ("echo> &", 5, "echo> "),
        ("echo>\t&", 6, "echo>\t"), ("&\n", 0, ""), ("&>file", 0, ""),
        ("a&>&b", 2, "a>"), ("foo>&", 4, "foo>"), ("x|&y", 1, "x"),
        ("&", 5, ""), ("|", 1, "ab"),
    ]
    for text, index, current in samples:
        add(
            "end:"+text+":"+str(index)+":"+current,
            lambda text=text, index=index, current=current: _redirect_operator_end(text, index, current),
        )
    for text in [
        "a&&b", "a||b", "a|b", "a&b", "a;b", "a\nb", "ab&&cd", "true&&",
        "true||", "a|&b", "echo foo>&2", "echo foo&>bar", "cmd>file",
        "'a&&b'", "a\\\nb", "a&", "&b", "a&&", "a\n\nb", "a; ;b",
        ">& x && y", "echo> & z", "a>&&b",
    ]:
        add("split:"+text, lambda text=text: _split_shell_commands(text))
    add("du-cd", lambda: _directory_update(["cd"], ".", []))
    add("du-cd2", lambda: _directory_update(["cd", "docs"], "", []))
    add("du-push", lambda: _directory_update(["pushd"], ".", []))
    add("du-pushopt", lambda: _directory_update(["pushd", "-P"], ".", ["s"]))
    add("du-pushd", lambda: _directory_update(["pushd", "docs"], "", []))
    add("du-pop", lambda: _directory_update(["popd"], "here", ["prev"]))
    add("du-pop0", lambda: _directory_update(["popd"], "here", []))
    add("du-other", lambda: _directory_update(["true"], ".", []))
    add("du-empty", lambda: _directory_update([], ".", []))
    for logical in ["", "/tmp", "docs", "no-such-dir-xyz", "..", "docs/archive", "scripts"]:
        add("repo:"+logical, lambda logical=logical: _repo_dir(logical))
    env = {"CDPATH": "docs"}
    for word in ["", "-", ".", "/", "a/b", "archive", "Archive", "docs"]:
        add("uses:"+word, lambda word=word: _cd_uses_cdpath(word, env))
    add("uses-miss", lambda: _cd_uses_cdpath("archive", {}))
    add("uses-Z", lambda: _cd_uses_cdpath("archive", {"Z": "docs"}))
    for cdpath in ["docs", ":docs", "docs:", "", "/tmp:docs", "nope", "docs/archive"]:
        add("cdpath:"+cdpath, lambda cdpath=cdpath: _cdpath_directory("archive", "", cdpath))
    add("cdpath-abs", lambda: _cdpath_directory("/tmp", "", "docs"))
    state = st(cwd="docs", env=(("CDPATH", "docs"),), oldpwd="scripts", oldpwd_set=True)
    for rest, quoted, globs in [
        (["cd"], [False], [None]),
        (["cd", "-"], [False, False], [None, None]),
        (["cd", "archive"], [False, False], [None, None]),
        (["pushd", "-P"], [False, False], [None, None]),
        (["pushd", "archive"], [False, False], [None, None]),
        (["popd"], [False], [None]),
        (["cd", "docs/arch*"], [False, False], [None, "docs/arch*"]),
        (["cd", "nope"], [False, False], [None, None]),
        ([], [], []),
    ]:
        add(
            "out:"+repr(rest),
            lambda rest=rest, quoted=quoted, globs=globs: _directory_outcomes(rest, quoted, globs, state),
        )
    for words, enabled in [
        ([], True),
        (["builtin", "set", "-e"], False),
        (["command", "set", "+e"], True),
        (["eval", "set", "-e"], False),
        (["FOO=1", "set", "-e"], False),
        (["set", "-e"], False),
        (["set", "+e"], True),
        (["set", "--", "-e"], False),
        (["set", "-ex"], False),
        (["set", "-x"], True),
        (["set", "+o", "errexit"], True),
        (["set", "-o", "errexit"], False),
        (["set", "-o", "-e"], True),
        (["set", "-Z"], True),
        (["set", "-e", "--", "+e"], False),
        (["builtin", "set", "--", "a"], True),
        (["set"], True),
        (["command", "-v", "set", "-e"], False),
    ]:
        add(
            "next:"+repr(words)+":"+str(enabled),
            lambda words=words, enabled=enabled: _next_errexit(words, [False]*len(words), enabled),
        )
    for word in ["bin/cp", "cp", "a\\b\\cp", "a/b/c", "/cp", "C:\\Windows\\bash"]:
        add("base:"+word, lambda word=word: _command_basename(word))
    envd = {"A": "b", "B": "$A", "GITHUB_WORKSPACE": "root", "_": "u"}
    pos = ("one", "two")
    for word in ["$A", "${A}", "$1", "${10}", "$10", "$_", "${}", "$(echo $A)",
                 "`echo`", "$A$B", "${A}x", "$Ax", "plain", "$", "${A", "$1x",
                 "${1}", "${B}", "pre${A}post", "${_}"]:
        add("exp:"+word, lambda word=word: _expand_parameters(word, envd, pos))
    for value in ["a:b", ":docs", "docs:", "$A:b", "docs", "", "a::b"]:
        add("asg:"+value, lambda value=value: _expand_assignment_value(value, envd, pos))
    for words in [
        ["set", "--", "a"],
        ["FOO=1", "set", "--", "a"],
        ["builtin", "set", "--", "a"],
        ["command", "set", "--", "$1"],
        ["eval", "set", "--", "a"],
        ["notset"],
        ["set", "-e"],
        ["set", "--"],
        ["builtin", "command", "set", "--", "z"],
    ]:
        add("pos:"+repr(words), lambda words=words: _positional_words(words))
    for text, index in [("abc", 3), ("abc", 1), ("abc", 0), ("a_b", 1), ("a_b", 2), ("", 0)]:
        add("edge:"+text+":"+str(index), lambda text=text, index=index: _word_edge(text, index))
    for text, index in [("  a", 0), ("\ta", 0), ("a", 0), (" \t ", 0), ("", 0)]:
        add("skip:"+repr(text), lambda text=text, index=index: _skip_horizontal_space(text, index))
    for text in ["{a}", "{a{b}c}", "{", "a{b", "{a'}'b}", '{a"}"b}', "{a\\}b}", "x"]:
        add("brace:"+text, lambda text=text: _matching_brace(text, text.find("{") if "{" in text else 0))
    for text in [
        "publish() { cp a b; }",
        "function publish { cp a b; }",
        "function  publish  ()  { body }",
        "not a function",
        "xpublish() { }",
        "publish () { cp; }",
        "Date().toISOString()",
        "a_b() { z }",
        "function() { }",
        " pre() { }",
    ]:
        add("match:"+text, lambda text=text: _match_function(text, 0))
    for logical in ["", "/", "..", "docs/../scripts", "scripts/ci/test_workflow_policy.py", "missing-file-xyz"]:
        add("read:"+logical, lambda logical=logical: _read_workspace_file(logical) is not None)
    strips = [
        (["cp", "a", ">", "f"], [False, False], [None, None]),
        (["cp", ">&2"], [False, False], [None, None]),
        (["cp", '"f"'], [False, True], [None, None]),
        (["2>", "f", "cp"], [False, False, False], [None, None, None]),
        (["cp", "a", "2>&1"], [False]*3, [None]*3),
        ([">"], [False], [None]),
        (["cp"], [], []),
    ]
    for words, quoted, globs in strips:
        add(
            "strip:"+repr(words),
            lambda words=words, quoted=quoted, globs=globs: _strip_trailing_redirects(words, quoted, globs),
        )
    for words in [["alias"], ["alias", "a=b"], ["alias", "a=b=c"], ["alias", "=b"], ["alias", "1bad=cd"], ["alias", "a="]]:
        add("alias:"+repr(words), lambda words=words: _alias_binding(words))
    alias_state = st(expand_aliases=True, aliases=(("e", "cd docs"),))
    add("ex1", lambda: _expand_one_alias("e extra", alias_state))
    add("ex2", lambda: _expand_one_alias("e", alias_state))
    add("ex3", lambda: _expand_one_alias("'e'", alias_state))
    add("ex4", lambda: _expand_one_alias("other", alias_state))
    off = st(expand_aliases=False, aliases=(("e", "cd"),))
    add("ex5", lambda: _expand_one_alias("e", off))
    for args, errexit, expand in [
        (["--", "expand_aliases"], True, False),
        (["-s", "--"], False, False),
        (["-o", "errexit"], True, False),
        (["-", "expand_aliases"], True, False),
        (["-s"], True, False),
        (["--"], True, False),
        (["-so", "errexit"], False, False),
        ([], True, False),
        (["-u", "expand_aliases"], True, True),
        (["-s", "-u", "expand_aliases"], True, False),
        (["-s", "globstar"], True, False),
    ]:
        add(
            "shopt:"+repr(args),
            lambda args=args, errexit=errexit, expand=expand: _read_shopt(args, errexit, expand),
        )
    for shell in [
        "", "   ", "{0}", "bash", "bash -e", "bash -ex", "bash +e",
        "bash -o errexit", "bash +o errexit", "bash -- -e", "/bin/bash -e",
        "bash.exe -e", "C:\\bin\\bash -e", "pwsh -e", "dash -e", "sh -e",
        "Z -e", "bash -e {0}", "bash {0} -e", "bash -o -e", "bash +o -e",
        "bash -e -x", "dash", "sh",
    ]:
        add("tmpl:"+shell, lambda shell=shell: _template_errexit(shell))
    for value in ["plain", "${{ 'a' }}", "pre${{ 'mid' }}post", "${{ 'a' }}${{ 'b' }}",
                  "${{ 'dashboard'", "${{", "no", "${{ 'a\\b' }}", "${{ github.workspace }}",
                  "x${{ 'y' }}z${{ 'w' }}"]:
        add("red:"+value, lambda value=value: _reduce_literal_expressions(value))
    for value in [None, False, True, "false", " FALSE ", "true", " TRUE ", 1, "${{ true }}", ""]:
        add("kf:"+repr(value), lambda value=value: _known_false(value))
        add("kt:"+repr(value), lambda value=value: _known_true(value))
        add("ef:"+repr(value), lambda value=value: _explicit_false(value))
        add("br:"+repr(value), lambda value=value: _jamesives_branch_ok(value))
        add("ru:"+repr(value), lambda value=value: _repository_name_unset(value))
        add("tr:"+repr(value), lambda value=value: _jamesives_target_root(value))
    for step in [{}, {"uses": None}, {"uses": "Peaceiris/actions-gh-pages@v4"},
                 {"uses": "Z"}, {"uses": "JamesIves/github-pages-deploy-action@v4"}]:
        add("pub:"+repr(step), lambda step=step: _is_pages_publisher(step))
        add("jiv:"+repr(step), lambda step=step: _is_jamesives_deploy(step))
    for value in [None, "", "dashboard", "dashboard/benchmark_dashboard", "other",
                  "dashboard/benchmark_dashboard/x", "/dashboard"]:
        add("forb:"+repr(value), lambda value=value: _docs_destination_forbidden(value))
        add("arch:"+repr(value), lambda value=value: _publish_dir_hits_archive(value))
        add("pip:"+repr(value), lambda value=value: _pages_input_path(value))
    add("same1", lambda: _same_repo_path("./docs/benchmark_data/", "docs/benchmark_data"))
    add("same2", lambda: _same_repo_path("/docs/benchmark_data", "docs/benchmark_data"))
    add("same3", lambda: _same_repo_path(1, "docs/benchmark_data"))
    add("glob1", lambda: _glob_escape("*"))
    add("glob2", lambda: _glob_escape("a"))
    add("has1", lambda: _has_glob("a*"))
    add("has2", lambda: _has_glob("abc"))
    add("echo1", lambda: _echo_inner("$(echo a)"))
    add("echo2", lambda: _echo_inner("`echo -n a`"))
    add("echo3", lambda: _echo_inner("plain"))
    add("un1", lambda: _unwrap_echo_literal("$(echo a/b)"))
    add("un2", lambda: _unwrap_echo_literal("$(echo 'a b')"))
    add("un3", lambda: _unwrap_echo_literal("$(echo '$a')"))
    add("rec1", lambda: _recordable_assignment("a"))
    add("rec2", lambda: _recordable_assignment("$a"))
    add("rec3", lambda: _recordable_assignment("`a`"))
    add("look1", lambda: _lookup_parameter("A", {"A": "b"}, ()))
    add("look2", lambda: _lookup_parameter("1", {}, ("x",)))
    add("look3", lambda: _lookup_parameter("2", {}, ("x",)))
    add("look4", lambda: _lookup_parameter("0", {}, ("x",)))
    add("look5", lambda: _lookup_parameter("GITHUB_WORKSPACE", {}, ()))
    add("look6", lambda: _lookup_parameter("MISSING", {}, ()))
    def sig(script, cwd=""):
        got = _shell_states(script, cwd)
        return [
            (s.cwd, s.errexit, s.stopped, tuple(s.paths), s.oldpwd, s.positionals,
             s.expand_aliases, s.aliases, s.exit_trap)
            for s in got
        ]
    scripts = [
        "set -- a",
        "builtin set +e",
        "command set +e",
        "eval set +e",
        "FOO=1\nset -e",
        "cd",
        "pushd",
        "pushd -P",
        "popd",
        "OLDPWD=docs\ncd -",
        "shopt -s expand_aliases\nalias e='true'\ne",
        "trap 'true' EXIT",
        "trap -- 'true' EXIT",
        "trap 'true' EXIT INT",
        "trap - EXIT",
        ". missing-file-xyz",
        "f() { true; }\nf a",
        "set +e\ncd nope",
        "true && cd nope",
        "true || cd nope",
        "cd nope && true",
        "alias",
        "alias e='cd docs'\ne",
        "shopt -s expand_aliases\nalias e='cd docs && true'\ne",
        "a() { b; }\nb() { c; }\nc() { d; }\nd() { e; }\ne() { f; }\nf() { cd docs; }\na",
    ]
    for script in scripts:
        add("sig:"+script, lambda script=script: sig(script))
    def boom():
        raise RuntimeError("crash")
    add("call", lambda: _call_checker(boom))
    yamls = {
        "bad": ":",
        "list": "- a",
        "nojobs": "name: x",
        "emptyjobs": "jobs: {}",
        "jobscalar": "jobs:\n  j: 1",
        "nosteps": "jobs:\n  j: {}\n",
        "scalarstep": "jobs:\n  j:\n    steps:\n      - true\n",
    }
    for name, text in yamls.items():
        add("doc:"+name, lambda text=text: assert_docs_no_archive_benchmark_dashboard_copy(text, path="p.yml"))
        add("al:"+name, lambda text=text: assert_benchmark_alert_gh_pages_publish(text, path="p.yml"))
    publisher = (
        "jobs:\n  j:\n    steps:\n      - name: Other\n        uses: peaceiris/actions-gh-pages@v4\n"
        "        with:\n          publish_dir: ./docs/benchmark_data\n"
        "          destination_dir: dashboard/benchmark_data\n          publish_branch: gh-pages\n"
    )
    add("al-name", lambda: assert_benchmark_alert_gh_pages_publish(publisher, path="p.yml"))
    missing_with = (
        "jobs:\n  j:\n    steps:\n      - name: Deploy dashboard to GitHub Pages\n"
        "        uses: peaceiris/actions-gh-pages@v4\n"
    )
    add("al-with", lambda: assert_benchmark_alert_gh_pages_publish(missing_with, path="p.yml"))
    unnamed = (
        "jobs:\n  j:\n    steps:\n      - uses: peaceiris/actions-gh-pages@v4\n        with:\n"
        "          publish_dir: ./docs\n          destination_dir: dashboard/benchmark_data\n"
        "          publish_branch: gh-pages\n"
    )
    add("al-unnamed", lambda: assert_benchmark_alert_gh_pages_publish(unnamed, path="p.yml"))
    docs_pub = (
        "jobs:\n  j:\n    steps:\n      - uses: peaceiris/actions-gh-pages@v4\n        with:\n"
        "          publish_dir: ./docs/book\n          destination_dir: .\n          keep_files: false\n"
    )
    add("docs-keep", lambda: assert_docs_no_archive_benchmark_dashboard_copy(docs_pub, path="p.yml"))
    docs_copy = (
        "jobs:\n  j:\n    steps:\n      - name: Copy\n        run: cp a b\n"
    )
    add("docs-ok", lambda: assert_docs_no_archive_benchmark_dashboard_copy(docs_copy, path="p.yml"))
    add("pad", lambda: (_pad_to_length([], 2, 0, "quoted pad"),))

    add("span-gt", lambda: _leading_redirect_span([">", "f"], 0))
    add("span-Z", lambda: _leading_redirect_span(["Z", "f"], 0))
    add("span-empty", lambda: _leading_redirect_span(["", "f"], 0))
    add("span-lt", lambda: _leading_redirect_span(["<", "f"], 0))
    add("span-ll", lambda: _leading_redirect_span(["<<", "f"], 0))
    add("span-gtgt", lambda: _leading_redirect_span([">>", "f"], 0))
    add("span-amp", lambda: _leading_redirect_span(["&>", "f"], 0))
    def _exact(name, fn):
        try:
            fn()
            out.append(name + "=NO-RAISE")
        except AssertionError as exc:
            out.append(name + "=" + str(exc))
        except Exception as exc:
            out.append(name + "!" + type(exc).__name__ + ":" + str(exc))
    def _prefix(name, fn, prefix):
        try:
            fn()
            out.append(name + "=NO-RAISE")
        except AssertionError as exc:
            text_msg = str(exc)
            out.append(name + "=" + ("ok" if text_msg.startswith(prefix) else "BAD:" + text_msg))
        except Exception as exc:
            out.append(name + "!" + type(exc).__name__ + ":" + str(exc))
    peace = "peaceiris/actions-gh-pages@v4"
    james = "JamesIves/github-pages-deploy-action@v4"
    def wf(steps):
        return "jobs:\n  build:\n    steps:\n" + steps
    good = (
        "          publish_dir: ./docs/benchmark_data\n"
        "          destination_dir: dashboard/benchmark_data\n"
        "          publish_branch: gh-pages\n"
    )
    _prefix("m-bad", lambda: assert_docs_no_archive_benchmark_dashboard_copy(":\n", path="p.yml"), "p.yml: workflow YAML is invalid: ")
    _exact("m-list", lambda: assert_docs_no_archive_benchmark_dashboard_copy("- a\n", path="p.yml"))
    _exact("m-jobs", lambda: assert_docs_no_archive_benchmark_dashboard_copy("name: x\n", path="p.yml"))
    _exact("m-def-alert", lambda: assert_benchmark_alert_gh_pages_publish("jobs: {}\n"))
    _exact("m-def-docs", lambda: assert_docs_no_archive_benchmark_dashboard_copy("jobs: {}\n"))
    _exact("m-jobscalar", lambda: assert_docs_no_archive_benchmark_dashboard_copy("jobs:\n  build: 1\n", path="p.yml"))
    _exact("m-nosteps", lambda: assert_docs_no_archive_benchmark_dashboard_copy("jobs:\n  build: {}\n", path="p.yml"))
    _exact("m-al-job", lambda: assert_benchmark_alert_gh_pages_publish("jobs:\n  build: 1\n", path="p.yml"))
    _exact("m-al-steps", lambda: assert_benchmark_alert_gh_pages_publish("jobs:\n  build: {}\n", path="p.yml"))
    _exact("m-missing-pub", lambda: assert_benchmark_alert_gh_pages_publish(wf("      - run: true\n"), path="p.yml"))
    _exact("m-name", lambda: assert_benchmark_alert_gh_pages_publish(
        wf("      - name: Other\n        uses: " + peace + "\n        with:\n" + good), path="p.yml"))
    _exact("m-with", lambda: assert_benchmark_alert_gh_pages_publish(
        wf("      - name: Deploy dashboard to GitHub Pages\n        uses: " + peace + "\n"), path="p.yml"))
    _exact("m-whole", lambda: assert_benchmark_alert_gh_pages_publish(
        wf("      - name: Deploy dashboard to GitHub Pages\n        uses: " + peace + "\n        with:\n"
           "          publish_dir: ./docs\n          destination_dir: dashboard/benchmark_data\n          publish_branch: gh-pages\n"), path="p.yml"))
    _exact("m-bare", lambda: assert_benchmark_alert_gh_pages_publish(
        wf("      - name: Deploy dashboard to GitHub Pages\n        uses: " + peace + "\n        with:\n"
           "          publish_dir: ./docs/benchmark_data\n          destination_dir: dashboard\n          publish_branch: gh-pages\n"), path="p.yml"))
    _exact("m-pub", lambda: assert_benchmark_alert_gh_pages_publish(
        wf("      - name: Deploy dashboard to GitHub Pages\n        uses: " + peace + "\n        with:\n"
           "          publish_dir: ./other\n          destination_dir: dashboard/benchmark_data\n          publish_branch: gh-pages\n"), path="p.yml"))
    _exact("m-dest", lambda: assert_benchmark_alert_gh_pages_publish(
        wf("      - name: Deploy dashboard to GitHub Pages\n        uses: " + peace + "\n        with:\n"
           "          publish_dir: ./docs/benchmark_data\n          destination_dir: other\n          publish_branch: gh-pages\n"), path="p.yml"))
    _exact("m-branch", lambda: assert_benchmark_alert_gh_pages_publish(
        wf("      - name: Deploy dashboard to GitHub Pages\n        uses: " + peace + "\n        with:\n"
           "          publish_dir: ./docs/benchmark_data\n          destination_dir: dashboard/benchmark_data\n          publish_branch: main\n"), path="p.yml"))
    _exact("m-ext", lambda: assert_benchmark_alert_gh_pages_publish(
        wf("      - name: Deploy dashboard to GitHub Pages\n        uses: " + peace + "\n        with:\n" + good +
           "          external_repository: other/repo\n"), path="p.yml"))
    _exact("m-force", lambda: assert_benchmark_alert_gh_pages_publish(
        wf("      - name: Deploy dashboard to GitHub Pages\n        uses: " + peace + "\n        with:\n" + good +
           "          force_orphan: true\n"), path="p.yml"))
    _exact("m-keep", lambda: assert_docs_no_archive_benchmark_dashboard_copy(
        wf("      - uses: " + peace + "\n        with:\n          publish_dir: ./docs/book\n          keep_files: false\n"), path="p.yml"))
    _exact("m-copy", lambda: assert_docs_no_archive_benchmark_dashboard_copy(
        wf("      - name: Copy\n        run: cp -r docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard\n"), path="p.yml"))
    _exact("m-copy-unnamed", lambda: assert_docs_no_archive_benchmark_dashboard_copy(
        wf("      - run: cp -r docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard\n"), path="p.yml"))
    def _fixture():
        try:
            _read_policy_fixture("no-such-dir", "nope.yml")
        except AssertionError as exc:
            text_msg = str(exc)
            prefix = "could not read policy fixture "
            if not text_msg.startswith(prefix) or ": [Errno 2]" not in text_msg:
                return "BAD:" + text_msg
            return "ok"
        return "NO-RAISE"
    add("m-fix", _fixture)
    def boom():
        raise RuntimeError("crash")
    _exact("m-call", lambda: _call_checker(boom))
    _exact("m-cap", lambda: _dedupe_states([_ShellState(f"c{i}", (), (), [], True) for i in range(33)]))
    def jdocs(lines):
        body = "        with:\n" + "".join(f"          {line}\n" for line in lines)
        return wf(f"      - name: Deploy\n        uses: {james}\n{body}")
    _exact("m-j-folder", lambda: assert_docs_no_archive_benchmark_dashboard_copy(jdocs(["folder: docs/archive/benchmark_dashboard", "target-folder: site", "force: false"]), path="p.yml"))
    _exact("m-j-root", lambda: assert_docs_no_archive_benchmark_dashboard_copy(jdocs(["folder: docs/book", "force: false"]), path="p.yml"))
    _exact("m-j-dash", lambda: assert_docs_no_archive_benchmark_dashboard_copy(jdocs(["target-folder: dashboard", "force: false"]), path="p.yml"))
    _exact("m-j-alert", lambda: assert_docs_no_archive_benchmark_dashboard_copy(jdocs(["target-folder: dashboard/benchmark_data", "force: false"]), path="p.yml"))
    _exact("m-j-branch", lambda: assert_docs_no_archive_benchmark_dashboard_copy(jdocs(["target-folder: site", "branch: main", "force: false"]), path="p.yml"))
    _exact("m-j-single", lambda: assert_docs_no_archive_benchmark_dashboard_copy(jdocs(["target-folder: site", "single-commit: true", "force: false"]), path="p.yml"))
    _exact("m-j-force", lambda: assert_docs_no_archive_benchmark_dashboard_copy(jdocs(["target-folder: site", "force: true"]), path="p.yml"))
    _exact("m-orphan", lambda: assert_docs_no_archive_benchmark_dashboard_copy(
        wf(f"      - name: Deploy\n        uses: {peace}\n        with:\n          force_orphan: true\n          keep_files: true\n          publish_dir: ./docs/book\n"), path="p.yml"))
    _exact("m-ddest", lambda: assert_docs_no_archive_benchmark_dashboard_copy(
        wf(f"      - name: Deploy\n        uses: {peace}\n        with:\n          destination_dir: dashboard\n          keep_files: true\n          publish_dir: ./docs/book\n"), path="p.yml"))
    _exact("m-dpub", lambda: assert_docs_no_archive_benchmark_dashboard_copy(
        wf(f"      - name: Deploy\n        uses: {peace}\n        with:\n          publish_dir: docs/archive/benchmark_dashboard\n          keep_files: true\n"), path="p.yml"))
    def jalert(lines):
        body = "        with:\n" + "".join(f"          {line}\n" for line in lines)
        return wf("      - name: Deploy dashboard to GitHub Pages\n" f"        uses: {james}\n{body}")
    _exact("m-a-folder", lambda: assert_benchmark_alert_gh_pages_publish(jalert(["folder: other", "target-folder: dashboard/benchmark_data", "force: false"]), path="p.yml"))
    _exact("m-a-target", lambda: assert_benchmark_alert_gh_pages_publish(jalert(["folder: docs/benchmark_data", "target-folder: other", "force: false"]), path="p.yml"))
    _exact("m-a-single", lambda: assert_benchmark_alert_gh_pages_publish(jalert(["folder: docs/benchmark_data", "target-folder: dashboard/benchmark_data", "single-commit: true", "force: false"]), path="p.yml"))
    _exact("m-a-branch", lambda: assert_benchmark_alert_gh_pages_publish(jalert(["folder: docs/benchmark_data", "target-folder: dashboard/benchmark_data", "branch: main", "force: false"]), path="p.yml"))
    _exact("m-a-repo", lambda: assert_benchmark_alert_gh_pages_publish(jalert(["folder: docs/benchmark_data", "target-folder: dashboard/benchmark_data", "repository-name: other", "force: false"]), path="p.yml"))
    _exact("m-a-force", lambda: assert_benchmark_alert_gh_pages_publish(jalert(["folder: docs/benchmark_data", "target-folder: dashboard/benchmark_data"]), path="p.yml"))
    add("resolve-star2", lambda: _resolve_run_path("/*", "docs"))
    add("tick-end", lambda: _closing_backtick("`\\`", 0))
    add("end-amp", lambda: _redirect_operator_end("cmd&>&x", 3, "cmd"))
    short = {chr(ord("A") + i): "$" + chr(ord("B") + i) for i in range(5)}
    short["F"] = "done"
    longc = {chr(ord("A") + i): "$" + chr(ord("B") + i) for i in range(8)}
    longc["I"] = "done"
    add("chain6", lambda: _expand_parameters("$A", short, ()))
    add("chain9", lambda: _expand_parameters("$A", longc, ()))
    add("cycle", lambda: _expand_parameters("$A", {"A": "$B", "B": "$A"}, ()))
    add("fn-esc", lambda: _extract_functions('a() { echo "\\""; }\n'))
    more_strips = [
        (["cp", ">", "f"], [False, False, True]),
        (["cp", ">", "f"], [False, True, False]),
        (["x", ">", "f"], [True, False, False]),
        ([">", "f"], [False, False]),
        (["cp", ">&2", "f"], [False, False, False]),
        (["cp", ">", "f", ">", "g"], [False, False, False, False, False]),
    ]
    for words, quoted in more_strips:
        add(
            "strip2:" + repr((words, quoted)),
            lambda words=words, quoted=quoted: _strip_trailing_redirects(
                list(words), list(quoted), [None] * len(words)
            ),
        )
    alias2 = _ShellState("", (), (), [], True, expand_aliases=True, aliases=(("e", "cd docs"),))
    add("alias2", lambda: _expand_one_alias("e a b", alias2))
    for args in (
        ["-s", "expand_aliases", "errexit"],
        ["-so", "errexit", "expand_aliases"],
        ["-s", "--", "expand_aliases"],
        ["--", "-s", "expand_aliases"],
    ):
        add("shopt2:" + repr(args), lambda args=args: _read_shopt(args, False, False))
    for shell in ("bash -o errexit +e", "bash -ex +e", "bash +e -o errexit"):
        add("tmpl2:" + shell, lambda shell=shell: _template_errexit(shell))
    _exact(
        "alert-two",
        lambda: assert_benchmark_alert_gh_pages_publish(
            wf(
                "      - name: Deploy dashboard to GitHub Pages\n"
                f"        uses: {james}\n"
                "        with:\n"
                "          folder: docs/benchmark_data\n"
                "          target-folder: dashboard/benchmark_data\n"
                "          force: false\n"
                "      - name: Deploy dashboard to GitHub Pages\n"
                f"        uses: {peace}\n"
                "        with:\n"
                "          publish_dir: ./other\n"
                "          destination_dir: dashboard/benchmark_data\n"
                "          publish_branch: gh-pages\n"
            ),
            path="p.yml",
        ),
    )
    _exact(
        "docs-nowith",
        lambda: assert_docs_no_archive_benchmark_dashboard_copy(
            wf(f"      - name: Deploy\n        uses: {peace}\n"),
            path="p.yml",
        ),
    )
    _exact(
        "alert-unnamed",
        lambda: assert_benchmark_alert_gh_pages_publish(
            wf(
                "      - name: Deploy dashboard to GitHub Pages\n"
                f"        uses: {james}\n"
                "        with:\n"
                "          folder: docs/benchmark_data\n"
                "          target-folder: dashboard/benchmark_data\n"
                "          force: false\n"
                f"      - uses: {james}\n"
                "        with:\n"
                "          folder: other\n"
                "          target-folder: dashboard/benchmark_data\n"
                "          force: false\n"
            ),
            path="p.yml",
        ),
    )
    add("fn-q", lambda: _extract_functions('("\\")'))
    add("fn-after-quote", lambda: _extract_functions('echo "\\""\na() { true; }'))
    add("fn-after-z", lambda: _extract_functions('"Z"\na() { true; }'))
    add("words-bt", lambda: _shell_words("`echo a` b"))
    add("tmpl-o", lambda: _template_errexit("bash -o"))
    add("st-def", lambda: _ShellState("", (), (), []).errexit)
    add(
        "clone-trap",
        lambda: _clone_state(
            _ShellState("", (), (), [], True, exit_trap="cd")
        ).exit_trap,
    )
    add("depth-plain", lambda: _opening_depth(["if", "cd"], ["cd"], 0))
    add(
        "depth-q",
        lambda: _opening_depth(["if", "if", "cd"], ["cd"], 0, [True, False, False]),
    )
    add("alias-eq", lambda: _alias_binding(["alias", "abc"]))
    add(
        "read-dot",
        lambda: _read_workspace_file("docs/../scripts/ci/test_workflow_policy.py")
        is not None,
    )
    add(
        "read-abs",
        lambda: _read_workspace_file(
            str((ROOT / "scripts/ci/test_workflow_policy.py").resolve())
        )
        is not None,
    )
    add(
        "read-slash",
        lambda: _read_workspace_file("scripts/ci//test_workflow_policy.py") is not None,
    )
    add("quote-end", lambda: _extract_functions('"\\'))
    add("dollar-end", lambda: _shell_words("a$"))
    add("dollar-scan", lambda: _extract_functions("a$"))
    add("subst-fn", lambda: _extract_functions("$( \nf() { true; }"))
    add("glued-subst", lambda: _expand_parameters("$(echo)x", {}))
    add("glued-tick", lambda: _expand_parameters("a$b`echo`x", {}))
    add("glued-word", lambda: _shell_words("`echo a`b"))
    add("paren-escape", lambda: _closing_paren('("\\"")x)y', 0))
    add("tick-escape", lambda: _closing_backtick("`a\\x`y`", 0))
    add("unset-brace", lambda: _expand_parameters("${NOTSET}x", {}))
    add("template-plus", lambda: _template_errexit("bash -e +o errexit"))
    add(
        "conditional-eval",
        lambda: [state.cwd for state in _shell_states("if eval 'cd scripts'; then true; fi", "")],
    )
    add("fn-open", lambda: _extract_functions("f() { true"))
    add("brace-quote", lambda: _matching_brace("{'ab'}", 0))
    add("quote-hides", lambda: _extract_functions("' echo\nf() { true; }"))
    add("fn-gap", lambda: _extract_functions("f() echo\n{ true; }"))
    add(
        "quoted-glob",
        lambda: [state.cwd for state in _shell_states('X=scripts*\ncd "$X"', "")],
    )
    add(
        "conditional-set",
        lambda: [state.errexit for state in _shell_states("if set +e; then true; fi", "")],
    )
    add(
        "alias-chain",
        lambda: [
            state.cwd
            for state in _shell_states(
                "shopt -s expand_aliases\n"
                "alias a=b\nalias b=c\nalias c=d\nalias d=e\n"
                "alias e=f\nalias f=g\nalias g=h\nalias h=i\n"
                "alias i='cd scripts'\n"
                "a",
                "",
            )
        ],
    )
    add(
        "glob-pushd",
        lambda: [
            (state.cwd, tuple(state.stack))
            for state in _shell_states("pushd scripts*", "")
        ],
    )
    add(
        "conditional-positionals",
        lambda: [state.positionals for state in _shell_states("if set -- x; then true; fi", "")],
    )
    add("two-assign", lambda: _positional_words(["A=1", "B=2", "set", "--", "a"]))
    add(
        "double-redirect",
        lambda: _strip_trailing_redirects(
            ["echo", ">", ">"], [False, False, False], [None, None, None]
        ),
    )
    add(
        "exit-trap",
        lambda: [state.cwd for state in _shell_states("trap 'cd scripts' EXIT", "")],
    )
    add("positional-skip", lambda: _positional_words(["set", "--", "a", "b"]))
    add(
        "workspace-colon",
        lambda: _expand_assignment_value(
            "GITHUB_WORKSPACE/scripts:GITHUB_WORKSPACE/docs:", {}, ()
        ),
    )
    add("subst-after", lambda: _extract_functions("$(echo)\nf() { true; }"))
    add(
        "empty-oldpwd",
        lambda: [state.cwd for state in _shell_states("OLDPWD=\ncd -", "")],
    )
    add(
        "alias-groups",
        lambda: [
            state.cwd
            for state in _shell_states(
                "shopt -s expand_aliases\n"
                "alias a='cd scripts'\n"
                "if true; then alias a='cd docs'; fi\n"
                "a",
                "",
            )
        ],
    )
    add(
        "alias-plain",
        lambda: [
            state.cwd
            for state in _shell_states(
                "shopt -s expand_aliases\n"
                "if true; then alias a='cd scripts'; fi\n"
                "a",
                "",
            )
        ],
    )
    add(
        "alias-pieces",
        lambda: [
            state.cwd
            for state in _shell_states(
                "shopt -s expand_aliases\n"
                "alias a='cd scripts; cd docs'\n"
                "a",
                "",
            )
        ],
    )
    return "\n".join(out)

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

    def test_auto_retry_has_no_top_level_write_permissions(self) -> None:
        text = AUTO_RETRY_WORKFLOW.read_text(encoding="utf-8")
        self.assertEqual(root_level_write_permission_offenders(text), [])
        leaked = text.replace(
            "permissions: {}\n",
            "permissions:\n  actions: write\n",
            1,
        )
        self.assertNotEqual(leaked, text)
        self.assertEqual(root_level_write_permission_offenders(leaked), ["actions:write"])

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
            "toolchain-management.yml",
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

    def test_supply_chain_jobs_check_every_committed_lockfile(self) -> None:
        workflow = (WORKFLOWS / "security-audit.yml").read_text(encoding="utf-8")
        script = LOCKFILE_SCRIPT.read_text(encoding="utf-8")
        self.assertEqual(workflow.count("persist-credentials: false"), 2)
        self.assertIn("contents: read", workflow)
        self.assertNotIn("contents: write", workflow)
        self.assertIn(
            "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1",
            workflow,
        )
        self.assertIn("bash scripts/ci/check-committed-lockfiles.sh deny", workflow)
        self.assertIn("bash scripts/ci/check-committed-lockfiles.sh audit", workflow)
        for line in workflow.splitlines():
            if "check-committed-lockfiles.sh" in line:
                self.assertNotIn("${{", line)
        self.assertIn("set -euo pipefail", script)
        self.assertIn("git ls-files -z -- '*Cargo.lock'", script)
        self.assertIn("-D yanked", script)
        self.assertIn('cargo audit --file "$lock"', script)
        self.assertIn('--config "${root}/deny.toml"', script)
        self.assertNotIn('"${lock_dir}/deny.toml"', script)
        self.assertNotIn("exit 0", script)
        self.assertTrue(script.rstrip().endswith('exit "$status"'))
        committed = committed_lockfiles()
        self.assertGreaterEqual(len(committed), 4)
        self.assertIn("Cargo.lock", committed)
        root_deny = str(ROOT_DENY)
        with tempfile.TemporaryDirectory() as fake_dir:
            fake = Path(fake_dir)
            log_path = fake / "args.log"
            write_fake_cargo(fake)
            for mode in ("deny", "audit"):
                log_path.write_text("", encoding="utf-8")
                completed = run_lockfile_script(mode, log_path=log_path, fake_dir=fake)
                self.assertEqual(completed.returncode, 0, completed.stderr)
                recorded = [line for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(recorded), len(committed))
                for lock in committed:
                    parent = str(Path(lock).parent)
                    manifest = "Cargo.toml" if parent == "." else f"{parent}/Cargo.toml"
                    if mode == "deny":
                        matched = [line for line in recorded if f"--manifest-path {manifest}" in line]
                        self.assertEqual(len(matched), 1, recorded)
                        line = matched[0]
                        parts = line.split()
                        self.assertIn("--locked", parts)
                        self.assertEqual(parts[parts.index("--config") + 1], root_deny)
                        check_at = parts.index("check")
                        checks = parts[check_at + 1 :]
                        for name in ("advisories", "bans", "sources", "licenses"):
                            self.assertIn(name, checks)
                        self.assertEqual(parts[parts.index("-D") + 1], "yanked")
                    else:
                        self.assertTrue(any(f"--file {lock}" in line for line in recorded), recorded)

    def test_supply_chain_one_lock_failure_still_visits_every_lock(self) -> None:
        committed = committed_lockfiles()
        self.assertGreaterEqual(len(committed), 4)
        fail_lock = committed[0]
        with tempfile.TemporaryDirectory() as fake_dir:
            fake = Path(fake_dir)
            log_path = fake / "args.log"
            write_fake_cargo(fake)
            for mode in ("deny", "audit"):
                log_path.write_text("", encoding="utf-8")
                completed = run_lockfile_script(
                    mode,
                    log_path=log_path,
                    fake_dir=fake,
                    fail_lock=fail_lock,
                )
                self.assertNotEqual(completed.returncode, 0, completed.stderr)
                recorded = [line for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
                self.assertEqual(len(recorded), len(committed), recorded)
                for lock in committed:
                    parent = str(Path(lock).parent)
                    manifest = "Cargo.toml" if parent == "." else f"{parent}/Cargo.toml"
                    if mode == "deny":
                        self.assertTrue(
                            any(f"--manifest-path {manifest}" in line for line in recorded),
                            recorded,
                        )
                    else:
                        self.assertTrue(any(f"--file {lock}" in line for line in recorded), recorded)

    def test_supply_chain_zero_locks_exits_nonzero(self) -> None:
        script = LOCKFILE_SCRIPT.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            target = install_script_copy(repo, script)
            completed = subprocess.run(
                ["bash", str(target), "deny"],
                cwd=repo,
                check=False,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("no committed Cargo.lock", completed.stderr)

    def test_supply_chain_missing_manifest_exits_nonzero(self) -> None:
        script = LOCKFILE_SCRIPT.read_text(encoding="utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            target = install_script_copy(repo, script)
            lock = repo / "nested" / "Cargo.lock"
            lock.parent.mkdir()
            lock.write_text("# lock without a manifest\n", encoding="utf-8")
            subprocess.run(["git", "add", "nested/Cargo.lock"], cwd=repo, check=True)
            completed = subprocess.run(
                ["bash", str(target), "deny"],
                cwd=repo,
                check=False,
                text=True,
                capture_output=True,
            )
            self.assertNotEqual(completed.returncode, 0)
            self.assertIn("missing manifest for nested/Cargo.lock", completed.stderr)

    def test_supply_chain_tracked_deny_exceptions_exits_nonzero(self) -> None:
        script = LOCKFILE_SCRIPT.read_text(encoding="utf-8")
        cases = (
            "deny.exceptions.toml",
            "nested/deny.exceptions.toml",
            ".deny.exceptions.toml",
            ".cargo/deny.exceptions.toml",
            "nested/.deny.exceptions.toml",
            "nested/.cargo/deny.exceptions.toml",
        )
        for rel in cases:
            with tempfile.TemporaryDirectory() as tmp:
                repo = Path(tmp)
                target = install_script_copy(repo, script)
                exceptions = repo / rel
                exceptions.parent.mkdir(parents=True, exist_ok=True)
                exceptions.write_text("[exceptions]\n", encoding="utf-8")
                lock_dir = exceptions.parent
                (lock_dir / "Cargo.toml").write_text(
                    '[package]\nname = "probe"\nversion = "0.0.0"\n',
                    encoding="utf-8",
                )
                (lock_dir / "Cargo.lock").write_text("# lock\n", encoding="utf-8")
                subprocess.run(
                    [
                        "git",
                        "add",
                        "--",
                        rel,
                        str(Path(rel).parent / "Cargo.toml"),
                        str(Path(rel).parent / "Cargo.lock"),
                    ],
                    cwd=repo,
                    check=True,
                )
                with tempfile.TemporaryDirectory() as fake_dir:
                    fake = Path(fake_dir)
                    log_path = fake / "args.log"
                    write_fake_cargo(fake)
                    log_path.write_text("", encoding="utf-8")
                    completed = run_lockfile_script(
                        "deny",
                        log_path=log_path,
                        fake_dir=fake,
                        script=target,
                        cwd=repo,
                    )
                    recorded = log_path.read_text(encoding="utf-8")
                self.assertNotEqual(completed.returncode, 0, completed.stderr)
                self.assertIn(rel, completed.stderr.splitlines())
                self.assertEqual(recorded, "")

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

    def test_pages_publish_path_helpers(self) -> None:
        try:
            self._check_pages_publish_path_helpers()
        except AssertionError:
            raise
        except Exception as exc:
            raise AssertionError(
                f"path helper raised {type(exc).__name__}: {exc}"
            ) from exc

    def _check_pages_publish_path_helpers(self) -> None:
        self.assertEqual(
            _posix_norm("docs//archive/./benchmark_dashboard"),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _posix_norm("docs/archive/../archive/benchmark_dashboard"),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _posix_norm("docs\\archive\\benchmark_dashboard"),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(_posix_norm("./docs/archive/benchmark_dashboard"), "docs/archive/benchmark_dashboard")
        self.assertEqual(_posix_norm("docs/../archive"), "archive")
        self.assertEqual(_posix_norm(".."), "")
        self.assertEqual(_posix_norm(""), "")
        self.assertEqual(
            _resolve_run_path("  docs/archive/benchmark_dashboard  ", ""),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _resolve_run_path("Zdocs/archive/benchmark_dashboard", ""),
            "Zdocs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _resolve_run_path("../benchmark_dashboard", "docs/archive/extra"),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _resolve_run_path("docs/archive/benchmark_dashboard", "docs/"),
            "docs/docs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _resolve_run_path("archive/benchmark_dashboard", "docs"),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _resolve_run_path("docsEXTRA/file", "docs"),
            "docs/docsEXTRA/file",
        )
        self.assertEqual(
            _resolve_run_path("./docs/book/dashboard/*", ""),
            "docs/book/dashboard",
        )
        self.assertEqual(
            _resolve_run_path("$GITHUB_WORKSPACE/docs/archive/benchmark_dashboard", ""),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _resolve_run_path("${GITHUB_WORKSPACE}/docs/book/dashboard/", ""),
            "docs/book/dashboard",
        )
        self.assertEqual(
            _resolve_run_path("GITHUB_WORKSPACE/docs/archive/benchmark_dashboard", ""),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(_step_cwd({"working-directory": " docs/ "}, ""), "docs")
        self.assertEqual(_step_cwd({"working-directory": "   "}, "docs"), "docs")
        self.assertEqual(_step_cwd({"working-directory": 1}, "docs"), "docs")
        self.assertEqual(
            _defaults_cwd({"run": {"working-directory": " docs "}}),
            "docs",
        )
        self.assertEqual(_defaults_cwd({"run": "bash"}), "")
        self.assertEqual(_defaults_cwd({"shell": "bash"}), "")
        self.assertEqual(
            _resolve_run_path("..\\benchmark_dashboard", "docs/archive/extra"),
            "docs/archive/benchmark_dashboard",
        )
        quoted = (
            'cp -r docs/archive/benchmark_dashboard /tmp/out '
            '"&& cp -r docs/archive/benchmark_dashboard docs/book/dashboard/"'
        )
        quoted_paths = _run_paths(quoted, "")
        self.assertIn("docs/archive/benchmark_dashboard", quoted_paths)
        self.assertNotIn("docs/book/dashboard", quoted_paths)
        single_quoted = (
            "cp -r docs/archive/benchmark_dashboard /tmp/out "
            "'&& cp -r docs/archive/benchmark_dashboard docs/book/dashboard/'"
        )
        single_paths = _run_paths(single_quoted, "")
        self.assertNotIn("docs/book/dashboard", single_paths)
        ampersand_paths = _run_paths(
            "cd docs&extra\ncp -r archive/benchmark_dashboard book/dashboard/",
            "",
        )
        self.assertNotIn("docs/archive/benchmark_dashboard", ampersand_paths)
        self.assertNotIn("docs/book/dashboard", ampersand_paths)
        self.assertEqual(_run_paths("echo ok\n& echo still\n", ""), [])
        bare_cd = _run_paths(
            "cd\ncp -r docs/archive/benchmark_dashboard docs/book/dashboard/",
            "",
        )
        self.assertIn("docs/archive/benchmark_dashboard", bare_cd)
        self.assertIn("docs/book/dashboard", bare_cd)
        self.assertEqual(
            _run_paths(
                "echo docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard",
                "",
            ),
            [],
        )
        semicolon_paths = _run_paths(
            "echo ok; cp -r docs/archive/benchmark_dashboard docs/book/dashboard/",
            "",
        )
        self.assertIn("docs/archive/benchmark_dashboard", semicolon_paths)
        self.assertIn("docs/book/dashboard", semicolon_paths)
        cd_paths = _run_paths(
            "cd docs && cp -r archive/benchmark_dashboard book/dashboard/",
            "",
        )
        self.assertIn("docs/archive/benchmark_dashboard", cd_paths)
        self.assertIn("docs/book/dashboard", cd_paths)
        self.assertEqual(
            _step_run_text({"run": ["cp -r docs/archive/benchmark_dashboard", "docs/book/dashboard/"]}),
            "cp -r docs/archive/benchmark_dashboard\ndocs/book/dashboard/",
        )
        self.assertEqual(_step_run_text({"run": True}), "True")
        self.assertEqual(_step_run_text({}), "")
        self.assertTrue(_is_archive_path("docs/archive/benchmark_dashboard"))
        self.assertTrue(_is_archive_path("docs/archive/benchmark_dashboard/index.html"))
        self.assertTrue(_is_archive_path("docs/archive"))
        self.assertTrue(_is_archive_path("docs"))
        self.assertFalse(_is_archive_path("docs/archive/benchmark_dashboardEXTRA"))
        self.assertFalse(_is_archive_path("docs/archive/benchmark"))
        self.assertFalse(_is_archive_path("docs/src"))
        self.assertFalse(_is_archive_path(""))
        self.assertTrue(_is_book_dashboard_target("docs/book/dashboard"))
        self.assertTrue(_is_book_dashboard_target("docs/book/dashboard/benchmark_dashboard"))
        self.assertTrue(
            _is_book_dashboard_target("docs/book/dashboard/benchmark_dashboard/index.html")
        )
        self.assertFalse(_is_book_dashboard_target("docs/book/dashboard/other"))
        self.assertFalse(_is_book_dashboard_target("docs/book/dashboard/benchmark_dashboardEXTRA"))
        self.assertFalse(_is_book_dashboard_target("docs/book"))
        self.assertTrue(_known_false(None))
        self.assertTrue(_known_false(False))
        self.assertTrue(_known_false("false"))
        self.assertTrue(_known_false(" FALSE "))
        self.assertFalse(_known_false(True))
        self.assertFalse(_known_false("true"))
        self.assertFalse(_known_false(" TRUE "))
        self.assertFalse(_known_false("${{ true }}"))
        self.assertFalse(_known_false(1))
        self.assertTrue(_known_true(True))
        self.assertTrue(_known_true("true"))
        self.assertTrue(_known_true(" TRUE "))
        self.assertFalse(_known_true(False))
        self.assertFalse(_known_true(None))
        self.assertFalse(_known_true("false"))
        self.assertFalse(_known_true("${{ true }}"))
        self.assertEqual(
            _folded_action_inputs({"Publish_Dir": "./docs"})["publish_dir"],
            "./docs",
        )
        folded = _folded_action_inputs(
            {"publish_dir": "./docs/benchmark_data", "Publish Dir": "./docs"}
        )
        self.assertEqual(folded["publish_dir"], "./docs")
        self.assertEqual(
            _folded_action_inputs({"Keep_Files": True})["keep_files"],
            True,
        )
        self.assertEqual(
            _step_cwd({"working-directory": "${{ github.workspace }}/docs"}, ""),
            "docs",
        )
        self.assertEqual(
            _step_cwd({"working-directory": "${{github.workspace}}/docs"}, "other"),
            "docs",
        )
        self.assertEqual(
            _step_cwd({"working-directory": "${{ GitHub.Workspace }}/docs"}, ""),
            "docs",
        )
        self.assertEqual(
            _step_cwd({"working-directory": "$GITHUB_WORKSPACE/docs"}, "other"),
            "docs",
        )
        self.assertEqual(
            _step_cwd({"working-directory": "$github_workspace/docs"}, ""),
            "$github_workspace/docs",
        )
        self.assertEqual(
            _step_cwd({"working-directory": "$GITHUB_WORKSPACE_EXTRA/docs"}, ""),
            "$GITHUB_WORKSPACE_EXTRA/docs",
        )
        self.assertEqual(
            _defaults_cwd(
                {"run": {"working-directory": "${{ github.workspace }}/docs"}}
            ),
            "docs",
        )
        self.assertEqual(
            _resolve_run_path("${{ github.workspace }}/docs/archive/benchmark_dashboard", ""),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _resolve_run_path("$(echo docs/archive/benchmark_dashboard)", ""),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _resolve_run_path("$(echo 'docs/archive/benchmark_dashboardEXTRA')", ""),
            "docs/archive/benchmark_dashboardEXTRA",
        )
        self.assertEqual(
            _resolve_run_path("$(echo docs/archive/benchmark_dashboard; true)", ""),
            "$(echo docs/archive/benchmark_dashboard; true)",
        )
        targeted = _run_paths(
            "cp --target-directory=docs/book/dashboard/benchmark_dashboard "
            "docs/archive/benchmark_dashboard",
            "",
        )
        self.assertIn("docs/book/dashboard/benchmark_dashboard", targeted)
        self.assertIn("docs/archive/benchmark_dashboard", targeted)
        self.assertNotIn(
            "docs/book/dashboard/benchmark_dashboard",
            _run_paths(
                "cp --target-directory=/tmp/out docs/archive/benchmark_dashboard",
                "",
            ),
        )
        echoed = _run_paths(
            'cp "$(echo docs/archive/benchmark_dashboard)" '
            "docs/book/dashboard/benchmark_dashboard",
            "",
        )
        self.assertIn("docs/archive/benchmark_dashboard", echoed)
        self.assertIn("docs/book/dashboard/benchmark_dashboard", echoed)
        extra_echo = _run_paths(
            'cp "$(echo docs/archive/benchmark_dashboardEXTRA)" '
            "docs/book/dashboard/benchmark_dashboard",
            "",
        )
        self.assertIn("docs/archive/benchmark_dashboardEXTRA", extra_echo)
        self.assertNotIn("docs/archive/benchmark_dashboard", extra_echo)
        pushed = _run_paths(
            "pushd docs\ncp -r archive/benchmark_dashboard book/dashboard/benchmark_dashboard",
            "",
        )
        self.assertIn("docs/archive/benchmark_dashboard", pushed)
        self.assertIn("docs/book/dashboard/benchmark_dashboard", pushed)
        popped = _run_paths(
            "pushd /tmp\npopd\ncp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard",
            "",
        )
        self.assertIn("docs/archive/benchmark_dashboard", popped)
        self.assertIn("docs/book/dashboard/benchmark_dashboard", popped)
        stayed = _run_paths(
            "popd\ncp -r archive/benchmark_dashboard book/dashboard/benchmark_dashboard",
            "docs",
        )
        self.assertIn("docs/archive/benchmark_dashboard", stayed)
        self.assertIn("docs/book/dashboard/benchmark_dashboard", stayed)
        self.assertEqual(_pages_input_path("${{ 'dashboard' }}"), "dashboard")
        self.assertEqual(_pages_input_path("${{ 'dashboard/' }}"), "dashboard")
        self.assertEqual(_pages_input_path('  ${{ "dashboard" }}  '), "dashboard")
        self.assertEqual(_pages_input_path("${{ 'dash' }}${{ 'board' }}"), "dashboard")
        self.assertEqual(
            _pages_input_path("./docs/archive/benchmark_dashboard"),
            "docs/archive/benchmark_dashboard",
        )
        self.assertIsNone(_pages_input_path("${{ github.ref_name }}"))
        self.assertIsNone(_pages_input_path("${{ 'dash"))
        self.assertIsNone(_pages_input_path(None))
        self.assertIsNone(_pages_input_path(True))
        self.assertTrue(_docs_destination_forbidden("dashboard"))
        self.assertTrue(_docs_destination_forbidden("dashboard/benchmark_dashboard"))
        self.assertTrue(
            _docs_destination_forbidden("dashboard/benchmark_dashboard/index.html")
        )
        self.assertFalse(_docs_destination_forbidden("dashboard/benchmark_dashboardEXTRA"))
        self.assertFalse(_docs_destination_forbidden("dashboard-notes"))
        self.assertFalse(_docs_destination_forbidden("dashboard/benchmark_data"))
        self.assertFalse(_docs_destination_forbidden("api"))
        self.assertTrue(_publish_dir_hits_archive("docs/archive/benchmark_dashboard"))
        self.assertTrue(
            _publish_dir_hits_archive("docs/archive/benchmark_dashboard/index.html")
        )
        self.assertFalse(
            _publish_dir_hits_archive("docs/archive/benchmark_dashboardEXTRA")
        )
        self.assertFalse(_publish_dir_hits_archive("docs"))
        self.assertFalse(_publish_dir_hits_archive("docs/archive"))
        self.assertFalse(_publish_dir_hits_archive("docs/book"))
        self.assertTrue(_same_repo_path("docs/benchmark_data/", "docs/benchmark_data"))
        self.assertTrue(_same_repo_path("./docs/benchmark_data", "docs/benchmark_data"))
        self.assertFalse(_same_repo_path("docs/benchmark_dataEXTRA", "docs/benchmark_data"))
        self.assertFalse(
            _same_repo_path("docs/benchmark_data/extra", "docs/benchmark_data")
        )
        self.assertFalse(_same_repo_path("docs", "docs/benchmark_data"))
        self.assertFalse(_same_repo_path(None, "docs/benchmark_data"))
        self.assertFalse(_same_repo_path(True, "docs/benchmark_data"))
        self.assertTrue(
            _is_jamesives_deploy(
                {"uses": "JamesIves/GitHub-Pages-Deploy-Action@v4"}
            )
        )
        self.assertTrue(
            _is_jamesives_deploy({"uses": "JamesIves/github-pages-deploy-action@v4"})
        )
        self.assertFalse(_is_jamesives_deploy({"uses": "peaceiris/actions-gh-pages@v4"}))
        self.assertFalse(_is_jamesives_deploy({}))
        self.assertEqual(_reduce_literal_expressions("plain"), "plain")
        self.assertEqual(
            _reduce_literal_expressions("${{ 'a' }}${{ 'b' }}"),
            "ab",
        )
        self.assertEqual(_reduce_literal_expressions("${{ 'lit' }}"), "lit")
        self.assertEqual(
            _reduce_literal_expressions("pre${{ 'mid' }}post"),
            "premidpost",
        )
        self.assertEqual(
            _reduce_literal_expressions("${{ 'a' }}-${{ 'b' }}"),
            "a-b",
        )
        self.assertEqual(_pages_input_path("${{'dashboard'}}"), "dashboard")
        self.assertIsNone(_reduce_literal_expressions("${{ github.workspace }}"))
        self.assertIsNone(_reduce_literal_expressions("${{ 'dashboard'"))
        self.assertIsNone(_reduce_literal_expressions("${{ 'docs\\\\archive\\\\benchmark_dashboard' }}"))
        self.assertIsNone(_quoted_literal(""))
        self.assertIsNone(_quoted_literal(" "))
        self.assertIsNone(_quoted_literal("'"))
        self.assertIsNone(_quoted_literal('"'))
        self.assertEqual(_quoted_literal("''"), "")
        self.assertEqual(_quoted_literal("'dashboard'"), "dashboard")
        self.assertIsNone(_quoted_literal("'dashboard\""))
        self.assertIsNone(_quoted_literal("XdashboardX"))
        self.assertIsNone(_quoted_literal("'da'shboard'"))
        self.assertIsNone(_quoted_literal("'a\\b'"))
        self.assertEqual(
            _resolve_run_path("  $(echo docs/archive/benchmark_dashboard)  ", ""),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _unwrap_echo_literal("$(echo '')"),
            "$(echo '')",
        )
        self.assertEqual(
            _unwrap_echo_literal("$(echo 'a b')"),
            "a b",
        )
        self.assertEqual(
            _unwrap_echo_literal("$(echo 'docs/archive/benchmark_dashboard\")"),
            "'docs/archive/benchmark_dashboard\"",
        )
        self.assertEqual(_unwrap_echo_literal("$(echo ')"), "'")
        self.assertEqual(_unwrap_echo_literal("$(echo a;b)"), "$(echo a;b)")
        self.assertIsNone(_reduce_literal_expressions("${{ 'x' y"))
        self.assertEqual(_run_paths('""', ""), [])
        self.assertEqual(
            _run_paths(
                "pushd\ncp -r archive/benchmark_dashboard book/dashboard/benchmark_dashboard",
                "",
            ),
            [
                "archive/benchmark_dashboard",
                "book/dashboard/benchmark_dashboard",
            ],
        )
        self.assertIn(
            "docs/archive/benchmark_dashboard",
            _run_paths(
                "pushd -n\ncp -r archive/benchmark_dashboard book/dashboard/benchmark_dashboard",
                "docs",
            ),
        )
        self.assertIn(
            "docs/book/dashboard/benchmark_dashboard",
            _run_paths(
                "mv --target-directory=docs/book/dashboard/benchmark_dashboard "
                "docs/archive/benchmark_dashboard",
                "",
            ),
        )
        self.assertNotIn(
            "docs/book/dashboard/benchmark_dashboard",
            _run_paths(
                "rsync --target-directory=docs/book/dashboard/benchmark_dashboard "
                "docs/archive/benchmark_dashboard /tmp/out",
                "",
            ),
        )

        class _SamePath:
            def __str__(self) -> str:
                return "docs/benchmark_data"

        self.assertFalse(_same_repo_path(_SamePath(), "docs/benchmark_data"))
        self.assertFalse(_same_repo_path("/docs/benchmark_data", "docs/benchmark_data"))
        self.assertFalse(_same_repo_path(" /docs/benchmark_data", "docs/benchmark_data"))
        self.assertTrue(_same_repo_path(" docs/benchmark_data", "docs/benchmark_data"))
        self.assertTrue(_same_repo_path("docs/benchmark_data ", "docs/benchmark_data"))
        self.assertEqual(_normalize_cwd("   "), "")
        self.assertEqual(_normalize_cwd(1), "")
        self.assertEqual(_normalize_cwd(None), "")
        self.assertFalse(_explicit_false(None))
        self.assertTrue(_explicit_false(False))
        self.assertTrue(_explicit_false("false"))
        self.assertTrue(_explicit_false(" FALSE "))
        self.assertFalse(_explicit_false(True))
        self.assertFalse(_explicit_false("true"))
        self.assertFalse(_explicit_false("${{ false }}"))
        self.assertFalse(_explicit_false(0))
        self.assertTrue(_jamesives_branch_ok(None))
        self.assertTrue(_jamesives_branch_ok(""))
        self.assertTrue(_jamesives_branch_ok("  "))
        self.assertTrue(_jamesives_branch_ok("gh-pages"))
        self.assertFalse(_jamesives_branch_ok("main"))
        self.assertFalse(_jamesives_branch_ok("GH-pages"))
        self.assertFalse(_jamesives_branch_ok(False))
        self.assertTrue(_repository_name_unset(None))
        self.assertTrue(_repository_name_unset(""))
        self.assertFalse(_repository_name_unset("other/repo"))
        self.assertFalse(_repository_name_unset(" "))
        piped_cd = _run_paths(
            "cd docs | cp -r archive/benchmark_dashboard book/dashboard/benchmark_dashboard",
            "",
        )
        self.assertIn("archive/benchmark_dashboard", piped_cd)
        self.assertIn("book/dashboard/benchmark_dashboard", piped_cd)
        self.assertNotIn("docs/archive/benchmark_dashboard", piped_cd)
        background_cd = _run_paths(
            "cd docs & cp -r archive/benchmark_dashboard book/dashboard/benchmark_dashboard",
            "",
        )
        self.assertIn("archive/benchmark_dashboard", background_cd)
        self.assertNotIn("docs/archive/benchmark_dashboard", background_cd)
        self.assertEqual(_split_shell_commands("  cp a b  "), [("cp a b", True, False, False)])
        self.assertEqual(
            _split_shell_commands("cp a b;   ; cp c d"),
            [("cp a b", True, False, False), ("cp c d", True, False, False)],
        )
        self.assertEqual(
            _split_shell_commands("cd nope || true"),
            [("cd nope", True, True, False), ("true", True, False, True)],
        )
        self.assertEqual(
            _split_shell_commands("cd nope && true"),
            [("cd nope", True, True, False), ("true", True, False, True)],
        )
        self.assertEqual(_split_shell_commands("cd nope &&"), [("cd nope", True, False, False)])
        self.assertEqual(_split_shell_commands("cd nope ||"), [("cd nope", True, True, False)])
        self.assertEqual(
            _split_shell_commands("cp a\\\nb"),
            [("cp ab", True, False, False)],
        )
        self.assertEqual(_split_shell_commands("cp a\\\n"), [("cp a", True, False, False)])
        self.assertEqual(_split_shell_commands("cp a\\"), [("cp a\\", True, False, False)])
        self.assertEqual(
            _split_shell_commands('"a\\\nb"'),
            [('"ab"', True, False, False)],
        )
        self.assertEqual(_split_shell_commands('"a\\\n"'), [('"a"', True, False, False)])
        self.assertEqual(_split_shell_commands('"a\\\n'), [('"a', True, False, False)])
        self.assertEqual(_split_shell_commands('"a\\'), [('"a\\', True, False, False)])
        self.assertEqual(
            _split_shell_commands("'a\\\nb'"),
            [("'a\\\nb'", True, False, False)],
        )
        self.assertFalse(_next_errexit(["set", "+e"], [False, False], True))
        self.assertTrue(_next_errexit(["set", "-e"], [False, False], False))
        self.assertTrue(_next_errexit(["set", "+x"], [False, False], True))
        self.assertFalse(
            _next_errexit(["set", "+o", "errexit"], [False, False, False], True)
        )
        self.assertTrue(
            _next_errexit(["set", "-o", "errexit"], [False, False, False], False)
        )
        self.assertFalse(_next_errexit(["set", "+e"], [True, False], True))
        self.assertFalse(_next_errexit(["set", "+e"], [False, True], True))
        self.assertTrue(_next_errexit(["set", "+o"], [False, False], True))
        self.assertFalse(
            _next_errexit(["set", "+o", "errexit"], [False, False, True], True)
        )
        self.assertTrue(
            _next_errexit(["set", "+o", "-e"], [False, False, False], False)
        )
        self.assertTrue(_next_errexit(["set", "Ze"], [False, False], True))
        self.assertTrue(
            _next_errexit(["set", "+e", "-e"], [False, True, False], False)
        )
        self.assertTrue(
            _next_errexit(["set", "+x", "-e"], [False, False, False], False)
        )
        self.assertFalse(_next_errexit(["set", "+ex"], [False, False], True))
        self.assertTrue(
            _next_errexit(
                ["set", "+o", "errexit", "-e"],
                [False, False, False, False],
                False,
            )
        )
        self.assertEqual(_leading_redirect_span([">", "/dev/null", "cp"], 0), 2)
        self.assertEqual(_leading_redirect_span([">", "/dev/null"], 0), 2)
        self.assertEqual(_leading_redirect_span([">"], 0), 1)
        self.assertEqual(_leading_redirect_span(["cp"], 0), 0)
        self.assertEqual(_leading_redirect_span([">/dev/null", "cp"], 0), 1)
        self.assertEqual(
            _command_body([">", "/dev/null", "cp", "-r", "a", "b"]),
            ["cp", "-r", "a", "b"],
        )
        self.assertEqual(
            _command_body([">", "/dev/null", "command", "cp"]),
            ["cp"],
        )
        self.assertEqual(
            _command_body([">", "/tmp/a", "2>", "/tmp/b", "cp", "a", "b"]),
            ["cp", "a", "b"],
        )
        self.assertEqual(
            _command_body(['command', "cp"], [True, False]),
            ["cp"],
        )
        self.assertEqual(_leading_redirect_span(["2>", "/tmp/b", "cp"], 0), 2)
        self.assertTrue(_template_errexit(""))
        self.assertTrue(
            _template_errexit("bash --noprofile --norc -eo pipefail {0}")
        )
        self.assertFalse(_template_errexit("bash {0}"))
        self.assertTrue(_template_errexit("bash -e {0}"))
        self.assertFalse(_template_errexit("pwsh {0}"))
        self.assertEqual(
            _step_shell({"shell": " bash {0} "}, {"defaults": {"run": {"shell": "bash -e {0}"}}}, {}),
            "bash {0}",
        )
        self.assertEqual(
            _step_shell({}, {"defaults": {"run": {"shell": "bash {0}"}}}, {"defaults": {"run": {"shell": "bash -e {0}"}}}),
            "bash {0}",
        )
        for word in (">", ">>", "<", "<<", "<>", ">&", "<&", ">|", "&>", "&>>"):
            self.assertEqual(
                _command_body([word, "/dev/null", "cp", "a", "b"]),
                ["cp", "a", "b"],
                word,
            )
        self.assertTrue(
            _archive_copied_onto_book(
                "pushd docs/archiv?\n"
                "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
                "",
            )
        )
        self.assertFalse(_shell_words('"x" if')[1][1])
        self.assertEqual(_shell_words('"x" cd docs/archiv?')[2][2], "docs/archiv?")
        failed_glob = _shell_states("cd docs/arch*\ntrue", "")
        self.assertEqual(len(failed_glob), 1)
        self.assertEqual(failed_glob[0].cwd, "")
        self.assertEqual(failed_glob[0].paths, [])
        self.assertTrue(failed_glob[0].stopped)
        self.assertIs(
            _archive_copied_onto_book(
                "cp -r docs/archive/benchmark_dashboard "
                "docs/book/dashboard/benchmark_dashboard\n"
                "cd docs/arch*",
                "",
            ),
            True,
        )
        self.assertTrue(
            _archive_copied_onto_book(
                'cp "" -r docs/archive/benchmark_dashboard '
                "docs/book/dashboard/benchmark_dashboard",
                "",
            )
        )
        self.assertTrue(
            _archive_copied_onto_book(
                'cp -r $(echo "docs/archive/benchmark_dashboard") '
                "docs/book/dashboard/benchmark_dashboard",
                "",
            )
        )
        self.assertTrue(_shell_words('cp $(echo "a\\b") dest')[1][0].startswith("$("))
        self.assertTrue(_shell_words("`echo a\\b`")[0][0].startswith("`"))
        self.assertTrue(_template_errexit("bash +o -e {0}"))
        self.assertTrue(_template_errexit("bash -o errexit {0}"))
        self.assertFalse(_template_errexit("bash +o errexit {0}"))
        self.assertTrue(_template_errexit("sh -e {0}"))
        self.assertFalse(_template_errexit("dash {0}"))
        self.assertEqual(_glob_escape("*"), "[*]")
        self.assertEqual(_glob_escape("a"), "a")
        self.assertFalse(_has_glob("docs"))
        self.assertTrue(_has_glob("docs/archiv?"))
        self.assertEqual(_command_body(["if", "cp", "a", "b"]), ["cp", "a", "b"])
        self.assertFalse(
            _next_errexit(["command", "set", "+e"], [False, False, False], True)
        )
        self.assertFalse(
            _next_errexit(["eval", "set", "+e"], [False, False, False], True)
        )
        self.assertFalse(
            _next_errexit(["FOO=1", "builtin", "set", "+e"], [False, False, False, False], True)
        )
        self.assertTrue(
            _archive_copied_onto_book(
                "cd $(echo archive)\n"
                "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
                "docs",
            )
        )
        self.assertTrue(
            _archive_copied_onto_book(
                "cd `echo archive`\n"
                "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
                "docs",
            )
        )
        stacked = _shell_states("pushd docs/book\ncd docs/archiv?\npopd\ntrue", "")
        self.assertEqual(stacked[0].cwd, "")
        popped = _shell_states("pushd docs/book\npopd docs/archiv?\ntrue", "")
        self.assertEqual(popped[0].cwd, "")
        self.assertTrue(
            _archive_copied_onto_book(
                "> /dev/null cp -r docs/archive/benchmark_dashboard "
                "docs/book/dashboard/benchmark_dashboard",
                "",
            )
        )
        self.assertTrue(
            _archive_copied_onto_book(
                "cp docs/arch* /tmp/out\n"
                "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
                "",
            )
        )
        self.assertTrue(
            _archive_copied_onto_book(
                "pushd docs/arch*\n"
                "popd\n"
                "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
                "",
            )
        )
        self.assertFalse(
            _archive_copied_onto_book(
                "cd 'docs/arch*'\n"
                "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
                "",
            )
        )
        self.assertTrue(
            _archive_copied_onto_book(
                "cd\n"
                "cp -r docs/archive/benchmark_dashboard "
                "docs/book/dashboard/benchmark_dashboard",
                "",
            )
        )
        self.assertTrue(
            _archive_copied_onto_book(
                "cd /tmp/no-such*\n"
                "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
                "",
            )
        )
        self.assertTrue(
            _archive_copied_onto_book(
                "cd docs/a[r]chiv?*\n"
                "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
                "",
            )
        )
        self.assertTrue(
            _archive_copied_onto_book(
                "cd /*\n"
                "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
                "",
            )
        )
        self.assertRaises(
            AssertionError,
            assert_docs_no_archive_benchmark_dashboard_copy,
            "name: Documentation\n"
            "on: [push]\n"
            "jobs:\n"
            "  build:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - echo only\n"
            "      - name: Copy\n"
            "        run: cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard\n",
        )
        self.assertEqual(_run_paths("command", ""), [])
        self.assertEqual(
            _command_body(["command", "-v", "cp"]),
            ["command", "-v", "cp"],
        )
        self.assertEqual(_command_body(["fi"]), [])
        self.assertEqual(_command_body(["{"]), [])
        self.assertEqual(
            _command_body(["if", "elif", "then", "else", "fi"]),
            [],
        )
        self.assertEqual(_command_body(["then", "cd"]), ["cd"])
        self.assertEqual(_command_body(["else", "cp"]), ["cp"])
        self.assertEqual(_command_body(["builtin", "cd"]), ["cd"])
        self.assertEqual(_command_body(["command", "cd"]), ["cd"])
        self.assertEqual(_command_body(["command", "command", "cd"]), ["cd"])
        self.assertEqual(_command_body(["command", "then", "cp"]), ["cp"])
        self.assertEqual(_run_paths("true &", ""), [])
        joined = _run_paths(
            "cd docs|& cp -r archive/benchmark_dashboard book/dashboard/benchmark_dashboard",
            "",
        )
        self.assertIn("archive/benchmark_dashboard", joined)
        self.assertNotIn("docs/archive/benchmark_dashboard", joined)
        self.assertEqual(_expand_assigned_word("${dest", {"des": "BOOK"}), "${dest")
        self.assertEqual(_expand_assigned_word("xxdest}", {"dest": "BOOK"}), "xxdest}")
        self.assertEqual(_expand_assigned_word("xdest", {"dest": "BOOK"}), "xdest")
        self.assertEqual(
            _expand_assigned_word("$dest-x", {"dest-x": "BOOK"}),
            "$dest-x",
        )
        self.assertEqual(_expand_assigned_word("dest", {"dest": "BOOK"}), "dest")
        assigned = _run_paths(
            "dest=docs/book/dashboard/benchmark_dashboard; "
            "cp docs/archive/benchmark_dashboard ${dest}",
            "",
        )
        self.assertIn("docs/archive/benchmark_dashboard", assigned)
        self.assertIn("docs/book/dashboard/benchmark_dashboard", assigned)
        unassigned = _run_paths(
            "dest=$other; cp docs/archive/benchmark_dashboard $dest",
            "",
        )
        self.assertIn("$dest", unassigned)
        self.assertNotIn("docs/book/dashboard/benchmark_dashboard", unassigned)
        backtick_assign = _run_paths(
            "dest=`other`; cp docs/archive/benchmark_dashboard $dest",
            "",
        )
        self.assertIn("$dest", backtick_assign)
        self.assertIn(
            "docs/archive/benchmark_dashboard",
            _run_paths(
                "C:\\bin\\cp docs/archive/benchmark_dashboard "
                "docs/book/dashboard/benchmark_dashboard",
                "",
            ),
        )
        background_assign = _run_paths(
            "dest=docs/book/dashboard/benchmark_dashboard & "
            "cp docs/archive/benchmark_dashboard $dest",
            "",
        )
        self.assertIn("$dest", background_assign)
        self.assertNotIn("docs/book/dashboard/benchmark_dashboard", background_assign)
        self.assertEqual(
            _unwrap_echo_literal("$(echo -n docs/archive/benchmark_dashboard/index.html)"),
            "docs/archive/benchmark_dashboard/index.html",
        )
        self.assertEqual(
            _unwrap_echo_literal("$(echo Zdocs/archive/benchmark_dashboardZ)"),
            "Zdocs/archive/benchmark_dashboardZ",
        )
        self.assertIsNone(_quoted_literal("ZdashboardZ"))
        self.assertIsNone(_pages_input_path("${{ ZdashboardZ }}"))
        self.assertEqual(
            _pages_input_path("docs/archive/benchmark_dashboard"),
            "docs/archive/benchmark_dashboard",
        )
        masked_cd = _run_paths(
            "if [ -d nope ]; then cd nope; fi\n"
            "cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard",
            "",
        )
        self.assertIn("docs/archive/benchmark_dashboard", masked_cd)
        self.assertIn("docs/book/dashboard/benchmark_dashboard", masked_cd)
        masked_assign = _run_paths(
            "SRC=docs/archive/benchmark_dashboard\n"
            "if false; then SRC=nope; fi\n"
            'cp -r "$SRC" docs/book/dashboard/benchmark_dashboard',
            "",
        )
        self.assertIn("docs/archive/benchmark_dashboard", masked_assign)
        self.assertIn("docs/book/dashboard/benchmark_dashboard", masked_assign)
        unconditional_cd = _run_paths(
            "cd nope\n"
            "cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard",
            "",
        )
        self.assertNotIn("docs/archive/benchmark_dashboard", unconditional_cd)
        self.assertIn("nope/docs/archive/benchmark_dashboard", unconditional_cd)
        self.assertFalse(_next_errexit(["set", "--", "-e"], [False, False, False], False))
        self.assertTrue(_next_errexit(["set", "--", "+e"], [False, False, False], True))
        self.assertTrue(_next_errexit(["set", "-e", "--", "+e"], [False, False, False, False], False))
        self.assertEqual(_read_shopt(["-uo", "errexit"], True, False), (False, False))
        self.assertEqual(_read_shopt(["-u", "-o", "errexit"], True, False), (False, False))
        self.assertEqual(_read_shopt(["-s", "-o", "errexit"], False, False), (True, False))
        self.assertEqual(_read_shopt(["-s", "expand_aliases"], True, False), (True, True))
        self.assertFalse(_template_errexit("bash {0} -e"))
        self.assertFalse(_template_errexit("bash {0} -o errexit"))
        self.assertTrue(_template_errexit("bash -e {0} -x"))
        self.assertIs(_template_errexit("pwsh {0}"), False)
        self.assertIs(_template_errexit("dash {0}"), False)
        self.assertEqual(
            _step_shell({}, {}, {"defaults": {"run": {"shell": "bash {0}"}}}),
            "bash {0}",
        )
        self.assertEqual(_defaults_shell(None), "")
        self.assertEqual(_defaults_shell([]), "")
        self.assertEqual(_defaults_shell({"run": {"shell": "  "}}), "")
        self.assertEqual(_defaults_shell({"run": "bash"}), "")
        self.assertEqual(
            _resolve_run_path("${GITHUB_WORKSPACE}/docs/archive/benchmark_dashboard", "docs/book"),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(
            _resolve_run_path("GITHUB_WORKSPACE/docs/archive/benchmark_dashboard", "other"),
            "docs/archive/benchmark_dashboard",
        )
        self.assertEqual(_resolve_run_path("docs/*", ""), "docs")
        self.assertEqual(
            _resolve_run_path("docs/book/dashboard/*", ""),
            "docs/book/dashboard",
        )
        self.assertEqual(
            _resolve_run_path("./docs/book/dashboard/*", ""),
            "docs/book/dashboard",
        )
        self.assertEqual(_closing_paren("(')')", 0), 4)
        self.assertEqual(_closing_paren('("\\")")', 0), 6)
        self.assertEqual(_closing_paren("(", 0), 0)
        self.assertEqual(_closing_paren("(abc", 0), 3)
        self.assertEqual(_closing_paren('("a")', 0), 4)
        self.assertEqual(_closing_backtick("`a`", 0), 2)
        self.assertEqual(_closing_backtick("`\\``", 0), 3)
        self.assertEqual(_closing_backtick("`", 0), 0)
        self.assertIsNone(_shell_words("cp")[0][2])
        self.assertEqual(len(_shell_words("$(echo a b)")), 1)
        self.assertEqual(_shell_words('""'), [])
        self.assertEqual(_shell_words("a*")[0][2], "a*")
        self.assertIsNone(_shell_words("'a*'")[0][2])
        self.assertEqual(_opening_depth(["if", "cp"], ["cp"], 0, [False, False]), 1)
        self.assertEqual(_opening_depth(["if", "cp"], ["cp"], 0, [True, False]), 0)
        self.assertEqual(_opening_depth(["fi", "cp"], ["cp"], 1, [False, False]), 0)
        self.assertEqual(_opening_depth(["cp"], ["nope"], 0), 1)
        self.assertEqual(_glob_directories("docs/archiv?", ""), ["docs/archive"])
        self.assertGreater(len(_glob_directories("docs/arch*", "")), 1)
        self.assertIs(_archive_copied_onto_book("echo ok", ""), False)
        self.assertIs(
            _archive_copied_onto_book(
                "Z x cp -r docs/archive/benchmark_dashboard "
                "docs/book/dashboard/benchmark_dashboard",
                "",
            ),
            False,
        )
        self.assertIs(
            _archive_copied_onto_book(
                "cp -r docs/archive/benchmark_dashboard "
                "docs/book/dashboard/benchmark_dashboard\n"
                "pushd docs/arch*",
                "",
            ),
            True,
        )
        one = (True, False, False)
        self.assertEqual(_split_shell_commands("2>&1 cp a b"), [("2>&1 cp a b", *one)])
        self.assertEqual(
            _split_shell_commands("&>/dev/null cp a b"),
            [("&>/dev/null cp a b", *one)],
        )
        self.assertEqual(
            _split_shell_commands("&>>/dev/null cp a b"),
            [("&>>/dev/null cp a b", *one)],
        )
        self.assertEqual(
            _split_shell_commands(">| /dev/null cp a b"),
            [(">| /dev/null cp a b", *one)],
        )
        self.assertEqual(
            _split_shell_commands("echo foo>&2"),
            [("echo foo>&2", *one)],
        )
        self.assertEqual(
            _split_shell_commands("echo foo>|bar"),
            [("echo foo>|bar", *one)],
        )
        self.assertEqual(
            _split_shell_commands("echo foo&>bar"),
            [("echo foo&>bar", *one)],
        )
        self.assertEqual(
            _split_shell_commands("a>&&b"),
            [("a>", True, True, False), ("b", True, False, True)],
        )
        self.assertEqual(
            _split_shell_commands("a>||b"),
            [("a>", True, True, False), ("b", True, False, True)],
        )
        self.assertEqual(
            _split_shell_commands("a|&b"),
            [("a", False, False, False), ("b", True, False, False)],
        )
        self.assertEqual(
            _split_shell_commands("cd docs&extra"),
            [("cd docs", False, False, False), ("extra", True, False, False)],
        )
        self.assertEqual(
            _split_shell_commands("2>&1&&cp a b"),
            [("2>&1", True, True, False), ("cp a b", True, False, True)],
        )
        self.assertEqual(
            _split_shell_commands("a>&2&&b"),
            [("a>&2", True, True, False), ("b", True, False, True)],
        )
        self.assertEqual(_redirect_operator_end("a>&&b", 2, "a>"), 2)
        self.assertEqual(_redirect_operator_end("echo>&2", 5, "echo>"), 7)
        self.assertEqual(_redirect_operator_end("2>&1 cp", 2, "2>"), 4)
        self.assertEqual(_redirect_operator_end("echo>|f", 5, "echo>"), 7)
        self.assertEqual(_redirect_operator_end("2>&-", 2, "2>"), 4)
        self.assertEqual(
            _strip_trailing_redirects(
                ["cp", "a", "b", ">", "f"],
                [False, False, False, False, False],
                [None, None, None, None, None],
            )[0],
            ["cp", "a", "b"],
        )
        self.assertEqual(
            _strip_trailing_redirects(
                ["cp", "a", "b", "2>&1"],
                [False, False, False, False],
                [None, None, None, None],
            )[0],
            ["cp", "a", "b"],
        )
        redirect_words = ["cp", "a", ">", "f"]
        redirect_quoted = [False, False, False, False]
        redirect_globs: list[str | None] = [None, None, None, None]
        self.assertEqual(
            _strip_trailing_redirects(redirect_words, redirect_quoted, redirect_globs)[0],
            ["cp", "a"],
        )
        self.assertEqual(redirect_words, ["cp", "a", ">", "f"])
        self.assertEqual(redirect_quoted, [False, False, False, False])
        self.assertEqual(redirect_globs, [None, None, None, None])
        kept, funcs = _extract_functions("publish() { cp a b; }\npublish")
        self.assertEqual(funcs, {"publish": " cp a b; "})
        self.assertIn("publish", kept)
        kept, funcs = _extract_functions("function publish { cp a b; }\npublish")
        self.assertEqual(funcs, {"publish": " cp a b; "})
        kept, funcs = _extract_functions("function publish() { cp a b; }\npublish")
        self.assertEqual(funcs, {"publish": " cp a b; "})
        kept, funcs = _extract_functions("publish() { echo '}'; }\npublish")
        self.assertEqual(funcs, {"publish": " echo '}'; "})
        kept, funcs = _extract_functions("pre publish() { cp a b; } post")
        self.assertEqual(funcs, {"publish": " cp a b; "})
        self.assertIn("pre", kept)
        self.assertIn("post", kept)
        kept, funcs = _extract_functions("publish () { cp a b; }")
        self.assertEqual(list(funcs), ["publish"])
        text, funcs = _extract_functions("Date().toISOString()")
        self.assertEqual(funcs, {})
        self.assertEqual(text, "Date().toISOString()")
        text, funcs = _extract_functions("'publish() { cp a b; }'")
        self.assertEqual(funcs, {})
        text, funcs = _extract_functions("$(publish() { cp a b; })")
        self.assertEqual(funcs, {})
        self.assertEqual(
            _match_function("publish() { cp a b; }", 0),
            ("publish", " cp a b; ", 21),
        )
        self.assertEqual(
            _match_function("function publish { cp a b; }", 0),
            ("publish", " cp a b; ", 28),
        )
        self.assertEqual(
            _match_function("function publish() { cp a b; }", 0),
            ("publish", " cp a b; ", 30),
        )
        self.assertEqual(_match_function("publish () { cp; }", 0)[0], "publish")
        self.assertIsNone(_match_function("Date().toISOString()", 0))
        self.assertIsNone(_match_function("not a function", 0))
        self.assertIsNone(_match_function("xpublish() { }", 1))
        self.assertEqual(_matching_brace("{a}", 0), 2)
        self.assertEqual(_matching_brace("{a{b}c}", 0), 6)
        self.assertEqual(_matching_brace("{a'}'b}", 0), 6)
        self.assertEqual(_matching_brace('{a"}"b}', 0), 6)
        self.assertEqual(_matching_brace("{a\\}b}", 0), 3)
        self.assertEqual(_read_shopt(["-u", "expand_aliases"], True, True), (True, False))
        self.assertEqual(_read_shopt(["--", "-s", "errexit"], True, False), (True, False))
        self.assertEqual(_read_shopt(["-s", "-u", "-o", "errexit"], True, False), (True, False))
        self.assertIs(_template_errexit("bash -e {0}"), True)
        self.assertIs(_template_errexit("bash -- -e {0}"), False)
        self.assertIs(_template_errexit("bash -o errexit {0}"), True)
        self.assertEqual(_skip_horizontal_space("  a", 0), 2)
        self.assertTrue(_word_edge("abc", 3))
        self.assertFalse(_word_edge("abc", 1))
        self.assertEqual(_alias_binding(["alias", "enter=cd"]), ("enter", "cd"))
        self.assertIsNone(_alias_binding(["alias", "1bad=cd"]))
        self.assertFalse(_cd_uses_cdpath(".archive", {"CDPATH": "docs"}))
        self.assertFalse(_cd_uses_cdpath("/tmp", {"CDPATH": "docs"}))
        self.assertTrue(_cd_uses_cdpath("archive", {"CDPATH": "docs"}))
        self.assertEqual(_cdpath_directory("archive", "", "docs"), "docs/archive")
        self.assertIsNone(_cdpath_directory("nope", "", "docs"))
        rel_copy = "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard"
        book_copy = (
            "cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard"
        )
        self.assertIs(
            _archive_copied_onto_book(
                "CDPATH=missing:docs\ncd archive\n" + rel_copy, ""
            ),
            True,
        )
        self.assertIs(
            _archive_copied_onto_book("CDPATH=missing\ncd archive\n" + rel_copy, ""),
            False,
        )
        self.assertIs(
            _archive_copied_onto_book("CDPATH=docs:\ncd archive\n" + rel_copy, ""),
            True,
        )
        self.assertIs(
            _archive_copied_onto_book("trap '" + book_copy + "' 0\ntrue", ""),
            True,
        )
        self.assertIs(
            _archive_copied_onto_book("trap '" + book_copy + "' exit\ntrue", ""),
            True,
        )
        nested = "inner() { " + book_copy + "; }\nouter() { inner; }\nouter"
        self.assertIs(_archive_copied_onto_book(nested, ""), True)
        chain = ["f0() { " + book_copy + "; }"]
        for index in range(1, 9):
            chain.append(f"f{index}() {{ f{index - 1}; }}")
        chain.append("f8")
        self.assertIs(_archive_copied_onto_book("\n".join(chain), ""), True)
        plain = ["g0() { true; }"]
        for index in range(1, 9):
            plain.append(f"g{index}() {{ g{index - 1}; }}")
        plain.append("g8")
        self.assertIs(_archive_copied_onto_book("\n".join(plain), ""), True)
        short = ["h0() { true; }"]
        for index in range(1, 5):
            short.append(f"h{index}() {{ h{index - 1}; }}")
        short.append("h4")
        self.assertIs(_archive_copied_onto_book("\n".join(short), ""), False)
        alias_names = [chr(ord("a") + index) for index in range(10)]
        alias_lines = ["shopt -s expand_aliases"]
        for index, name in enumerate(alias_names[:-1]):
            alias_lines.append(f"alias {name}={alias_names[index + 1]}")
        alias_lines.append("alias j='cd scripts'")
        alias_lines.append("a")
        alias_states = _shell_states("\n".join(alias_lines), "")
        self.assertEqual([item.cwd for item in alias_states], [""])
        eval_lines = ["e5() { true; }"]
        for index in range(4, 0, -1):
            eval_lines.append(f"e{index}() {{ eval e{index + 1}; }}")
        eval_lines.append("e1")
        eval_states = _shell_states("\n".join(eval_lines), "")
        self.assertTrue(any(item.unmodeled == "call-depth" for item in eval_states))

        def _function_chain(count: int) -> str:
            lines = [
                "f0() { cp -r docs/archive/benchmark_dashboard "
                "docs/book/dashboard/benchmark_dashboard; }"
            ]
            for index in range(1, count + 1):
                lines.append(f"f{index}() {{ f{index - 1}; }}")
            lines.append(f"f{count}")
            return "\n".join(lines)

        def _copied(states: list[_ShellState]) -> bool:
            return any(item.paths for item in states) and all(not item.unmodeled for item in states)

        trap_under = "trap '" + _function_chain(6).replace("\n", "; ") + "' EXIT\ntrue"
        trap_over = "trap '" + _function_chain(7).replace("\n", "; ") + "' EXIT\ntrue"
        self.assertTrue(_copied(_shell_states(trap_under, "")))
        self.assertFalse(_copied(_shell_states(trap_over, "")))
        eval_under = _function_chain(6) + "\neval f6"
        self.assertTrue(_copied(_shell_states(eval_under, "")))
        source_name = f"depth-{os.getpid()}.sh"
        source_path = ROOT / "scripts" / "ci" / "testdata" / "docs_source_copy" / source_name
        source_rel = f"scripts/ci/testdata/docs_source_copy/{source_name}"
        try:
            source_path.write_text(_function_chain(6) + "\n", encoding="utf-8")
            self.assertTrue(_copied(_shell_states(f". {source_rel}", "")))
            source_path.write_text(_function_chain(7) + "\n", encoding="utf-8")
            self.assertFalse(_copied(_shell_states(f". {source_rel}", "")))
        finally:
            source_path.unlink(missing_ok=True)
        multi_under = ["shopt -s expand_aliases"]
        multi_over = ["shopt -s expand_aliases"]
        for index in range(8):
            multi_under.append(f"alias {chr(ord('a') + index)}='{chr(ord('b') + index)}; true'")
            multi_over.append(f"alias {chr(ord('a') + index)}='{chr(ord('b') + index)}; true'")
        multi_under.append("alias i='cd scripts'")
        multi_under.append("a")
        multi_over.append("alias i='j; true'")
        multi_over.append("alias j='cd scripts'")
        multi_over.append("a")
        self.assertEqual([item.cwd for item in _shell_states("\n".join(multi_under), "")], ["scripts"])
        self.assertEqual([item.cwd for item in _shell_states("\n".join(multi_over), "")], [""])
        link_name = f"escape-{os.getpid()}.sh"
        link = ROOT / "scripts" / "ci" / "testdata" / "docs_source_copy" / link_name
        big = ROOT / "scripts" / "ci" / "testdata" / "docs_source_copy" / f"big-{os.getpid()}.sh"
        outside_dir = Path(tempfile.mkdtemp())
        try:
            outside = outside_dir / "outside.sh"
            outside.write_text("true\n", encoding="utf-8")
            link.symlink_to(outside)
            self.assertIsNone(
                _read_workspace_file(
                    f"scripts/ci/testdata/docs_source_copy/{link_name}"
                )
            )
            big.write_bytes(b"a" * 1_000_001)
            self.assertIsNone(
                _read_workspace_file(
                    f"scripts/ci/testdata/docs_source_copy/big-{os.getpid()}.sh"
                )
            )
        finally:
            link.unlink(missing_ok=True)
            big.unlink(missing_ok=True)
            shutil.rmtree(outside_dir, ignore_errors=True)
        self.assertIs(
            _archive_copied_onto_book(
                "A=docs/archive\nB='$A'\ncd \"$B\" || true\n"
                "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
                "",
            ),
            False,
        )
        self._pages_form_oracle()


    def _pages_form_oracle(self) -> None:
        """Pin shell-form results the pages suite reads."""
        expected = json.loads(
'{"split:2>&1 cp a b":["ok","[(\'2>&1 cp a b\', True, False, False)]"],"split:&>/dev/null cp a b":["ok","[(\'&>/dev/null cp a b\', True, False, False)]"],"split:&>>/dev/null cp a b":["ok","[(\'&>>/dev/null cp a b\', True, False, False)]"],"split:>| /dev/null cp a b":["ok","[(\'>| /dev/null cp a b\', True, False, False)]"],"split:2>&- cp a b":["ok","[(\'2>&- cp a b\', True, False, False)]"],"split:>&2 echo hi":["ok","[(\'>&2 echo hi\', True, False, False)]"],"split:<&0 cat":["ok","[(\'<\', False, False, False), (\'0 cat\', True, False, False)]"],"split:cd docs/archive 2>&1":["ok","[(\'cd docs/archive 2>&1\', True, False, False)]"],"split:SRC=docs/archive 2>&1":["ok","[(\'SRC=docs/archive 2>&1\', True, False, False)]"],"split:a&&b":["ok","[(\'a\', True, True, False), (\'b\', True, False, True)]"],"split:a||b":["ok","[(\'a\', True, True, False), (\'b\', True, False, True)]"],"split:a|b":["ok","[(\'a\', False, False, False), (\'b\', True, False, False)]"],"split:a&b":["ok","[(\'a\', False, False, False), (\'b\', True, False, False)]"],"split:a|&b":["ok","[(\'a\', False, False, False), (\'b\', True, False, False)]"],"split:cd docs&extra":["ok","[(\'cd docs\', False, False, False), (\'extra\', True, False, False)]"],"split:a>&&b":["ok","[(\'a>\', True, True, False), (\'b\', True, False, True)]"],"split:a>||b":["ok","[(\'a>\', True, True, False), (\'b\', True, False, True)]"],"split:a>&2&&b":["ok","[(\'a>&2\', True, True, False), (\'b\', True, False, True)]"],"split:a&>b&&c":["ok","[(\'a&>b\', True, True, False), (\'c\', True, False, True)]"],"split:echo Z && cp a b":["ok","[(\'echo Z\', True, True, False), (\'cp a b\', True, False, True)]"],"split:true & Z":["ok","[(\'true\', False, False, False), (\'Z\', True, False, False)]"],"split:cmd>file":["ok","[(\'cmd>file\', True, False, False)]"],"split:cmd>>file":["ok","[(\'cmd>>file\', True, False, False)]"],"split:a\\nb":["ok","[(\'a\', True, False, False), (\'b\', True, False, False)]"],"split:a;b":["ok","[(\'a\', True, False, False), (\'b\', True, False, False)]"],"split:\'a&&b\'":["ok","[(\\"\'a&&b\'\\", True, False, False)]"],"split:\\"a&&b\\"":["ok","[(\'\\"a&&b\\"\', True, False, False)]"],"split:a\\\\\\nb":["ok","[(\'ab\', True, False, False)]"],"split:2>&1&&cp a b":["ok","[(\'2>&1\', True, True, False), (\'cp a b\', True, False, True)]"],"split:echo foo>&2":["ok","[(\'echo foo>&2\', True, False, False)]"],"split:echo foo>|bar":["ok","[(\'echo foo>|bar\', True, False, False)]"],"split:echo foo&>bar":["ok","[(\'echo foo&>bar\', True, False, False)]"],"split:echo foo&>>bar":["ok","[(\'echo foo&>>bar\', True, False, False)]"],"split:echo foo<&0":["ok","[(\'echo foo<\', False, False, False), (\'0\', True, False, False)]"],"split:echo foo 2>&1 | cat":["ok","[(\'echo foo 2>&1\', False, False, False), (\'cat\', True, False, False)]"],"end:2>&1 cp":["ok","4"],"end:a&&b":["ok","1"],"end:a||b":["ok","1"],"end:a|&b":["ok","1"],"end:a&b":["ok","1"],"end:echo>&2":["ok","7"],"end:echo>|f":["ok","7"],"end:echo&>f":["ok","5"],"end:echo&>>f":["ok","5"],"end:a>&&b":["ok","2"],"end:Z>&1":["ok","1"],"end:2>&-":["ok","4"],"end:<&0":["ok","1"],"fn:publish() { cp a b; }\\npublish":["ok","(\' \\\\npublish\', {\'publish\': \' cp a b; \'})"],"fn:function publish { cp a b; }\\np":["ok","(\' \\\\npublish\', {\'publish\': \' cp a b; \'})"],"fn:function publish() { cp a b; }":["ok","(\' \\\\npublish\', {\'publish\': \' cp a b; \'})"],"fn:Date().toISOString()":["ok","(\'Date().toISOString()\', {})"],"fn:\'publish() { cp a b; }\'":["ok","(\\"\'publish() { cp a b; }\'\\", {})"],"fn:$(publish() { cp a b; })":["ok","(\'$(publish() { cp a b; })\', {})"],"fn:publish() { echo \'}\'; }\\npublis":["ok","(\' \\\\npublish\', {\'publish\': \\" echo \'}\'; \\"})"],"fn:pre publish() { cp a b; } post":["ok","(\'pre   post\', {\'publish\': \' cp a b; \'})"],"fn:a() { b; }\\nZ() { c; }":["ok","(\' \\\\n \', {\'a\': \' b; \', \'Z\': \' c; \'})"],"brace:{a}":["ok","2"],"brace:{a{b}c}":["ok","6"],"brace:{a\'}\'b}":["ok","6"],"brace:{a\\"}\\"b}":["ok","6"],"brace:{a\\\\}b}":["ok","3"],"brace:{":["ok","None"],"brace:a{b":["ok","None"],"match:publish() { cp a b; }":["ok","(\'publish\', \' cp a b; \', 21)"],"match:function publish { cp a b; }":["ok","(\'publish\', \' cp a b; \', 28)"],"match:function publish() { cp a b; }":["ok","(\'publish\', \' cp a b; \', 30)"],"match:not a function":["ok","None"],"match:xpublish() { }":["ok","(\'xpublish\', \' \', 14)"],"match:publish () { cp; }":["ok","(\'publish\', \' cp; \', 18)"],"match:Date().toISOString()":["ok","None"],"strip:cp a b 2>&1":["ok","([\'cp\', \'a\', \'b\'], [False, False, False], [None, None, None], [False, False, False])"],"strip:cp a b > f":["ok","([\'cp\', \'a\', \'b\'], [False, False, False], [None, None, None], [False, False, False])"],"strip:2>&1 cp a b":["ok","([\'2>&1\', \'cp\', \'a\', \'b\'], [False, False, False, False], [None, None, None, None], [False, False, False, False])"],"strip:cp a b":["ok","([\'cp\', \'a\', \'b\'], [False, False, False], [None, None, None], [False, False, False])"],"strip:cp a b >&2":["ok","([\'cp\', \'a\', \'b\'], [False, False, False], [None, None, None], [False, False, False])"],"strip:cp \\"2>&1\\"":["ok","([\'cp\', \'\\"2>&1\\"\'], [False, True], [None, None], [False, False])"],"shopt:-uo errexit":["ok","(False, False)"],"shopt:-u -o errexit":["ok","(False, False)"],"shopt:-s -o errexit":["ok","(True, False)"],"shopt:-s expand_aliases":["ok","(False, True)"],"shopt:-u expand_aliases":["ok","(True, False)"],"shopt:-s -u -o errexit":["ok","(True, False)"],"shopt:-s globstar nullglob":["ok","(True, False)"],"shopt:-- -s errexit":["ok","(True, False)"],"shopt:-o":["ok","(True, False)"],"shopt:-Z errexit":["ok","(True, False)"],"tmpl:bash {0} -e":["ok","False"],"tmpl:bash -e {0}":["ok","True"],"tmpl:bash {0} -o errexit":["ok","False"],"tmpl:bash -o errexit {0}":["ok","True"],"tmpl:bash -- -e {0}":["ok","False"],"tmpl:pwsh":["ok","False"],"tmpl:dash {0}":["ok","False"],"tmpl:sh {0}":["ok","False"],"tmpl:":["ok","True"],"tmpl:bash {0}":["ok","False"],"tmpl:Z {0} -e":["ok","False"],"next:set -- -e":["ok","False"],"next:set -- +e":["ok","True"],"next:set -e":["ok","True"],"next:set +e":["ok","False"],"next:set -e -- +e":["ok","True"],"next:set +o -e":["ok","True"],"next:set +o errexit":["ok","False"],"next:true":["ok","True"],"next:set -Z":["ok","True"],"h:paren":["ok","4"],"h:paren2":["ok","6"],"h:tick":["ok","2"],"h:tick2":["ok","3"],"h:words":["ok","[]"],"h:words2":["ok","[(\'a*\', False, \'a*\', False)]"],"h:words3":["ok","[(\'a*\', True, None, False)]"],"h:words4":["ok","[(\'cp\', False, None, False)]"],"h:words5":["ok","[(\'$(echo a b)\', False, None, False)]"],"h:wordsZ":["ok","[(\'Z\', False, None, False)]"],"h:glob":["ok","[\'docs/archive\']"],"h:glob2":["ok","[\'docs/architecture\', \'docs/archive\']"],"h:ws":["ok","\'docs/archive/x\'"],"h:ws2":["ok","\'docs/a\'"],"h:star":["ok","\'docs/book/dashboard\'"],"h:cdpath":["ok","\'docs/archive\'"],"h:cdpath2":["ok","None"],"h:uses":["ok","True"],"h:uses2":["ok","False"],"h:uses3":["ok","False"],"h:repo":["ok","True"],"h:read":["ok","True"],"h:read2":["ok","None"],"h:edge":["ok","True"],"h:edge2":["ok","False"],"h:skip":["ok","2"],"h:alias":["ok","(\'enter\', \'cd\')"],"h:alias2":["ok","None"],"st:cp -r docs/archive/benchmark_dashboard d":["ok","((\'\', True, True, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'),)"],"cp:cp -r docs/archive/benchmark_dashboard d":["ok","True"],"st:2>&1 cp -r docs/archive/benchmark_dashbo":["ok","((\'\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'),)"],"cp:2>&1 cp -r docs/archive/benchmark_dashbo":["ok","True"],"st:&>/dev/null cp -r docs/archive/benchmark":["ok","((\'\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'),)"],"cp:&>/dev/null cp -r docs/archive/benchmark":["ok","True"],"st:>| /dev/null cp -r docs/archive/benchmar":["ok","((\'\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'),)"],"cp:>| /dev/null cp -r docs/archive/benchmar":["ok","True"],"st:cd docs/archive 2>&1|cp -r benchmark_das":["ok","((\'docs/archive\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'),)"],"cp:cd docs/archive 2>&1|cp -r benchmark_das":["ok","True"],"st:publish() { cp -r docs/archive/benchmark":["ok","((\'\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'),)"],"cp:publish() { cp -r docs/archive/benchmark":["ok","True"],"st:function relax { set +e; }|relax|cd nope":["ok","((\'docs/archive\', False, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'), (\'docs/archive/nope\', False, False, (\'docs/archive/nope/benchmark_dashboard\', \'docs/archive/book/dashboard/benchmark_dashboard\'), False, (), None, \'docs/archive\'))"],"cp:function relax { set +e; }|relax|cd nope":["ok","True"],"st:shopt -s expand_aliases|alias enter=\'cd ":["ok","((\'docs/archive\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), True, ((\'enter\', \'cd docs/archive\'),), None, \'\'),)"],"cp:shopt -s expand_aliases|alias enter=\'cd ":["ok","True"],"st:cd docs|cd archive|cd -|cp -r archive/be":["ok","((\'docs\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'docs/archive\'),)"],"cp:cd docs|cd archive|cd -|cp -r archive/be":["ok","True"],"st:CDPATH=docs|cd archive|cp -r benchmark_d":["ok","((\'docs/archive\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'),)"],"cp:CDPATH=docs|cd archive|cp -r benchmark_d":["ok","True"],"st:trap \'cp -r docs/archive/benchmark_dashb":["ok","((\'\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'),)"],"cp:trap \'cp -r docs/archive/benchmark_dashb":["ok","True"],"st:. scripts/ci/testdata/docs_source_copy/p":["ok","((\'\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'),)"],"cp:. scripts/ci/testdata/docs_source_copy/p":["ok","True"],"st:D=docs/archive|cd \\"$D\\"|cp -r benchmark_d":["ok","((\'docs/archive\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'),)"],"cp:D=docs/archive|cd \\"$D\\"|cp -r benchmark_d":["ok","True"],"st:P=docs/archiv?|cd $P|cp -r benchmark_das":["ok","((\'docs/archive\', True, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'),)"],"cp:P=docs/archiv?|cd $P|cp -r benchmark_das":["ok","True"],"st:set +e|set -- -e|cd nope|cp -r benchmark":["ok","((\'docs/archive\', False, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'), (\'docs/archive/nope\', False, False, (\'docs/archive/nope/benchmark_dashboard\', \'docs/archive/book/dashboard/benchmark_dashboard\'), False, (), None, \'docs/archive\'))"],"cp:set +e|set -- -e|cd nope|cp -r benchmark":["ok","True"],"st:set -- +e|cd nope|cp -r benchmark_dashbo":["ok","((\'docs/archive/nope\', True, False, (\'docs/archive/nope/benchmark_dashboard\', \'docs/archive/book/dashboard/benchmark_dashboard\'), False, (), None, \'docs/archive\'),)"],"cp:set -- +e|cd nope|cp -r benchmark_dashbo":["ok","True"],"st:shopt -uo errexit|cd nope|cp -r benchmar":["ok","((\'docs/archive\', False, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'), (\'docs/archive/nope\', False, False, (\'docs/archive/nope/benchmark_dashboard\', \'docs/archive/book/dashboard/benchmark_dashboard\'), False, (), None, \'docs/archive\'))"],"cp:shopt -uo errexit|cd nope|cp -r benchmar":["ok","True"],"st:eval \'set +e\'|cd nope|cp -r benchmark_da":["ok","((\'docs/archive\', False, False, (\'docs/archive/benchmark_dashboard\', \'docs/book/dashboard/benchmark_dashboard\'), False, (), None, \'\'), (\'docs/archive/nope\', False, False, (\'docs/archive/nope/benchmark_dashboard\', \'docs/archive/book/dashboard/benchmark_dashboard\'), False, (), None, \'docs/archive\'))"],"cp:eval \'set +e\'|cd nope|cp -r benchmark_da":["ok","True"],"st:cd docs/arch*|true":["ok","((\'\', True, True, (), False, (), None, \'\'),)"],"cp:cd docs/arch*|true":["ok","True"],"st:Z x cp -r docs/archive/benchmark_dashboa":["ok","((\'\', True, False, (), False, (), None, \'\'),)"],"cp:Z x cp -r docs/archive/benchmark_dashboa":["ok","False"],"st:cd -":["ok","((\'\', True, True, (), False, (), None, \'\'),)"],"cp:cd -":["ok","False"]}'
        )
        got: dict[str, list[str]] = {}

        def add(name: str, fn) -> None:
            try:
                got[name] = ["ok", repr(fn())]
            except Exception as exc:
                got[name] = ["err", type(exc).__name__]

        copy = (
            "cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard"
        )
        rel = "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard"
        splits = [
            "2>&1 cp a b", "&>/dev/null cp a b", "&>>/dev/null cp a b",
            ">| /dev/null cp a b", "2>&- cp a b", ">&2 echo hi", "<&0 cat",
            "cd docs/archive 2>&1", "SRC=docs/archive 2>&1", "a&&b", "a||b",
            "a|b", "a&b", "a|&b", "cd docs&extra", "a>&&b", "a>||b",
            "a>&2&&b", "a&>b&&c", "echo Z && cp a b", "true & Z", "cmd>file",
            "cmd>>file", "a\nb", "a;b", "'a&&b'", '"a&&b"', "a\\\nb",
            "2>&1&&cp a b", "echo foo>&2", "echo foo>|bar", "echo foo&>bar",
            "echo foo&>>bar", "echo foo<&0", "echo foo 2>&1 | cat",
        ]
        for text in splits:
            add("split:" + text, lambda text=text: _split_shell_commands(text))
        ends = [
            ("2>&1 cp", 2, "2>"), ("a&&b", 1, "a"), ("a||b", 1, "a"),
            ("a|&b", 1, "a"), ("a&b", 1, "a"), ("echo>&2", 5, "echo>"),
            ("echo>|f", 5, "echo>"), ("echo&>f", 5, "echo"),
            ("echo&>>f", 5, "echo"), ("a>&&b", 2, "a>"), ("Z>&1", 1, "Z>"),
            ("2>&-", 2, "2>"), ("<&0", 1, "<"),
        ]
        for text, index, current in ends:
            add(
                "end:" + text,
                lambda text=text, index=index, current=current: _redirect_operator_end(
                    text, index, current
                ),
            )
        funcs = [
            "publish() { cp a b; }\npublish",
            "function publish { cp a b; }\npublish",
            "function publish() { cp a b; }\npublish",
            "Date().toISOString()",
            "'publish() { cp a b; }'",
            "$(publish() { cp a b; })",
            "publish() { echo '}'; }\npublish",
            "pre publish() { cp a b; } post",
            "a() { b; }\nZ() { c; }",
        ]
        for text in funcs:
            add("fn:" + text[:30], lambda text=text: _extract_functions(text))
        for text in ["{a}", "{a{b}c}", "{a'}'b}", '{a"}"b}', "{a\\}b}", "{", "a{b"]:
            add(
                "brace:" + text,
                lambda text=text: _matching_brace(text, text.find("{") if "{" in text else 0),
            )
        for text in [
            "publish() { cp a b; }",
            "function publish { cp a b; }",
            "function publish() { cp a b; }",
            "not a function",
            "xpublish() { }",
            "publish () { cp; }",
            "Date().toISOString()",
        ]:
            add("match:" + text[:30], lambda text=text: _match_function(text, 0))
        strips = [
            (["cp", "a", "b", "2>&1"], [False] * 4, [None] * 4),
            (["cp", "a", "b", ">", "f"], [False] * 5, [None] * 5),
            (["2>&1", "cp", "a", "b"], [False] * 4, [None] * 4),
            (["cp", "a", "b"], [False] * 3, [None] * 3),
            (["cp", "a", "b", ">&2"], [False] * 4, [None] * 4),
            (["cp", '"2>&1"'], [False, True], [None, None]),
        ]
        for words, quoted, globs in strips:
            add(
                "strip:" + " ".join(words),
                lambda words=words, quoted=quoted, globs=globs: _strip_trailing_redirects(
                    words, quoted, globs
                ),
            )
        shopts = [
            (["-uo", "errexit"], True, False),
            (["-u", "-o", "errexit"], True, False),
            (["-s", "-o", "errexit"], False, False),
            (["-s", "expand_aliases"], False, False),
            (["-u", "expand_aliases"], True, True),
            (["-s", "-u", "-o", "errexit"], True, False),
            (["-s", "globstar", "nullglob"], True, False),
            (["--", "-s", "errexit"], True, False),
            (["-o"], True, False),
            (["-Z", "errexit"], True, False),
        ]
        for args, errexit, expand in shopts:
            add(
                "shopt:" + " ".join(args),
                lambda args=args, errexit=errexit, expand=expand: _read_shopt(
                    args, errexit, expand
                ),
            )
        for text in [
            "bash {0} -e", "bash -e {0}", "bash {0} -o errexit",
            "bash -o errexit {0}", "bash -- -e {0}", "pwsh", "dash {0}",
            "sh {0}", "", "bash {0}", "Z {0} -e",
        ]:
            add("tmpl:" + text, lambda text=text: _template_errexit(text))
        for text, flag in [
            ("set -- -e", False), ("set -- +e", True), ("set -e", False),
            ("set +e", True), ("set -e -- +e", True), ("set +o -e", False),
            ("set +o errexit", True), ("true", True), ("set -Z", True),
        ]:
            add(
                "next:" + text,
                lambda text=text, flag=flag: _next_errexit(
                    text.split(), [False] * len(text.split()), flag
                ),
            )
        helpers = {
            "paren": lambda: _closing_paren("(')')", 0),
            "paren2": lambda: _closing_paren('("\\")")', 0),
            "tick": lambda: _closing_backtick("`a`", 0),
            "tick2": lambda: _closing_backtick("`\\``", 0),
            "words": lambda: _shell_words('""'),
            "words2": lambda: _shell_words("a*"),
            "words3": lambda: _shell_words("'a*'"),
            "words4": lambda: _shell_words("cp"),
            "words5": lambda: _shell_words("$(echo a b)"),
            "wordsZ": lambda: _shell_words("Z"),
            "glob": lambda: _glob_directories("docs/archiv?", ""),
            "glob2": lambda: _glob_directories("docs/arch*", ""),
            "ws": lambda: _resolve_run_path(
                "$GITHUB_WORKSPACE/docs/archive/x", "docs/book"
            ),
            "ws2": lambda: _resolve_run_path("${GITHUB_WORKSPACE}/docs/a", ""),
            "star": lambda: _resolve_run_path("docs/book/dashboard/*", ""),
            "cdpath": lambda: _cdpath_directory("archive", "", "docs"),
            "cdpath2": lambda: _cdpath_directory("nope", "", "docs"),
            "uses": lambda: _cd_uses_cdpath("archive", {"CDPATH": "docs"}),
            "uses2": lambda: _cd_uses_cdpath("/tmp", {"CDPATH": "docs"}),
            "uses3": lambda: _cd_uses_cdpath(".archive", {"CDPATH": "docs"}),
            "repo": lambda: _repo_dir("docs/archive"),
            "read": lambda: _read_workspace_file(
                "scripts/ci/testdata/docs_source_copy/payload.sh"
            ) is not None,
            "read2": lambda: _read_workspace_file("../secrets"),
            "edge": lambda: _word_edge("abc", 3),
            "edge2": lambda: _word_edge("abc", 1),
            "skip": lambda: _skip_horizontal_space("  a", 0),
            "alias": lambda: _alias_binding(["alias", "enter=cd"]),
            "alias2": lambda: _alias_binding(["alias", "1bad=cd"]),
        }
        for name, fn in helpers.items():
            add("h:" + name, fn)
        scripts = [
            (copy, ""),
            ("2>&1 " + copy, ""),
            ("&>/dev/null " + copy, ""),
            (">| /dev/null " + copy, ""),
            ("cd docs/archive 2>&1\n" + rel, ""),
            ("publish() { " + copy + "\n}\npublish", ""),
            ("function relax { set +e; }\nrelax\ncd nope\n" + rel, "docs/archive"),
            (
                "shopt -s expand_aliases\nalias enter='cd docs/archive'\nenter\n" + rel,
                "",
            ),
            (
                "cd docs\ncd archive\ncd -\n"
                "cp -r archive/benchmark_dashboard book/dashboard/benchmark_dashboard",
                "",
            ),
            ("CDPATH=docs\ncd archive\n" + rel, ""),
            ("trap '" + copy + "' EXIT\ntrue", ""),
            (". scripts/ci/testdata/docs_source_copy/payload.sh", ""),
            ('D=docs/archive\ncd "$D"\n' + rel, ""),
            ("P=docs/archiv?\ncd $P\n" + rel, ""),
            ("set +e\nset -- -e\ncd nope\n" + rel, "docs/archive"),
            ("set -- +e\ncd nope\n" + rel, "docs/archive"),
            ("shopt -uo errexit\ncd nope\n" + rel, "docs/archive"),
            ("eval 'set +e'\ncd nope\n" + rel, "docs/archive"),
            ("cd docs/arch*\ntrue", ""),
            (copy + "\ncd docs/arch*", ""),
            ("Z x " + copy, ""),
            ("cd -", ""),
        ]

        def state_sig(script: str, cwd: str):
            got_states = _shell_states(script, cwd)
            return tuple(
                (
                    state.cwd,
                    state.errexit,
                    state.stopped,
                    tuple(state.paths),
                    state.expand_aliases,
                    tuple(state.aliases),
                    state.exit_trap,
                    state.oldpwd,
                )
                for state in got_states
            )

        for script, cwd in scripts:
            label = script.replace("\n", "|")[:40]
            add("st:" + label, lambda script=script, cwd=cwd: state_sig(script, cwd))
            add(
                "cp:" + label,
                lambda script=script, cwd=cwd: bool(
                    _archive_copied_onto_book(script, cwd)
                ),
            )
        self.assertEqual(set(got), set(expected))
        for name, value in expected.items():
            self.assertEqual(got[name], value, name)

    def test_benchmark_alert_gh_pages_publish_paths(self) -> None:
        alert = (WORKFLOWS / "benchmark_alert.yml").read_text(encoding="utf-8")
        _call_checker(assert_benchmark_alert_gh_pages_publish, alert)
        honoured = alert.replace("publish_dir:", "Publish_Dir:", 1).replace(
            "destination_dir:", "Destination_Dir:", 1
        )
        _call_checker(assert_benchmark_alert_gh_pages_publish, honoured)
        for force_value in ("false", "'false'", "' false '"):
            safe_force = alert.replace(
                "destination_dir: dashboard/benchmark_data\n",
                "destination_dir: dashboard/benchmark_data\n"
                f"          force_orphan: {force_value}\n",
                1,
            )
            _call_checker(assert_benchmark_alert_gh_pages_publish, safe_force)
        empty_external = alert.replace(
            "destination_dir: dashboard/benchmark_data\n",
            "destination_dir: dashboard/benchmark_data\n"
            "          external_repository: ''\n",
            1,
        )
        _call_checker(assert_benchmark_alert_gh_pages_publish, empty_external)
        for directory in (
            "benchmark_alert_scalar_step",
            "benchmark_alert_two_publishers_one_name",
            "benchmark_alert_jamesives_allowed",
            "benchmark_alert_peaceiris_unused_folder",
        ):
            fixture = _call_checker(_read_policy_fixture, directory, "benchmark_alert.yml")
            _call_checker(assert_benchmark_alert_gh_pages_publish, fixture, path=directory)
        allowed = _call_checker(
            _read_policy_fixture, "benchmark_alert_jamesives_allowed", "benchmark_alert.yml"
        )
        for force_value in ("false", "'false'", "' FALSE '"):
            explicit = allowed.replace("force: false\n", f"force: {force_value}\n", 1)
            self.assertIn("force:", explicit)
            _call_checker(
                assert_benchmark_alert_gh_pages_publish, explicit, path="jamesives-force"
            )
        folded_force = allowed.replace("force: false\n", "Force: false\n", 1)
        _call_checker(
            assert_benchmark_alert_gh_pages_publish, folded_force, path="jamesives-force-case"
        )
        for addition in (
            "          single-commit: false\n",
            "          single-commit: ' false '\n",
            "          branch: gh-pages\n",
            "          branch: ''\n",
            "          repository-name: ''\n",
        ):
            varied = allowed.replace("force: false\n", "force: false\n" + addition, 1)
            self.assertIn(addition.strip(), varied)
            _call_checker(
                assert_benchmark_alert_gh_pages_publish, varied, path="jamesives-allowed-variant"
            )
        snippets = {
            "benchmark_alert_bad_pages_publish": "publish_dir",
            "benchmark_alert_second_publisher": "publish_dir",
            "benchmark_alert_force_push_input": "force-push",
            "benchmark_alert_case_variant_keys": "publish_dir",
            "benchmark_alert_case_variant_action": "publish_dir",
            "benchmark_alert_wrong_step_name": "missing step named",
            "benchmark_alert_missing_destination": "destination_dir",
            "benchmark_alert_root_destination": "destination_dir",
            "benchmark_alert_other_publish_dir": "publish_dir",
            "benchmark_alert_force_expression": "force-push",
            "benchmark_alert_force_padded_true": "force-push",
            "benchmark_alert_force_lowercase_true": "force-push",
            "benchmark_alert_empty_jobs": "missing jobs",
            "benchmark_alert_jobs_scalar": "missing jobs",
            "benchmark_alert_jamesives_publisher": "folder",
            "benchmark_alert_jamesives_decoy_paths": "folder",
            "benchmark_alert_jamesives_second_step": "folder",
            "benchmark_alert_jamesives_folder_suffix": "folder",
            "benchmark_alert_jamesives_nested_folder": "folder",
            "benchmark_alert_jamesives_target_suffix": "target-folder",
            "benchmark_alert_publish_branch_main": "publish_branch",
            "benchmark_alert_external_repository": "external_repository",
            "benchmark_alert_spaced_publish_dir": "publish_dir",
            "benchmark_alert_jamesives_single_commit": "single-commit",
            "benchmark_alert_jamesives_branch_main": "branch",
            "benchmark_alert_jamesives_repository_name": "repository-name",
            "benchmark_alert_jamesives_force_true": "force",
            "benchmark_alert_jamesives_force_omitted": "force",
            "benchmark_alert_jamesives_leading_slash": "folder",
        }
        for directory, snippet in snippets.items():
            fixture = _call_checker(_read_policy_fixture, directory, "benchmark_alert.yml")
            with self.assertRaises(AssertionError) as caught:
                _call_checker(
                    assert_benchmark_alert_gh_pages_publish, fixture, path=directory
                )
            self.assertIn(snippet, str(caught.exception), directory)
        with self.assertRaises(AssertionError) as caught:
            _call_checker(
                assert_benchmark_alert_gh_pages_publish, "[]\n", path="list-root"
            )
        self.assertIn("not a mapping", str(caught.exception))
        whole_tree = """
name: Alert
on: [push]
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Deploy dashboard to GitHub Pages
        uses: peaceiris/actions-gh-pages@v4
        with:
          publish_dir: ./docs/
          destination_dir: dashboard/benchmark_data
          publish_branch: gh-pages
"""
        with self.assertRaises(AssertionError) as caught:
            _call_checker(
                assert_benchmark_alert_gh_pages_publish, whole_tree, path="whole-tree"
            )
        self.assertIn("whole tree", str(caught.exception))
        bare = whole_tree.replace("publish_dir: ./docs/\n", "publish_dir: ./docs/benchmark_data\n")
        bare = bare.replace(
            "destination_dir: dashboard/benchmark_data\n",
            "destination_dir: dashboard\n",
        )
        with self.assertRaises(AssertionError) as caught:
            _call_checker(
                assert_benchmark_alert_gh_pages_publish, bare, path="bare-dashboard"
            )
        self.assertIn("bare dashboard", str(caught.exception))
        with self.assertRaises(AssertionError) as caught:
            _call_checker(
                assert_benchmark_alert_gh_pages_publish,
                "name: n\non: [push]\njobs:\n  build:\n    runs-on: ubuntu-latest\n    steps: []\n",
                path="no-publish",
            )
        self.assertIn(PEACEIRIS_GH_PAGES, str(caught.exception))
        with self.assertRaises(AssertionError) as caught:
            _call_checker(
                assert_benchmark_alert_gh_pages_publish,
                "name: n\non: [push]\njobs:\n  build: []\n",
                path="job-list",
            )
        self.assertIn("not a mapping", str(caught.exception))

    def test_docs_no_archive_benchmark_dashboard_copy(self) -> None:
        docs = (WORKFLOWS / "docs.yml").read_text(encoding="utf-8")
        _call_checker(assert_docs_no_archive_benchmark_dashboard_copy, docs)
        dashboard = (WORKFLOWS / "benchmark-dashboard.yml").read_text(encoding="utf-8")
        dashboard_data = _workflow_document(dashboard, path="benchmark-dashboard.yml")
        seen_prepare = False
        for job_name, job in _require_jobs(
            dashboard_data, path="benchmark-dashboard.yml"
        ).items():
            if not isinstance(job, dict):
                continue
            job_cwd = _job_cwd(dashboard_data, job)
            steps = job.get("steps")
            if not isinstance(steps, list):
                continue
            for step in steps:
                if not isinstance(step, dict):
                    continue
                run_text = _step_run_text(step)
                if not isinstance(run_text, str) or not run_text.strip():
                    continue
                paths = _run_paths(run_text, _step_cwd(step, job_cwd))
                self.assertFalse(
                    _archive_copied_onto_book(
                        run_text,
                        _step_cwd(step, job_cwd),
                        allow_unmodeled=_unmodeled_allowed(
                            "benchmark-dashboard.yml",
                            job_name,
                            str(step.get("name", "")),
                            run_text,
                        ),
                    ),
                    step.get("name"),
                )
                if step.get("name") != "Prepare Dashboard Assets":
                    continue
                self.assertIn("tools/benchmark-dashboard/static-data", paths)
                self.assertIn("gh-pages/static-data", paths)
                self.assertIn("tools/benchmark-dashboard/graphs", paths)
                self.assertIn("gh-pages/graphs", paths)
                self.assertIn("target/benchmark-data/history.jsonl", paths)
                self.assertIn("gh-pages/benchmark-data", paths)
                self.assertIn(
                    "tools/benchmark-dashboard/benchmark-data/history.jsonl", paths
                )
                self.assertIn(
                    "tools/benchmark-dashboard/benchmark-data/metadata.json", paths
                )
                seen_prepare = True
        self.assertTrue(seen_prepare)
        allowlist = _unmodeled_allowlist()
        self.assertEqual(
            set(allowlist),
            {
                ("docs.yml", "build-and-deploy", "Build API documentation"),
                ("docs.yml", "build-and-deploy", "Check for broken links"),
                (
                    "benchmark-dashboard.yml",
                    "benchmark-and-deploy",
                    "Prepare Dashboard Assets",
                ),
                (
                    "benchmark-dashboard.yml",
                    "benchmark-and-deploy",
                    "Verify deployed assets",
                ),
            },
        )
        for (path, job, step), digest in sorted(allowlist.items()):
            workflow = yaml.safe_load((WORKFLOWS / path).read_text(encoding="utf-8"))
            matched = None
            for candidate in workflow["jobs"][job]["steps"]:
                if str(candidate.get("name", "")) == step:
                    matched = _step_run_text(candidate)
                    break
            self.assertIsInstance(matched, str, step)
            self.assertEqual(digest, _run_digest(matched), step)
            self.assertTrue(_unmodeled_allowed(path, job, step, matched), step)
            self.assertFalse(
                _unmodeled_allowed(path, job, step, matched + "\ntrue\n"),
                step,
            )
        stale_step = (
            "name: n\non: [push]\njobs:\n"
            "  benchmark-and-deploy:\n"
            "    runs-on: ubuntu-latest\n"
            "    steps:\n"
            "      - name: Prepare Dashboard Assets\n"
            "        run: cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard\n"
        )
        with self.assertRaises(AssertionError):
            _call_checker(
                assert_docs_no_archive_benchmark_dashboard_copy,
                stale_step,
                path="benchmark-dashboard.yml",
            )
        for replacement in ('keep_files: "true"', 'keep_files: " TRUE "'):
            kept = docs.replace("keep_files: true", replacement, 1)
            _call_checker(assert_docs_no_archive_benchmark_dashboard_copy, kept)
        for force_value in ("false", "'false'", "' false '"):
            safe_force = docs.replace(
                "keep_files: true\n",
                "keep_files: true\n          force_orphan: " + force_value + "\n",
                1,
            )
            self.assertIn("force_orphan", safe_force)
            _call_checker(assert_docs_no_archive_benchmark_dashboard_copy, safe_force)
        for directory in (
            "docs_book_path_only",
            "docs_archive_to_other",
            "docs_list_split_harmless",
            "docs_bool_run",
            "docs_dash_flag_not_a_path",
            "docs_other_destination",
            "docs_echo_both_paths",
            "docs_quoted_separator",
            "docs_pages_publish_near_miss",
            "docs_cwd_not_workspace",
            "docs_copy_near_miss",
            "docs_other_quote_delimiter",
            "docs_jamesives_book",
            "docs_pipe_cd",
            "docs_pipe_assign",
            "docs_background_cd",
            "docs_brace_only",
            "docs_command_only",
            "docs_trailing_pipe",
            "docs_single_quoted_separator",
            "docs_command_popd",
            "docs_assign_plain",
            "docs_unconditional_cd_safe",
            "docs_if_closed_assign_safe",
            "docs_reassign_unrecordable_safe",
            "docs_jamesives_alert_data_sibling",
            "docs_jamesives_target_expr",
            "docs_null_run",
            "docs_path_equals_cwd",
            "docs_trailing_slash_cwd",
            "docs_set_positional_safe",
            "docs_set_o_flag_safe",
        ):
            fixture = _call_checker(_read_policy_fixture, directory, "docs.yml")
            _call_checker(
                assert_docs_no_archive_benchmark_dashboard_copy, fixture, path=directory
            )
        book = _call_checker(
            _read_policy_fixture, "docs_jamesives_book", "docs.yml"
        )
        for addition in (
            "          branch: gh-pages\n",
            "          branch: ''\n",
            "          branch: ' gh-pages '\n",
            "          single-commit: false\n",
            "          single-commit: 'false'\n",
            "          single-commit: ' FALSE '\n",
        ):
            varied = book.replace("force: false\n", "force: false\n" + addition, 1)
            self.assertIn(addition.strip(), varied)
            _call_checker(
                assert_docs_no_archive_benchmark_dashboard_copy,
                varied,
                path="jamesives-docs-branch",
            )
        for bad_commit in ("true", "'true'", "' TRUE '"):
            varied = book.replace(
                "force: false\n",
                f"force: false\n          single-commit: {bad_commit}\n",
                1,
            )
            with self.assertRaises(AssertionError) as caught:
                _call_checker(
                    assert_docs_no_archive_benchmark_dashboard_copy,
                    varied,
                    path="jamesives-docs-single-commit",
                )
            self.assertIn("single-commit", str(caught.exception))
        for force_value in ("false", "'false'", "' FALSE '"):
            varied = book.replace("force: false\n", f"force: {force_value}\n", 1)
            self.assertIn("force:", varied)
            _call_checker(
                assert_docs_no_archive_benchmark_dashboard_copy,
                varied,
                path="jamesives-docs-force",
            )
        folded = book.replace("force: false\n", "Force: false\n", 1).replace(
            "target-folder: api\n", "Target-Folder: api\n", 1
        )
        _call_checker(
            assert_docs_no_archive_benchmark_dashboard_copy,
            folded,
            path="jamesives-docs-folded",
        )
        leading_api = book.replace("target-folder: api\n", "target-folder: /api\n", 1)
        _call_checker(
            assert_docs_no_archive_benchmark_dashboard_copy,
            leading_api,
            path="jamesives-docs-leading-api",
        )
        omitted_folder = """
name: Documentation
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Deploy to GitHub Pages
        uses: JamesIves/github-pages-deploy-action@v4
        with:
          target-folder: api
          force: false
"""
        _call_checker(
            assert_docs_no_archive_benchmark_dashboard_copy,
            omitted_folder,
            path="jamesives-omitted-folder",
        )
        omitted_target = omitted_folder.replace(
            "          target-folder: api\n",
            "          folder: docs/book\n",
        )
        with self.assertRaises(AssertionError) as caught:
            _call_checker(
                assert_docs_no_archive_benchmark_dashboard_copy,
                omitted_target,
                path="jamesives-omitted-target",
            )
        self.assertIn("worktree root", str(caught.exception))
        copy_dirs = (
            "docs_bad_benchmark_dashboard_copy",
            "docs_parent_directory_copy",
            "docs_parent_directory_copy_relative",
            "docs_cd_in_step",
            "docs_cd_under_step_cwd",
            "docs_job_default_cwd",
            "docs_workflow_default_cwd",
            "docs_job_cwd_overrides_workflow",
            "docs_step_overrides_job",
            "docs_double_slash",
            "docs_workspace_prefix",
            "docs_parent_dotdot",
            "docs_dot_slash_prefix",
            "docs_glob_destination",
            "docs_backslash_paths",
            "docs_archive_parent_star",
            "docs_archive_parent_dot",
            "docs_archive_parent_rsync",
            "docs_mv_archive_copy",
            "docs_bare_word_from_archive",
            "docs_bare_word_from_book",
            "docs_child_file_copy",
            "docs_list_run",
            "docs_defaults_without_workdir",
            "docs_blank_step_cwd",
            "docs_semicolon_copy",
            "docs_numeric_step_cwd",
            "docs_defaults_shell_only",
            "docs_quote_then_copy",
            "docs_single_quoted_paths",
            "docs_cwd_expr_workspace",
            "docs_cwd_env_workspace",
            "docs_cwd_expr_nospace",
            "docs_cwd_expr_case",
            "docs_job_cwd_expr_workspace",
            "docs_target_directory_copy",
            "docs_echo_literal_copy",
            "docs_pushd_copy",
            "docs_pushd_popd_copy",
            "docs_pushd_option",
            "docs_mv_target_directory",
            "docs_pipe_copy",
            "docs_or_copy",
            "docs_background_copy",
            "docs_bin_cp",
            "docs_command_cp",
            "docs_env_cp",
            "docs_echo_n_copy",
            "docs_target_short_copy",
            "docs_assigned_dest_copy",
            "docs_or_cd",
            "docs_or_assign",
            "docs_command_cd",
            "docs_brace_group_copy",
            "docs_brace_cd",
            "docs_or_tight",
            "docs_pipe_tight",
            "docs_and_tight",
            "docs_assign_one",
            "docs_assign_one_brace",
            "docs_if_elif_dashboard_copy",
            "docs_if_else_dashboard_copy",
            "docs_if_then_cd_copy",
            "docs_if_condition_copy",
            "docs_elif_condition_copy",
            "docs_fi_glued_copy",
            "docs_if_same_line_cd_mask",
            "docs_if_same_line_assign_mask",
            "docs_if_else_cd_mask",
            "docs_if_condition_cd_mask",
            "docs_if_multiline_assign_mask",
            "docs_if_multiline_cd_mask",
            "docs_quoted_fi_mask",
            "docs_quoted_fi_single_mask",
            "docs_cd_or_true_mask",
            "docs_cd_or_copy_mask",
            "docs_pushd_or_true_mask",
            "docs_cd_and_true_mask",
            "docs_errexit_off_cd_mask",
            "docs_line_continue_copy",
            "docs_cd_glob_copy",
            "docs_leading_redirect_copy",
            "docs_and_cd_rhs",
            "docs_or_cd_rhs",
            "docs_or_assign_rhs",
            "docs_and_assign_rhs",
            "docs_set_quoted_e",
            "docs_set_quoted_o",
            "docs_set_assign_prefix",
            "docs_set_builtin",
            "docs_set_dead_branch",
            "docs_cd_quoted_glob",
            "docs_cd_partial_quote_glob",
            "docs_shell_bash_no_errexit",
            "docs_echo_unquoted",
            "docs_echo_backtick",
            "docs_quoted_command_cp",
            "docs_two_redirects",
            "docs_absolute_cd_copy",
            "docs_builtin_cd_copy",
            "docs_cd_glob_after_copy",
            "docs_pushd_glob_after_copy",
            "docs_set_double_dash_e",
            "docs_eval_quoted_set",
            "docs_eval_quoted_cd",
            "docs_shell_script_arg",
            "docs_workspace_root_copy",
            "docs_workspace_root_cd",
            "docs_shopt_o_errexit",
            "docs_shopt_uo_errexit",
            "docs_redirect_fd_copy",
            "docs_redirect_cd_copy",
            "docs_redirect_assign_copy",
            "docs_function_copy",
            "docs_function_cd",
            "docs_function_set",
            "docs_alias_cd",
            "docs_cd_previous",
            "docs_cdpath_cd",
            "docs_trap_exit_copy",
            "docs_source_copy",
            "docs_quoted_var_cd",
            "docs_glob_var_cd",
            "docs_if_assign_archive",
            "docs_if_keeps_archive",
            "docs_extra_fi_copy",
            "docs_nested_fi_assign",
            "docs_previous_directory_state",
            "docs_oldpwd_assignment",
            "docs_function_arguments",
            "docs_eval_unquoted",
            "docs_eval_stored_word",
            "docs_eval_function",
            "docs_trap_option_end",
            "docs_trap_signal_words",
            "docs_set_positionals",
            "docs_cdpath_workspace_prefix",
            "docs_stored_directory_word",
            "docs_stored_directory_suffix",
            "docs_stored_directory_chain",
            "docs_stored_workspace_word",
            "docs_cdpath_brace_prefix",
            "docs_cdpath_mixed_prefix",
            "docs_oldpwd_parameter",
            "docs_oldpwd_workspace_prefix",
            "docs_function_argument_suffix",
            "docs_function_argument_directory",
            "docs_set_positional_suffix",
            "docs_trap_option_signals",
            "docs_eval_unquoted_stored",
            "docs_sourced_function",
            "docs_cd_glob_many",
            "docs_set_double_dash_safe",
            "docs_if_elif_dashboard_safe",
            "docs_cd_dash_root",
            "docs_oldpwd_after_cd",
            "docs_cdpath_prefix_cd",
            "docs_unmodeled_set_dashdash",
            "docs_unmodeled_backslash",
            "docs_unmodeled_alias",
            "docs_unmodeled_trap_body",
            "docs_unmodeled_glob",
            "docs_unmodeled_source_args",
            "docs_unmodeled_source_word",
            "docs_unmodeled_source_glob",
            "docs_unmodeled_eval",
            "docs_unmodeled_call_depth",
        )
        for directory in copy_dirs:
            fixture = _call_checker(_read_policy_fixture, directory, "docs.yml")
            with self.assertRaises(AssertionError) as caught:
                _call_checker(
                    assert_docs_no_archive_benchmark_dashboard_copy,
                    fixture,
                    path=directory,
                )
            self.assertIn(ARCHIVE_BENCHMARK_DASHBOARD, str(caught.exception), directory)
        for directory, snippet in (
            ("docs_dashboard_destination", "destination_dir"),
            ("docs_keep_files_false", "keep_files"),
            ("docs_force_orphan_true", "force_orphan"),
            ("docs_force_orphan_expression", "force_orphan"),
            ("docs_archive_publish_dir", "publish_dir"),
            ("docs_archive_publish_file", "publish_dir"),
            ("docs_live_dashboard_destination", "destination_dir"),
            ("docs_live_dashboard_child", "destination_dir"),
            ("docs_destination_expression", "destination_dir"),
            ("docs_destination_concat", "destination_dir"),
            ("docs_destination_prefix", "destination_dir"),
            ("docs_destination_suffix", "destination_dir"),
            ("docs_destination_between", "destination_dir"),
            ("docs_jamesives_archive_folder", "folder"),
            ("docs_jamesives_dashboard_target", "target-folder"),
            ("docs_jamesives_omitted_target", "worktree root"),
            ("docs_jamesives_root_dot", "worktree root"),
            ("docs_jamesives_root_empty", "worktree root"),
            ("docs_jamesives_root_slash", "worktree root"),
            ("docs_jamesives_root_dotdot", "worktree root"),
            ("docs_jamesives_root_blank", "worktree root"),
            ("docs_jamesives_alert_data", "benchmark_data"),
            ("docs_jamesives_alert_data_child", "benchmark_data"),
            ("docs_jamesives_alert_data_clean_false", "benchmark_data"),
            ("docs_jamesives_alert_data_expr", "benchmark_data"),
            ("docs_jamesives_alert_leading_slash", "benchmark_data"),
            ("docs_jamesives_branch_main", "branch"),
            ("docs_jamesives_force_omitted", "force"),
            ("docs_jamesives_force_true", "force"),
            ("docs_jamesives_single_commit", "single-commit"),
        ):
            fixture = _call_checker(_read_policy_fixture, directory, "docs.yml")
            with self.assertRaises(AssertionError) as caught:
                _call_checker(
                    assert_docs_no_archive_benchmark_dashboard_copy,
                    fixture,
                    path=directory,
                )
            self.assertIn(snippet, str(caught.exception), directory)
        false_keep = docs.replace("keep_files: true", "keep_files: false", 1)
        with self.assertRaises(AssertionError) as caught:
            _call_checker(assert_docs_no_archive_benchmark_dashboard_copy, false_keep)
        self.assertIn("keep_files", str(caught.exception))
        string_false = docs.replace("keep_files: true", 'keep_files: "false"', 1)
        with self.assertRaises(AssertionError) as caught:
            _call_checker(assert_docs_no_archive_benchmark_dashboard_copy, string_false)
        self.assertIn("keep_files", str(caught.exception))
        listed_with = """
name: Documentation
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    steps:
      - name: Deploy to GitHub Pages
        uses: peaceiris/actions-gh-pages@v4
        with: []
"""
        with self.assertRaises(AssertionError) as caught:
            _call_checker(
                assert_docs_no_archive_benchmark_dashboard_copy,
                listed_with,
                path="with-list",
            )
        self.assertIn("missing with", str(caught.exception))
        with self.assertRaises(AssertionError) as caught:
            _call_checker(
                assert_docs_no_archive_benchmark_dashboard_copy,
                "name: n\non: [push]\njobs:\n  build: []\n",
                path="job-list",
            )
        self.assertIn("not a mapping", str(caught.exception))
        with self.assertRaises(AssertionError) as caught:
            _call_checker(
                assert_docs_no_archive_benchmark_dashboard_copy,
                "name: n\non: [push]\njobs:\n  build:\n    runs-on: ubuntu-latest\n",
                path="no-steps",
            )
        self.assertIn("missing steps", str(caught.exception))

    def _assert_pages_form(self, directory: str) -> None:
        """The form writes under bash -e, and the checker records that copy."""
        text = _read_policy_fixture(directory, "docs.yml")
        data = yaml.safe_load(text)
        step = data["jobs"]["build-and-deploy"]["steps"][0]
        script = step["run"]
        cwd = _normalize_cwd(step.get("working-directory"))
        self.assertIs(_archive_copied_onto_book(script, cwd), True, directory)
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            archive = root / "docs" / "archive" / "benchmark_dashboard"
            archive.mkdir(parents=True)
            (archive / "index.html").write_text("archive-marker\n", encoding="utf-8")
            (root / "docs" / "book" / "dashboard").mkdir(parents=True)
            fixture = ROOT / "scripts" / "ci" / "testdata" / directory
            for path in fixture.rglob("*"):
                if not path.is_file() or path.name == "docs.yml":
                    continue
                dest = root / path.relative_to(ROOT)
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(path.read_bytes())
            env = os.environ.copy()
            env["GITHUB_WORKSPACE"] = str(root)
            env.pop("CDPATH", None)
            env.pop("OLDPWD", None)
            proc = subprocess.run(
                ["bash", "-e", "-c", script],
                cwd=root / cwd if cwd else root,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            target = (
                root / "docs" / "book" / "dashboard" / "benchmark_dashboard" / "index.html"
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(
                target.read_text(encoding="utf-8"), "archive-marker\n", directory
            )

    def test_previous_directory_state_writes(self) -> None:
        self._assert_pages_form("docs_previous_directory_state")

    def test_oldpwd_assignment_writes(self) -> None:
        self._assert_pages_form("docs_oldpwd_assignment")

    def test_function_arguments_write(self) -> None:
        self._assert_pages_form("docs_function_arguments")

    def test_eval_unquoted_words_write(self) -> None:
        self._assert_pages_form("docs_eval_unquoted")

    def test_eval_stored_word_writes(self) -> None:
        self._assert_pages_form("docs_eval_stored_word")

    def test_eval_function_definition_writes(self) -> None:
        self._assert_pages_form("docs_eval_function")

    def test_trap_option_end_writes(self) -> None:
        self._assert_pages_form("docs_trap_option_end")

    def test_trap_signal_words_write(self) -> None:
        self._assert_pages_form("docs_trap_signal_words")

    def test_set_positionals_write(self) -> None:
        self._assert_pages_form("docs_set_positionals")

    def test_cdpath_workspace_prefix_writes(self) -> None:
        self._assert_pages_form("docs_cdpath_workspace_prefix")

    def test_stored_directory_word_writes(self) -> None:
        self._assert_pages_form("docs_stored_directory_word")

    def test_directory_parameter_forms_write(self) -> None:
        for directory in (
            "docs_stored_directory_suffix",
            "docs_stored_directory_chain",
            "docs_stored_workspace_word",
            "docs_cdpath_brace_prefix",
            "docs_cdpath_mixed_prefix",
            "docs_oldpwd_parameter",
            "docs_oldpwd_workspace_prefix",
            "docs_function_argument_suffix",
            "docs_function_argument_directory",
            "docs_set_positional_suffix",
            "docs_trap_option_signals",
            "docs_eval_unquoted_stored",
            "docs_sourced_function",
            "docs_cd_dash_root",
            "docs_oldpwd_after_cd",
            "docs_cdpath_prefix_cd",
            "docs_unmodeled_set_dashdash",
            "docs_unmodeled_backslash",
            "docs_unmodeled_alias",
            "docs_unmodeled_trap_body",
            "docs_unmodeled_glob",
            "docs_unmodeled_source_args",
            "docs_unmodeled_source_word",
            "docs_unmodeled_source_glob",
            "docs_unmodeled_eval",
            "docs_unmodeled_call_depth",
        ):
            with self.subTest(directory=directory):
                self._assert_pages_form(directory)

    def _assert_bash_copy(
        self, script: str, *, writes: bool, allow_unmodeled: bool = False
    ) -> None:
        """Checker verdict for one run, and whether bash -e writes the book."""
        self.assertIs(
            _archive_copied_onto_book(script, "", allow_unmodeled=allow_unmodeled),
            writes,
            script,
        )
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            archive = root / "docs" / "archive" / "benchmark_dashboard"
            archive.mkdir(parents=True)
            (archive / "index.html").write_text("archive-marker\n", encoding="utf-8")
            (root / "docs" / "book" / "dashboard").mkdir(parents=True)
            for rel in (
                "scripts/ci/testdata/docs_source_copy/payload.sh",
                "scripts/ci/testdata/docs_unmodeled_source_args/payload.sh",
                "scripts/ci/testdata/docs_unmodeled_source_glob/payload.sh",
            ):
                dest = root / rel
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes((ROOT / rel).read_bytes())
            env = os.environ.copy()
            env["GITHUB_WORKSPACE"] = str(root)
            env.pop("CDPATH", None)
            env.pop("OLDPWD", None)
            proc = subprocess.run(
                ["bash", "--noprofile", "--norc", "-e", "-c", script],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            target = (
                root / "docs" / "book" / "dashboard" / "benchmark_dashboard" / "index.html"
            )
            if writes:
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertEqual(target.read_text(encoding="utf-8"), "archive-marker\n")
            else:
                self.assertFalse(target.exists(), proc.stdout)

    def test_parsed_command_words_match_bash(self) -> None:
        """Each rejected command-word class writes under bash -e and is rejected."""
        copy = (
            "cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard"
        )
        payload = "scripts/ci/testdata/docs_source_copy/payload.sh"
        args = "scripts/ci/testdata/docs_unmodeled_source_args/payload.sh"
        archive = "docs/archive/benchmark_dashboard"
        book = "docs/book/dashboard/benchmark_dashboard"
        alias_lines = [
            "shopt -s expand_aliases",
            "\"alias\" a10='" + copy + "'",
        ]
        alias_lines.extend(
            f'"alias" a{index}=a{index + 1}' for index in range(9, -1, -1)
        )
        alias_lines.append("a0")
        alias_chain = "\n".join(alias_lines)
        scripts = (
            f"$'cp' -r docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard",
            f"c$'p' -r docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard",
            "ev$''al '" + copy + "'",
            "E=cp\n$E -r docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard",
            "S=source\n$S " + payload,
            "$'source' " + payload,
            "$'.' " + payload,
            "\"source\" " + payload,
            "\".\" " + payload,
            "if true; then . " + payload + "; fi",
            "{ . " + payload + "; }",
            "command . " + payload,
            "builtin . " + payload,
            "for x in 1; do\n" + copy + "\ndone",
            "cp -r docs/archive/benchmark_dash{b..b}oard docs/book/dashboard/benchmark_dashboard",
            "exec " + copy,
            "env " + copy,
            "( " + copy + " )",
            "cd -P docs/archive\ncp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            "cd -- docs/archive\ncp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            "command -p " + copy,
            "builtin set ''-- docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard\n"
            'cp -r "$1" "$2"',
            "printf -v cmd '%s' '" + copy + "'\n$cmd",
            "read -r src dst <<EOF\n"
            "docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard\n"
            "EOF\n"
            'cp -r "$src" "$dst"',
            "dest=docs/book/dashboard/benchmark_dashboard\n"
            "declare -n ref=dest\n"
            "cp -r docs/archive/benchmark_dashboard \"$ref\"",
            "mapfile -t src <<'EOF'\n"
            "docs/archive/benchmark_dashboard\n"
            "EOF\n"
            'cd "$src"\n'
            'cp -r . "$GITHUB_WORKSPACE/docs/book/dashboard/benchmark_dashboard"',
            "IFS=,\n"
            "pair=docs/archive/benchmark_dashboard,docs/book/dashboard/\n"
            "cp -r $pair",
            "bash <(printf '%s\n' '" + copy + "')",
            "bash -c \"$(cat <<< '" + copy + "')\"",
            "cd docs/book\nOLDPWD=\ncd -\ncp -r ../archive/benchmark_dashboard dashboard/benchmark_dashboard",
            "\"eval\" '" + copy + "'",
            "e''val '" + copy + "'",
            "$'eval' '" + copy + "'",
            "E=eval\n$E '" + copy + "'",
            "S=set\n$S -- docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard\n"
            'cp -r "$1" "$2"',
            "$'set' -- docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard\n"
            'cp -r "$1" "$2"',
            "B='" + copy + "'\n$'trap' \"$B\" EXIT\ntrue",
            "B='" + copy + "'\nt''rap \"$B\" EXIT\ntrue",
            'CMD="publish() { cp -r \\"\\$1\\" \\"\\$2\\"; }; publish '
            'docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard"\n'
            '"eval" "$CMD"',
            'CMD="publish() { cp -r \\"\\$1\\" \\"\\$2\\"; }; publish '
            'docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard"\n'
            'e\'\'val "$CMD"',
            '"." ' + args + " " + archive + " " + book,
            '"source" ' + args + " " + archive + " " + book,
            "if true; then . " + args + " " + archive + " " + book + "; fi",
            "{ . " + args + " " + archive + " " + book + "; }",
            "command . " + args + " " + archive + " " + book,
            "builtin . " + args + " " + archive + " " + book,
            "command -- set ''-- " + archive + " " + book + '\ncp -r "$1" "$2"',
            alias_chain,
        )
        for script in scripts:
            with self.subTest(script=script.split("\n", 1)[0]):
                self._assert_bash_copy(script, writes=True)
        self._assert_bash_copy(
            "cd '$GITHUB_WORKSPACE/docs/archive'\n"
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            writes=False,
        )

    def test_modeled_operands_match_bash(self) -> None:
        """Quoted operands, appends, and the new shell classes write under bash -e."""
        archive = "docs/archive/benchmark_dashboard"
        book = "docs/book/dashboard/benchmark_dashboard"
        copy = f"cp -r {archive} {book}"
        scripts = (
            f"cp -r $'{archive}' $'{book}'",
            f"mv $'{archive}' $'{book}'",
            "cp -r docs/archive/benchmark_$''dashboard docs/book/dash$''board/benchmark_dashboard",
            'cp -r docs/archive/benchmark_$""dashboard docs/book/dashboard/benchmark_dashboard',
            'cp -r $"docs/archive/benchmark_dashboard" $"docs/book/dashboard/benchmark_dashboard"',
            f"cd $'docs/archive'\ncp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            f"pushd $'docs/archive'\ncp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            "cd docs/book\nOLDPWD=$'../archive'\ncd -\ncp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            f"A=$'{archive}'\nB=$'{book}'\ncp -r \"$A\" \"$B\"",
            "publish() { cp -r \"$1\" \"$2\"; }\n"
            f"publish $'{archive}' $'{book}'",
            f"cp -r $'docs/archive/'benchmark_dashboard $'docs/book/dashboard/'benchmark_dashboard",
            r"cp -r $'docs/archive/benchmark_d\x61shboard' $'docs/book/d\x61shboard/benchmark_dashboard'",
            r"cp -r $'docs/archive/\u0062enchmark_dashboard' $'docs/book/dashboard/\u0062enchmark_dashboard'",
            r"cp -r $'docs/archive/\U00000062enchmark_dashboard' $'docs/book/dashboard/benchmark_dashboard'",
            r"cp -r $'docs/archive/benchmark_d\141shboard' $'docs/book/d\141shboard/benchmark_dashboard'",
            "IFS+=,\n"
            f"pair={archive},{book}\n"
            "cp -r $pair",
            "A=\n"
            f"A+={archive}\n"
            f'cp -r "$A" {book}',
            "for src in docs/archive/benchmark_dashboard; do\n"
            'cp -r "$src" docs/book/dashboard/benchmark_dashboard\n'
            "done",
            "for dir in docs/archive; do\n"
            'cd "$dir"\n'
            "done\n"
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            "case keep in\n"
            f"keep) {copy} ;;\n"
            "esac",
            "f() (\n"
            f"  {copy}\n"
            ")\n"
            "f",
            f"coproc {copy}\nwait",
            "getopts a: opt -a docs/archive/benchmark_dashboard\n"
            f'cp -r "$OPTARG" {book}',
            "f() {\n"
            '  getopts a: opt -a "$1"\n'
            '  cp -r "$OPTARG" "$2"\n'
            "}\n"
            f"f {archive} {book}",
            "HOME=docs/archive\n"
            "cd ~\n"
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            "HOME=docs\n"
            "cp -r ~/archive/benchmark_dashboard ~/book/dashboard/benchmark_dashboard",
            "cd docs/archive\n"
            "cd ../book\n"
            "cd ~-\n"
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            "cd docs/archive\n"
            "cp -r ~+/benchmark_dashboard ~+/../book/dashboard/benchmark_dashboard",
            "HOME=docs/archive\n"
            "cd\n"
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            "cd docs/archive\n"
            "pushd ../book\n"
            "pushd +1\n"
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
        )
        for script in scripts:
            with self.subTest(script=script.split("\n", 1)[0]):
                self._assert_bash_copy(script, writes=True)

    def _assert_modeled_bash(self, script: str, *, writes: bool) -> None:
        """The run is modeled, and the checker agrees with bash -e."""
        self.assertEqual(_unmodeled_constructs(script), (), script)
        self._assert_bash_copy(script, writes=writes)

    def test_unquoted_field_split_matches_bash(self) -> None:
        """An unquoted stored value splits on space, tab, and newline."""
        archive = "docs/archive/benchmark_dashboard"
        book = "docs/book/dashboard/benchmark_dashboard"
        scripts = (
            f"A={archive}\nA+=$' {book}'\ncp -r $A",
            f'pair="{archive} {book}"\ncp -r $pair',
            f"pair=$'{archive}\\t{book}'\ncp -r $pair",
            f"pair=$'{archive}\\n{book}'\ncp -r $pair",
            'publish() { cp -r "$1" "$2"; }\n'
            f'pair="{archive} {book}"\npublish $pair',
        )
        for script in scripts:
            with self.subTest(script=script.split("\n", 1)[0]):
                self._assert_modeled_bash(script, writes=True)

    def test_tilde_expands_when_assigned_matches_bash(self) -> None:
        """An unquoted tilde expands when it is stored, not at a later use."""
        book = "docs/book/dashboard/benchmark_dashboard"
        scripts = (
            "HOME=docs\n"
            "A=~/archive/benchmark_dashboard\n"
            "HOME=/nope\n"
            f'cp -r "$A" {book}',
            "HOME=docs\n"
            "A=~/archive\n"
            "HOME=/nope\n"
            'cd "$A"\n'
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            "cd docs/archive\n"
            "A=~+/benchmark_dashboard\n"
            "cd ..\n"
            f'cp -r "$A" book/dashboard/benchmark_dashboard',
            "cd docs/archive\n"
            "cd ../book\n"
            "A=~-\n"
            "cd dashboard\n"
            'cd "$A"\n'
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
        )
        for script in scripts:
            with self.subTest(script=script.split("\n", 1)[0]):
                self._assert_modeled_bash(script, writes=True)

    def test_quoted_tilde_stays_literal_matches_bash(self) -> None:
        """A quoted tilde, including one stored and used later, stays literal."""
        book = "docs/book/dashboard/benchmark_dashboard"
        scripts = (
            "HOME=docs\n"
            f"cp -r '~/archive/benchmark_dashboard' {book}",
            "HOME=docs\n"
            f'cp -r "~/archive/benchmark_dashboard" {book}',
            "HOME=docs\n"
            "A='~/archive/benchmark_dashboard'\n"
            f"cp -r $A {book}",
            "HOME=docs\n"
            'A="~/archive/benchmark_dashboard"\n'
            f"cp -r $A {book}",
        )
        for script in scripts:
            with self.subTest(script=script.split("\n", 1)[0]):
                self._assert_modeled_bash(script, writes=False)

    def test_locale_quote_keeps_backslash_matches_bash(self) -> None:
        """A locale quote keeps a backslash that bash keeps."""
        self._assert_modeled_bash(
            r'cp -r $"docs/archive/benchmark_d\ashboard" '
            r'$"docs/book/d\ashboard/benchmark_dashboard"',
            writes=False,
        )

    def test_set_positionals_match_bash(self) -> None:
        """set stores operands that do not start with - or +."""
        archive = "docs/archive/benchmark_dashboard"
        book = "docs/book/dashboard/benchmark_dashboard"
        scripts = (
            f"set {archive} {book}\ncp -r \"$1\" \"$2\"",
            f"set -e {archive} {book}\ncp -r \"$1\" \"$2\"",
            f"set +e {archive} {book}\ncp -r \"$1\" \"$2\"",
            f"builtin set {archive} {book}\ncp -r \"$1\" \"$2\"",
            f"set $'{archive}' $'{book}'\ncp -r \"$1\" \"$2\"",
        )
        for script in scripts:
            with self.subTest(script=script.split("\n", 1)[0]):
                self._assert_modeled_bash(script, writes=True)

    def test_pathname_expansion_matches_bash(self) -> None:
        """An unquoted stored pattern pathname-expands. A quoted one does not."""
        dest = "docs/book/dashboard/"
        patterns = (
            "docs/archive/benchmark_dashboar?",
            "docs/archive/benchmark_dashboar[d]",
            "docs/archive/b*",
        )
        for pattern in patterns:
            script = f"A='{pattern}'\ncp -r $A {dest}"
            with self.subTest(script=pattern):
                self._assert_modeled_bash(script, writes=True)
        self._assert_modeled_bash(
            "A=$'docs/archive/benchmark_dashboar?'\ncp -r $A " + dest,
            writes=True,
        )
        self._assert_modeled_bash(
            'publish() { cp -r "$1" docs/book/dashboard/; }\n'
            "A='docs/archive/benchmark_dashboar?'\n"
            "publish $A",
            writes=True,
        )
        self._assert_modeled_bash(
            "A='docs/archive/benchmark_dashboar?'\n"
            'cp -r "$A" docs/book/dashboard/',
            writes=False,
        )

    def test_echo_assignment_matches_bash(self) -> None:
        """echo of one literal path is reduced in an assignment."""
        archive = "docs/archive/benchmark_dashboard"
        book = "docs/book/dashboard/benchmark_dashboard"
        scripts = (
            f"A=$(echo {archive})\nB=$(echo {book})\ncp -r \"$A\" \"$B\"",
            f"A=$(echo -n {archive})\nB=$(echo -n {book})\ncp -r \"$A\" \"$B\"",
            f"A=`echo {archive}`\nB=`echo {book}`\ncp -r \"$A\" \"$B\"",
            "A=$(echo docs/archive)\n"
            'cd "$A"\n'
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
        )
        for script in scripts:
            with self.subTest(script=script.split("\n", 1)[0]):
                self._assert_modeled_bash(script, writes=True)

    def test_partial_tilde_matches_bash(self) -> None:
        """A ``~/`` prefix expands when the slash is unquoted, including a function argument. ``~"/path"`` does not."""
        self._assert_modeled_bash(
            'HOME=docs\n'
            'A=~/"archive/benchmark_dashboard"\n'
            f'B=~/"book/dashboard/benchmark_dashboard"\n'
            'cp -r "$A" "$B"',
            writes=True,
        )
        self._assert_modeled_bash(
            'HOME=docs\n'
            'A=~"/archive/benchmark_dashboard"\n'
            f'B=~"/book/dashboard/benchmark_dashboard"\n'
            'cp -r "$A" "$B"',
            writes=False,
        )
        self._assert_modeled_bash(
            'publish() { cp -r "$1" docs/book/dashboard/benchmark_dashboard; }\n'
            'HOME=docs\n'
            'publish ~/"archive/benchmark_dashboard"',
            writes=True,
        )

    def test_clustered_set_matches_bash(self) -> None:
        """A clustered ``o`` consumes the option name. Later ``set`` keeps operands."""
        archive = "docs/archive/benchmark_dashboard"
        book = "docs/book/dashboard/benchmark_dashboard"
        self._assert_modeled_bash(
            f"set -euo pipefail {archive} {book}\ncp -r \"$1\" \"$2\"",
            writes=True,
        )
        self._assert_modeled_bash(
            f"set -eo pipefail {archive} {book}\ncp -r \"$1\" \"$2\"",
            writes=True,
        )
        self._assert_modeled_bash(
            f"set {archive} {book}\nset -euo pipefail\ncp -r \"$1\" \"$2\"",
            writes=True,
        )

    def test_set_operand_expansion_matches_bash(self) -> None:
        """Unquoted ``set`` operands split, glob, and tilde-expand. Quoted ones do not."""
        archive = "docs/archive/benchmark_dashboard"
        book = "docs/book/dashboard/benchmark_dashboard"
        self._assert_modeled_bash(
            f"A='{archive} {book}'\nset $A\ncp -r \"$1\" \"$2\"",
            writes=True,
        )
        self._assert_modeled_bash(
            f"A='{archive} {book}'\nset \"$A\"\ncp -r \"$1\" \"$2\"",
            writes=False,
        )
        self._assert_modeled_bash(
            "A='docs/archive/benchmark_dashboar?'\n"
            f"set $A {book}\n"
            'cp -r "$1" "$2"',
            writes=True,
        )
        self._assert_modeled_bash(
            "HOME=docs\n"
            "set ~/archive/benchmark_dashboard ~/book/dashboard/benchmark_dashboard\n"
            'cp -r "$1" "$2"',
            writes=True,
        )

    def test_shift_matches_bash(self) -> None:
        """``shift`` drops positional parameters before a later copy."""
        archive = "docs/archive/benchmark_dashboard"
        book = "docs/book/dashboard/benchmark_dashboard"
        self._assert_modeled_bash(
            f"set extra {archive} {book}\nshift\ncp -r \"$1\" \"$2\"",
            writes=True,
        )
        self._assert_modeled_bash(
            f"set {archive} {book}\nshift\ncp -r \"$1\" \"$2\"",
            writes=False,
        )

    def test_posix_class_and_cwd_glob_match_bash(self) -> None:
        """POSIX classes and a glob after ``cd`` expand from the working directory."""
        self._assert_modeled_bash(
            "A='docs/archive/benchmark_[[:alpha:]]ashboard'\n"
            "cp -r $A docs/book/dashboard/",
            writes=True,
        )
        self._assert_modeled_bash(
            "cd docs\n"
            "A='archive/benchmark_dashboar?'\n"
            "cp -r $A book/dashboard/",
            writes=True,
        )

    def test_extglob_nocase_and_noglob_match_bash(self) -> None:
        """``extglob`` and ``nocaseglob`` expand. ``noglob`` leaves the pattern literal."""
        self._assert_modeled_bash(
            "shopt -s extglob\n"
            "A='docs/archive/benchmark_dashboar@(d)'\n"
            "cp -r $A docs/book/dashboard/",
            writes=True,
        )
        self._assert_modeled_bash(
            "shopt -s nocaseglob\n"
            "A='docs/archive/Benchmark_dashboar?'\n"
            "cp -r $A docs/book/dashboard/",
            writes=True,
        )
        self._assert_modeled_bash(
            "set -f\n"
            "A='docs/archive/benchmark_dashboar?'\n"
            "cp -r $A docs/book/dashboard/",
            writes=False,
        )
        self._assert_modeled_bash(
            "set -o noglob\n"
            "A='docs/archive/benchmark_dashboar?'\n"
            "cp -r $A docs/book/dashboard/",
            writes=False,
        )

    def test_echo_and_printf_literals_match_bash(self) -> None:
        """Multi-word echo, echo -e, and printf %s reduce to the literal text."""
        archive = "docs/archive/benchmark_dashboard"
        book = "docs/book/dashboard/benchmark_dashboard"
        self._assert_modeled_bash(
            f"A=$(echo {archive} {book})\ncp -r $A",
            writes=True,
        )
        self._assert_modeled_bash(
            f'A=$(echo "{archive}" "{book}")\ncp -r $A',
            writes=True,
        )
        self._assert_modeled_bash(
            f"A=$(echo -e {archive})\nB=$(echo -e {book})\ncp -r \"$A\" \"$B\"",
            writes=True,
        )
        self._assert_modeled_bash(
            f"A=$(printf %s {archive})\nB=$(printf '%s' {book})\ncp -r \"$A\" \"$B\"",
            writes=True,
        )

    def test_copy_false_positives_match_bash(self) -> None:
        """Ancestor globs, absolute globs, and a missing third operand do not write."""
        self._assert_modeled_bash(
            "A='docs/arch*'\ncp -r $A docs/book/dashboard/",
            writes=False,
        )
        self._assert_modeled_bash(
            "A='/docs/archive/benchmark_dashboar?'\ncp -r $A docs/book/dashboard/",
            writes=False,
        )
        archive = "docs/archive/benchmark_dashboard"
        book = "docs/book/dashboard/benchmark_dashboard"
        self._assert_modeled_bash(
            f"A='{archive} {book} extra'\ncp -r $A",
            writes=False,
        )
        self._assert_modeled_bash(
            "cp -r docs/archive/. docs/book/dashboard/",
            writes=True,
        )

    def test_cd_backslash_and_quoted_tilde_match_bash(self) -> None:
        """``cd`` keeps a backslash. A quoted tilde stays literal. ``cd ~/"archive"`` expands."""
        self._assert_modeled_bash(
            "cd $'docs\\\\archive'\n"
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            writes=False,
        )
        self._assert_modeled_bash(
            'HOME=docs\ncd "~/archive"\n'
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            writes=False,
        )
        self._assert_modeled_bash(
            "HOME=docs\ncd ~/archive\n"
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            writes=True,
        )
        self._assert_modeled_bash(
            'HOME=docs\ncd ~/"archive"\n'
            "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
            writes=True,
        )

    def test_quoted_function_argument_stays_literal(self) -> None:
        """A quoted function argument is not pathname-expanded."""
        self._assert_modeled_bash(
            'publish() { cp -r "$1" docs/book/dashboard/; }\n'
            "A='docs/archive/benchmark_dashboar?'\n"
            'publish "$A"',
            writes=False,
        )

    def test_locale_escaped_dollar_stays_literal(self) -> None:
        """``\\$`` inside a locale quote is not expanded again."""
        self._assert_modeled_bash(
            'cp -r $"\\$GITHUB_WORKSPACE/docs/archive/benchmark_dashboard" '
            "docs/book/dashboard/benchmark_dashboard",
            writes=False,
        )

    def test_ansi_c_and_trailing_whitespace_match_bash(self) -> None:
        """A kept backslash or a quoted trailing space or tab is not the archive path."""
        book = "docs/book/dashboard/benchmark_dashboard"
        scripts = (
            "cp -r $'docs/archive\\\\benchmark_dashboard' " + book,
            f'cp -r "docs/archive/benchmark_dashboard " {book}',
            "cp -r $'docs/archive/benchmark_dashboard\\t' " + book,
        )
        for script in scripts:
            with self.subTest(script=script.split("\n", 1)[0]):
                self._assert_modeled_bash(script, writes=False)

    def test_shell_decoder_and_set_operands(self) -> None:
        """Pin locale-quote escapes, shell paths, and set operands."""
        self.assertEqual(_decode_double_quoted(r"a\$b"), "a\\$b")
        self.assertEqual(_decode_double_quoted(r"a\`b"), "a\\`b")
        self.assertEqual(_decode_double_quoted('a\\"b'), 'a"b')
        self.assertEqual(_decode_double_quoted(r"a\\b"), "a\\b")
        self.assertEqual(_decode_double_quoted("a\\\nb"), "ab")
        self.assertEqual(_decode_double_quoted(r"a\nb"), "a\\nb")
        self.assertEqual(_decode_double_quoted("a\\"), "a\\")
        self.assertEqual(_decode_double_quoted(""), "")
        self.assertEqual(
            _resolve_shell_operand("docs/archive/benchmark_dashboard ", ""),
            "docs/archive/benchmark_dashboard ",
        )
        self.assertEqual(
            _resolve_shell_operand("docs/archive\\benchmark_dashboard", ""),
            "docs/archive\\benchmark_dashboard",
        )
        self.assertEqual(_resolve_shell_operand("docs/book/*", ""), "docs/book")
        self.assertEqual(_posix_shell_norm("docs/../archive/./x"), "archive/x")
        self.assertEqual(_split_ifs_fields(""), [])
        self.assertEqual(_split_ifs_fields("a  b\tc\nd"), ["a", "b", "c", "d"])
        self.assertEqual(
            _pathname_expand_field("docs/archive/benchmark_dashboar?", ""),
            [("docs/archive/benchmark_dashboard", True)],
        )
        self.assertEqual(
            _pathname_expand_field("docs/no-such-pattern-xyz?", ""),
            [("docs/no-such-pattern-xyz?", False)],
        )
        self.assertEqual(_pathname_expand_field("docs/book/*", ""), [("docs/book/*", False)])
        self.assertEqual(_positional_words(["set", "a", "b"]), ["a", "b"])
        self.assertEqual(_positional_words(["set", "-e", "a", "b"]), ["a", "b"])
        self.assertEqual(
            _positional_words(["set", "-euo", "pipefail", "a", "b"]), ["a", "b"]
        )
        self.assertEqual(_positional_words(["set", "+e", "a"]), ["a"])
        self.assertEqual(_positional_words(["set", "-o", "errexit", "a"]), ["a"])
        self.assertEqual(_positional_words(["set", "+o", "nounset", "a"]), ["a"])
        self.assertIsNone(_positional_words(["set", "-e"]))
        self.assertEqual(_positional_words(["set", "--"]), [])
        self.assertEqual(_positional_words(["set", "--", "-e"]), ["-e"])
        self.assertEqual(_positional_words(["builtin", "set", "a"]), ["a"])
        self.assertEqual(_positional_words(["set", "-e", "--", "a"]), ["a"])
        self.assertEqual(_positional_words(["set", "-o", "-e", "a"]), ["a"])
        self.assertEqual(_positional_words(["FOO=1", "set", "a"]), ["a"])
        self.assertIsNone(_positional_words(["notset"]))

    def test_source_word_rejects_unreadable_script(self) -> None:
        """A sourced copy the interpreter cannot read is still rejected."""
        copy = (
            "cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard"
        )
        for opener in (".", "source"):
            script = (
                "mkdir -p hidden\n"
                f"echo {copy} > hidden/payload.sh\n"
                f"{opener} hidden/payload.sh\n"
            )
            with self.subTest(opener=opener):
                self._assert_bash_copy(script, writes=True)

    def test_errexit_default_stops_after_failed_cd(self) -> None:
        """The default errexit stops the copy after a missing directory."""
        self._assert_bash_copy(
            "cd missing-dir\n"
            "cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard",
            writes=False,
        )

    def test_allowlisted_eval_and_trap_expand_parameters(self) -> None:
        """An exempt step still records eval and trap copies taken from parameters."""
        copy = (
            "cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard"
        )
        eval_script = (
            "CMD='publish() { cp -r \"$1\" \"$2\"; }; publish "
            "docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard'\n"
            'eval "$CMD"\n'
        )
        trap_script = f"B='{copy}'\n" 'trap "$B" EXIT\n' "true\n"
        for script in (eval_script, trap_script, f"eval '{copy}'", f"trap '{copy}' EXIT\ntrue"):
            with self.subTest(script=script.split("\n", 1)[0]):
                self._assert_bash_copy(script, writes=True, allow_unmodeled=True)
                self._assert_bash_copy(script, writes=True, allow_unmodeled=False)

    def test_scan_loops_terminate(self) -> None:
        holder: dict[str, object] = {}

        def run() -> None:
            holder["short"] = _strip_trailing_redirects(["cp", "a"], [False], [None])
            holder["long"] = _strip_trailing_redirects(
                ["cp", "a"],
                [False, False, False, False],
                [None, None, None, None],
            )
            holder["expr"] = _reduce_literal_expressions("${{ 'lit' }}")
            holder["fn"] = _extract_functions("publish() { cp a b; }\npublish")

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(2.0)
        self.assertFalse(worker.is_alive())
        short_words, short_quoted, short_globs, short_tilde = holder["short"]
        self.assertEqual(len(short_quoted), len(short_words))
        self.assertEqual(len(short_globs), len(short_words))
        self.assertEqual(len(short_tilde), len(short_words))
        long_words, long_quoted, _long_globs, _long_tilde = holder["long"]
        self.assertEqual(long_words, ["cp", "a"])
        self.assertEqual(len(long_quoted), 4)
        self.assertEqual(holder["expr"], "lit")
        _text, functions = holder["fn"]
        self.assertIn("publish", functions)

    def test_parameter_expansion_and_option_prefixes(self) -> None:
        """Pin expansion, option prefixes, and trap or source words the suite reads."""
        self.assertEqual(_expand_parameters("$(echo a)", {}, ()), "$(echo a)")
        self.assertEqual(_expand_parameters("`echo a`", {}, ()), "`echo a`")
        self.assertEqual(
            _expand_parameters("$(echo $B)", {"B": "docs"}, ()), "$(echo $B)"
        )
        self.assertEqual(
            _expand_parameters("`echo $B`", {"B": "docs"}, ()), "`echo $B`"
        )
        self.assertEqual(_expand_parameters("$10", {}, ("docs",)), "docs0")
        self.assertEqual(
            _expand_parameters("${10}", {}, tuple(f"p{n}" for n in range(1, 11))),
            "p10",
        )
        self.assertEqual(
            _expand_parameters("$A/archive", {"A": "docs"}, ()), "docs/archive"
        )
        self.assertEqual(
            _expand_parameters("${A}x", {"A": "docs"}, ()), "docsx"
        )
        self.assertEqual(
            _expand_parameters("$A", {"A": "$B", "B": "docs"}, ()), "docs"
        )
        self.assertEqual(
            _expand_parameters("${A}", {"A": "${B}", "B": "docs"}, ()), "docs"
        )
        self.assertEqual(
            _expand_parameters("$1", {}, ("$2", "docs")), "docs"
        )
        self.assertEqual(
            _expand_parameters("$A", {"A": "x"}, (), 8), "x"
        )
        self.assertEqual(
            _expand_parameters("$A", {"A": "x"}, (), 9), "$A"
        )
        self.assertIsNone(_lookup_parameter("0", {}, ("a",)))
        self.assertEqual(_lookup_parameter("2", {}, ("a",)), None)
        self.assertEqual(_lookup_parameter("GITHUB_WORKSPACE", {}, ()), "")
        self.assertEqual(
            _lookup_parameter("GITHUB_WORKSPACE", {"GITHUB_WORKSPACE": "kept"}, ()),
            "kept",
        )
        self.assertEqual(
            _expand_parameters("$GITHUB_WORKSPACE/docs", {}, ()), "/docs"
        )
        self.assertEqual(
            _expand_assignment_value("missing:$GITHUB_WORKSPACE/docs", {}, ()),
            "missing:/docs",
        )
        self.assertIsNone(_match_function("xpublish() { }", 1))
        self.assertEqual(
            _matching_brace('{a"\\"}"b}', 0),
            len('{a"\\"}"b}') - 1,
        )
        copy = (
            "cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard"
        )
        self.assertIs(
            _archive_copied_onto_book("source scripts/ci/testdata/docs_source_copy/payload.sh", ""),
            True,
        )
        self.assertIs(
            _archive_copied_onto_book("command set +e\ncd nope\n" + copy, ""),
            True,
        )
        self.assertIs(
            _archive_copied_onto_book("builtin set +e\ncd nope\n" + copy, ""),
            True,
        )
        self.assertIs(
            _archive_copied_onto_book("eval set +e\ncd nope\n" + copy, ""),
            True,
        )
        self.assertIs(_archive_copied_onto_book("trap '" + copy + "'\ntrue", ""), True)
        self.assertIs(
            _archive_copied_onto_book("cd $GITHUB_WORKSPACE/docs/archive\n" + "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard", ""),
            True,
        )
        states = _shell_states("set -- one two\ntrue", "")
        self.assertEqual(states[0].positionals, ("one", "two"))
        for prefix in ("command", "builtin", "eval"):
            prefixed = _shell_states(f"{prefix} set -- one\ntrue", "")
            self.assertEqual(prefixed[0].positionals, ("one",), prefix)
        again = _shell_states(
            "OLDPWD=docs/archive\ncd docs/book\nif false; then OLDPWD=docs/archive; fi\ncd -\ntrue",
            "",
        )
        self.assertEqual(
            {item.cwd for item in again}, {"", "docs/book/docs/archive"}
        )
        quoted_workspace = _shell_words("'$GITHUB_WORKSPACE/docs/archive'")
        self.assertEqual(
            quoted_workspace,
            [("\\$GITHUB_WORKSPACE/docs/archive", True, None, False)],
        )
        self.assertEqual(
            _expand_parameters(quoted_workspace[0][0], {}, ()),
            "\\$GITHUB_WORKSPACE/docs/archive",
        )
        self.assertIs(
            _archive_copied_onto_book(
                "cd '$GITHUB_WORKSPACE/docs/archive'\n"
                "cp -r benchmark_dashboard ../book/dashboard/benchmark_dashboard",
                "",
            ),
            False,
        )
        self.assertEqual(_shell_words("'$x'"), [("\\$x", True, None, False)])
        self.assertEqual(_shell_words("a'$x'*"), [("a\\$x*", True, "a\\$x*", False)])
        self.assertIs(
            _archive_copied_onto_book(
                "eval cp -r docs/archive/benchmark_dashboard "
                "docs/book/dashboard/benchmark_dashboard",
                "",
                allow_unmodeled=True,
            ),
            True,
        )
        source_copy = (
            "source scripts/ci/testdata/docs_source_copy/payload.sh extra"
        )
        self.assertIs(
            _archive_copied_onto_book(source_copy, "", allow_unmodeled=True),
            True,
        )
        dot_copy = ". scripts/ci/testdata/docs_source_copy/payload.sh extra"
        self.assertIs(
            _archive_copied_onto_book(dot_copy, "", allow_unmodeled=True),
            True,
        )
        self.assertIs(
            _archive_copied_onto_book(
                "trap -- 'cp -r docs/archive/benchmark_dashboard "
                "docs/book/dashboard/benchmark_dashboard' EXIT\ntrue",
                "",
                allow_unmodeled=True,
            ),
            True,
        )
        self.assertIs(
            _archive_copied_onto_book("trap -- EXIT", "", allow_unmodeled=True),
            False,
        )
        self.assertIs(
            _archive_copied_onto_book("source", "", allow_unmodeled=True),
            False,
        )
        self.assertIs(
            _archive_copied_onto_book(".", "", allow_unmodeled=True),
            False,
        )
        self.assertIn("here-string", _unmodeled_constructs("cat <<< text"))
        plain_copy = (
            "cp -r docs/archive/benchmark_dashboard "
            "docs/book/dashboard/benchmark_dashboard"
        )
        self.assertIs(
            _archive_copied_onto_book(plain_copy, "", allow_unmodeled=True),
            True,
        )
        depth_lines = ["f0() { true; }"]
        depth_lines.extend(
            f"f{index}() {{ f{index - 1}; }}" for index in range(1, 9)
        )
        depth_lines.append("f8")
        depth_script = "\n".join(depth_lines)
        self.assertIs(
            _archive_copied_onto_book(depth_script, "", allow_unmodeled=True),
            False,
        )
        self.assertIs(
            _archive_copied_onto_book(depth_script, "", allow_unmodeled=False),
            True,
        )
        stayed = _shell_states("cd docs/book\nOLDPWD=\ncd -\ntrue", "")
        self.assertIn("docs/book", {item.cwd for item in stayed})

    def test_shell_state_cap_boundary(self) -> None:
        under = "\n".join(f"if false; then cd d{index}; fi" for index in range(5))
        states = _shell_states(under, "")
        self.assertEqual(len(states), 32)
        over = under + "\nif false; then cd /cap-extra; fi"
        with self.assertRaises(AssertionError) as caught:
            _shell_states(over, "")
        self.assertIn("shell state cap exceeded: 64", str(caught.exception))
        held = [_ShellState(f"c{index}", (), (), [], True) for index in range(32)]
        self.assertEqual(len(_dedupe_states(held)), 32)
        held.append(_ShellState("c32", (), (), [], True))
        with self.assertRaises(AssertionError) as extra:
            _dedupe_states(held)
        self.assertIn("shell state cap exceeded: 33", str(extra.exception))
        distinguished = _dedupe_states(
            [
                _ShellState("docs/book", (), (), [], True, oldpwd=""),
                _ShellState("docs/book", (), (), [], True, oldpwd="docs/archive"),
            ]
        )
        self.assertEqual(len(distinguished), 2)
        self.assertEqual({item.oldpwd for item in distinguished}, {"", "docs/archive"})

    def test_shell_state_cap_bounds_conditional_directories(self) -> None:
        lines = [f"if false; then cd d{index}; fi" for index in range(20)]
        lines.append(
            "cp -r docs/archive/benchmark_dashboard docs/book/dashboard/benchmark_dashboard"
        )
        script = "\n".join(lines)
        probe = (
            "import importlib.util\n"
            f"spec = importlib.util.spec_from_file_location('policy_under_test', {__file__!r})\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            f"script = {script!r}\n"
            "try:\n"
            "    module._shell_states(script, '')\n"
            "except AssertionError as exc:\n"
            "    print(exc)\n"
            "else:\n"
            "    raise SystemExit('no raise')\n"
        )
        try:
            proc = subprocess.run(
                [sys.executable, "-c", probe],
                cwd=ROOT,
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
        except subprocess.TimeoutExpired:
            self.fail("shell state scan did not finish")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        message = proc.stdout.strip()
        self.assertIn("shell state cap exceeded:", message)
        count = int(message.rsplit(":", 1)[-1])
        self.assertEqual(count, 64)

    def test_identical_conditional_directories_stay_deduped(self) -> None:
        lines = ["if false; then cd /same; fi" for _ in range(12)]
        lines.append("cp other dest")
        script = "\n".join(lines)
        states = _shell_states(script, "")
        self.assertLessEqual(len(states), 2)
        self.assertFalse(_archive_copied_onto_book(script, ""))

    def test_literal_expression_scan_terminates(self) -> None:
        holder: dict[str, object] = {}

        def run() -> None:
            holder["value"] = _reduce_literal_expressions("${{ 'lit' }}")
            holder["wrapped"] = _reduce_literal_expressions("pre${{ 'mid' }}post")
            holder["between"] = _reduce_literal_expressions("${{ 'a' }}-${{ 'b' }}")

        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        worker.join(2.0)
        self.assertFalse(worker.is_alive())
        self.assertEqual(holder.get("value"), "lit")
        self.assertEqual(holder.get("wrapped"), "premidpost")
        self.assertEqual(holder.get("between"), "a-b")

    def test_call_checker_reports_a_crash(self) -> None:
        def crash() -> None:
            raise RuntimeError("crash")

        with self.assertRaises(AssertionError) as caught:
            _call_checker(crash)
        self.assertIn("RuntimeError", str(caught.exception))



    def test_pages_checker_branch_results(self) -> None:
        """Pin helper results and exact checker messages the mutation sweep reads."""
        self.assertEqual(_pages_branch_results(), _PAGES_BRANCH_ORACLE)

AUTO_RETRY_WORKFLOW = WORKFLOWS / "auto-retry.yml"
AUTO_RETRY_ALLOWLIST = ROOT / ".github" / "flaky-jobs.json"
AUTO_RETRY_PERMISSIONS = {
    "actions": "write",
    "issues": "write",
    "pull-requests": "write",
}
EXPECTED_FLAKY_JOBS = {
    ("Performance Benchmarks", "Performance Benchmarks (shard 10)"),
    ("Performance Benchmarks", "Aggregate Benchmark Results"),
}


def _mutant_auto_retry(old: str, new: str) -> dict[str, object]:
    import sys
    import types

    source = (ROOT / "scripts" / "ci" / "auto_retry.py").read_text(encoding="utf-8")
    if old not in source:
        raise AssertionError(f"mutant anchor missing: {old!r}")
    mutated = source.replace(old, new, 1)
    if mutated == source:
        raise AssertionError("mutant did not change the source")
    name = "auto_retry_mutant"
    module = types.ModuleType(name)
    module.__dict__["__file__"] = str(ROOT / "scripts" / "ci" / "auto_retry.py")
    sys.modules[name] = module
    exec(compile(mutated, name, "exec"), module.__dict__)
    return module.__dict__


def _permission_value_is_write(value: str) -> bool:
    normalized = value.strip().lower()
    if normalized in ("read", "none"):
        return False
    return True


def _jobs_line_index(lines: list[str]) -> int | None:
    for index, line in enumerate(lines):
        if line == "jobs:" or line.startswith("jobs:"):
            return index
    return None


def root_level_write_permission_offenders(text: str) -> list[str]:
    """Top-level permissions before `jobs:` must not grant write (or bool true)."""
    lines = text.splitlines()
    jobs = _jobs_line_index(lines)
    head = lines[:jobs] if jobs is not None else lines
    offenders: list[str] = []
    index = 0
    while index < len(head):
        match = re.match(r"^permissions:\s*(.*)\s*$", head[index])
        if not match:
            index += 1
            continue
        rest = match.group(1).strip()
        if rest == "{}":
            index += 1
            continue
        if rest:
            index += 1
            continue
        index += 1
        while index < len(head):
            line = head[index]
            if not line.strip():
                index += 1
                continue
            if not line.startswith(" "):
                break
            current = len(line) - len(line.lstrip(" "))
            if current == 0:
                break
            item = re.match(r"^\s+([A-Za-z0-9-]+):\s*(\S+)\s*$", line)
            if not item:
                break
            key, val = item.group(1), item.group(2)
            if _permission_value_is_write(val):
                offenders.append(f"{key}:{val}")
            index += 1
    return offenders


def extract_job_block(text: str, job_key: str) -> str:
    """Return the YAML lines for one `jobs.<job_key>` entry (for permission_maps)."""
    lines = text.splitlines()
    prefix = f"  {job_key}:"
    start = -1
    for index, line in enumerate(lines):
        if line == prefix or line.startswith(prefix + " "):
            start = index
            break
    if start < 0:
        raise AssertionError(f"missing job {job_key!r}")
    block_lines: list[str] = []
    for line in lines[start + 1 :]:
        if re.match(r"^  [A-Za-z0-9_.-]+:\s*", line):
            break
        block_lines.append(line)
    return "\n".join(block_lines)


def permission_maps(text: str) -> list[dict[str, str]]:
    lines = text.splitlines()
    maps: list[dict[str, str]] = []
    index = 0
    while index < len(lines):
        match = re.match(r"^(\s*)permissions:\s*(.*)\s*$", lines[index])
        if not match:
            index += 1
            continue
        rest = match.group(2).strip()
        if rest == "{}":
            maps.append({})
            index += 1
            continue
        if rest:
            index += 1
            continue
        indent = len(match.group(1))
        block: dict[str, str] = {}
        index += 1
        while index < len(lines):
            line = lines[index]
            if not line.strip():
                index += 1
                continue
            current = len(line) - len(line.lstrip(" "))
            if current <= indent:
                break
            item = re.match(r"^\s+([A-Za-z0-9-]+):\s*(\S+)\s*$", line)
            if not item:
                break
            block[item.group(1)] = item.group(2)
            index += 1
        maps.append(block)
    return maps


def run_script_bodies(text: str) -> list[str]:
    lines = text.splitlines()
    bodies: list[str] = []
    index = 0
    while index < len(lines):
        folded = re.match(r"^(\s*)run:\s*\|[+-]?\s*$", lines[index])
        inline = re.match(r"^(\s*)run:\s*(\S.*)$", lines[index])
        if folded:
            indent = len(folded.group(1))
            index += 1
            buff: list[str] = []
            while index < len(lines):
                line = lines[index]
                if line.strip() and (len(line) - len(line.lstrip(" "))) <= indent:
                    break
                buff.append(line)
                index += 1
            bodies.append("\n".join(buff))
            continue
        if inline:
            bodies.append(inline.group(2))
        index += 1
    return bodies


def job_name_declared(workflow_text: str, job: str) -> bool:
    for line in workflow_text.splitlines():
        match = re.match(r"^\s*name:\s*(.+?)\s*$", line)
        if not match:
            continue
        declared = match.group(1).strip().strip("\"'")
        if declared == job:
            return True
        if "${{" not in declared:
            continue
        pattern = re.escape(declared)
        pattern = re.sub(r"\\\$\\\{\\\{.*?\\\}\\\}", ".*", pattern)
        if re.fullmatch(pattern, job):
            return True
    return False


def workflow_text_by_display_name() -> dict[str, str]:
    found: dict[str, str] = {}
    name_re = re.compile(r"^name:\s*(.+?)\s*$")
    for text in workflow_texts().values():
        for line in text.splitlines():
            match = name_re.match(line)
            if not match:
                continue
            value = match.group(1).strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            found[value] = text
            break
    return found


def auto_retry_violations(text: str, allow_workflows: set[str]) -> list[str]:
    violations: list[str] = []
    if "pull_request_target" in text:
        violations.append("pull_request_target")
    if "actions/checkout" in text:
        violations.append("checkout")
    if re.search(
        r"ref:\s*\$\{\{\s*github\.event\.workflow_run\.head_sha",
        text,
    ):
        violations.append("checkout-pr-head")
    retry_job = extract_job_block(text, "retry")
    if permission_maps(retry_job) != [AUTO_RETRY_PERMISSIONS]:
        violations.append(f"permissions {permission_maps(retry_job)}")
    if root_level_write_permission_offenders(text):
        violations.append(f"top-level-write {root_level_write_permission_offenders(text)}")
    if "continue-on-error" in text:
        violations.append("continue-on-error")
    if "|| true" in text or re.search(r"\|\|\s*exit\s+0\b", text):
        violations.append("ignored-failure")
    if "github.event.workflow_run.conclusion == 'failure'" not in text:
        violations.append("missing-failure-conclusion")
    if "github.event.workflow_run.conclusion == 'timed_out'" not in text:
        violations.append("timed-out-candidate")
    attempt = re.search(r"github\.event\.workflow_run\.run_attempt < (\d+)", text)
    if not attempt or int(attempt.group(1)) != 3:
        violations.append("attempt-cap")
    if (
        "github.event.workflow_run.head_repository.full_name == github.repository"
        not in text
    ):
        violations.append("fork-repository")
    watched = nightly_failure_watched_workflows(text)
    if set(watched) != allow_workflows:
        violations.append(f"workflows {watched}")
    known = workflow_display_names()
    for name in watched:
        if name not in known:
            violations.append(f"unknown-workflow {name}")
    if "name: Record the failure and retry allowlisted jobs" not in text:
        violations.append("record-step")
    if "auto_retry.py" not in text:
        violations.append("record-script")
    for body in run_script_bodies(text):
        if "${{" in body:
            violations.append("untrusted-interpolation")
            break
    if 'os.environ["REPO"]' not in text or 'os.environ["SCRIPT_SHA"]' not in text:
        violations.append("pinned-fetch")
    if 're.fullmatch(r"[0-9a-fA-F]{40}"' not in text or "/{sha}/" not in text:
        violations.append("sha-pin")
    if "github.sha" not in text:
        violations.append("unpinned-fetch")
    if 'host != "raw.githubusercontent.com"' not in text or "refusing redirect" not in text:
        violations.append("redirect-guard")
    if '".." in rel.split("/")' not in text:
        violations.append("path-traversal-check")
    for host in re.findall(r"https://([^/\s\"']+)", text):
        bare = host.split("@")[-1].split(":")[0]
        if bare != "raw.githubusercontent.com":
            violations.append(f"raw-host {bare}")
            break
    return violations


def benchmark_artifact_violations(text: str) -> list[str]:
    violations: list[str] = []
    if re.search(r"(?m)^\s*overwrite\s*:", text):
        violations.append("overwrite")
    names = re.findall(
        r"name: benchmark-results-\$\{\{ github\.sha \}\}[^\n]*",
        text,
    )
    if len(names) != 2:
        violations.append("artifact-name-count")
    for name in names:
        if "${{ github.run_attempt }}" not in name:
            violations.append("attempt-name")
    if "benchmark-results-${{ github.sha }}-shard-*" not in text:
        violations.append("download-pattern")
    if "--prune-older-shard-attempts benchmark-shards" not in text:
        violations.append("prune")
    if "*-shard-${shard_index}-attempt-*" not in text:
        violations.append("attempt-glob")
    if text.count("success() &&") < 2:
        violations.append("upload-success-guard")
    if text.count("continue-on-error:") != 2:
        violations.append("continue-on-error")
    return violations


def _allow(*pairs: tuple[str, str]) -> list[auto_retry.AllowJob]:
    return [
        auto_retry.AllowJob(workflow, job, "https://github.com/lazyxeon/AstraWeave/actions/runs/1")
        for workflow, job in pairs
    ]


LOG_143 = "\n".join(
    [
        "2026-10-30T13:24:47.9573516Z ##[error]Process completed with exit code 143.",
    ]
)
LOG_LOST_RUNNER = (
    "2026-10-30T13:24:47.9569595Z ##[error]The runner has received a shutdown signal. "
    "This can happen when the runner service is stopped, or a manually started runner is canceled."
)
LOG_ARTIFACT = (
    "2026-10-30T17:59:23.4758365Z ##[error]Unable to download artifact(s): "
    "Unable to download and extract artifact: Artifact download failed after 5 retries."
)
LOG_MISSING = "Missing shard artifacts:\nshard-10"
LOG_CRATES = "error: failed to download from `https://index.crates.io/config.json`"
LOG_TIMEOUT = "curl: (28) Connection timed out after 30000 milliseconds"
LOG_CACHE = "##[warning]Failed to restore cache entry. connect ETIMEDOUT"
LOG_CACHE_RESTORE = "##[warning]Failed to restore: connect ETIMEDOUT 10.0.0.1:443"
LOG_PACKAGE = "\n".join(
    [
        "Failed packages: 2",
        "Healthy: false",
        "##[error]Process completed with exit code 1.",
    ]
)
LOG_BOILERPLATE = "\n".join(
    [
        "SCCACHE_IDLE_TIMEOUT: 0",
        "CARGO_REGISTRIES_CRATES_IO_PROTOCOL=sparse",
        "# https://rust-lang.zulipchat.com/#narrow/stream/246057-t-cargo/topic/timeout.20investigation",
        "##[start-action display=Work around spurious network errors in curl 8.0",
        "cache-all-crates: true",
        'echo "Missing shard artifacts:"',
        "Artifact download completed successfully.",
        "Artifact download URL: https://github.com/example/artifacts/1",
        "Process completed with exit code 1.",
        "also writes hits the service rate limit (cache write errors) and",
        "Updating crates.io index",
    ]
)
AGGREGATE_DOWNLOAD_STEPS = (
    ("Download benchmark shards", "success"),
    ("Upload combined benchmark artifact", "success"),
    ("Strict threshold validation (main branch only)", "skipped"),
    ("Enforce benchmark shard health", "failure"),
)


def _observed(
    names: list[str],
    logs: dict[str, str] | None = None,
    steps: dict[str, tuple[tuple[str, str], ...]] | None = None,
    cls: type | None = None,
) -> list:
    kind = cls or auto_retry.ObservedJob
    logs = logs or {}
    steps = steps or {}
    return [kind(name, logs.get(name, ""), tuple(steps.get(name, ()))) for name in names]


def _decide(
    workflow: str,
    failed: list[str],
    allow: list[auto_retry.AllowJob],
    attempt: int = 1,
    conclusion: str = "failure",
    logs: dict[str, str] | None = None,
    steps: dict[str, tuple[tuple[str, str], ...]] | None = None,
) -> auto_retry.Decision:
    return auto_retry.decide(
        workflow,
        _observed(failed, logs, steps),
        allow,
        attempt,
        conclusion,
    )


def _mutant_decide(
    namespace: dict[str, object],
    workflow: str,
    failed: list[str],
    allow: list,
    attempt: int = 1,
    conclusion: str = "failure",
    logs: dict[str, str] | None = None,
    steps: dict[str, tuple[tuple[str, str], ...]] | None = None,
):
    decide = namespace["decide"]
    observed = namespace["ObservedJob"]
    assert callable(decide)
    return decide(
        workflow,
        _observed(failed, logs, steps, cls=observed),
        allow,
        attempt,
        conclusion,
    )


BOT_MARKER_LINE = "<!-- aw-bot: auto-retry -->"


def _record_marker_violations(namespace: dict[str, object]) -> list[str]:
    """Every generated retry comment starts with the bot marker."""
    violations: list[str] = []
    if namespace.get("BOT_MARKER") != BOT_MARKER_LINE:
        violations.append("constant")
    build_record = namespace["build_record"]
    duplicate_comment = namespace["duplicate_comment"]
    tracking_issue_body = namespace["tracking_issue_body"]
    assert callable(build_record) and callable(duplicate_comment) and callable(tracking_issue_body)
    record = build_record(
        "https://github.com/lazyxeon/AstraWeave/actions/runs/41081301546",
        1,
        ["Aggregate Benchmark Results"],
        "failure",
    )
    duplicate = duplicate_comment(4)
    issue = tracking_issue_body()
    if not isinstance(record, str) or not record.splitlines() or record.splitlines()[0] != BOT_MARKER_LINE:
        violations.append("record")
    if (
        not isinstance(duplicate, str)
        or not duplicate.splitlines()
        or duplicate.splitlines()[0] != BOT_MARKER_LINE
    ):
        violations.append("duplicate")
    if not isinstance(issue, str) or not issue.splitlines() or issue.splitlines()[0] != BOT_MARKER_LINE:
        violations.append("issue-body")
    return violations


class AutoRetryPolicyTest(unittest.TestCase):
    def test_checked_in_allowlist_matches_proven_flakes(self) -> None:
        allow = auto_retry.load_allowlist(AUTO_RETRY_ALLOWLIST)
        pairs = {(item.workflow, item.job) for item in allow}
        self.assertEqual(pairs, EXPECTED_FLAKY_JOBS)
        for item in allow:
            self.assertIn("actions/runs/", item.evidence)
            self.assertIn("issues/272", item.evidence)
            self.assertFalse(auto_retry.job_denied(item.workflow, item.job))
        shard = next(item for item in allow if item.job.endswith("(shard 10)"))
        aggregate = next(item for item in allow if item.job == "Aggregate Benchmark Results")
        self.assertIn("41059157117", shard.evidence)
        self.assertIn("41859768393", shard.evidence)
        self.assertIn("41081301546", aggregate.evidence)
        self.assertIn("41076516458", aggregate.evidence)
        declared = workflow_text_by_display_name()
        for item in allow:
            self.assertIn(item.workflow, declared)
            self.assertTrue(
                job_name_declared(declared[item.workflow], item.job),
                item.job,
            )

    def test_allowlist_only_retries_when_every_failed_job_is_listed(self) -> None:
        allow = auto_retry.load_allowlist(AUTO_RETRY_ALLOWLIST)
        shard = "Performance Benchmarks (shard 10)"
        aggregate = "Aggregate Benchmark Results"
        shard_logs = {shard: LOG_143}
        both_logs = {shard: LOG_143, aggregate: LOG_MISSING}
        self.assertTrue(
            _decide("Performance Benchmarks", [shard], allow, logs=shard_logs).retry
        )
        self.assertTrue(
            _decide("Performance Benchmarks", [shard, aggregate], allow, logs=both_logs).retry
        )
        cited = _decide(
            "Performance Benchmarks",
            [aggregate],
            allow,
            logs={aggregate: LOG_ARTIFACT},
            steps={aggregate: AGGREGATE_DOWNLOAD_STEPS},
        )
        self.assertTrue(cited.retry)
        self.assertEqual(cited.signatures, ("artifact-download",))
        other = "Performance Benchmarks (shard 11)"
        mixed = _decide(
            "Performance Benchmarks",
            [shard, other],
            allow,
            logs={shard: LOG_143, other: LOG_143},
        )
        self.assertFalse(mixed.retry)
        self.assertEqual(mixed.reason, "not-allowlisted")
        aw_build = _decide(
            "Performance Benchmarks",
            ["Benchmarks (aw_build)"],
            allow,
            logs={"Benchmarks (aw_build)": LOG_143},
        )
        self.assertFalse(aw_build.retry)
        self.assertEqual(aw_build.reason, "not-allowlisted")
        wrong_workflow = _decide(
            "Benchmark Regression Alerts",
            [aggregate],
            allow,
            logs={aggregate: LOG_ARTIFACT},
        )
        self.assertFalse(wrong_workflow.retry)
        self.assertEqual(wrong_workflow.reason, "not-allowlisted")
        nameless = _decide("Performance Benchmarks", [shard], allow)
        self.assertFalse(nameless.retry)
        self.assertEqual(nameless.reason, "no-signature")

    def test_denylist_wins_even_when_the_job_is_allowlisted(self) -> None:
        cases = [
            ("Performance Benchmarks", "Cargo Deny Check"),
            ("Performance Benchmarks", "cargo-deny"),
            ("Performance Benchmarks", "cargo_deny"),
            ("Performance Benchmarks", "cargo audit"),
            ("Performance Benchmarks", "cargo-audit"),
            ("Performance Benchmarks", "Security Audit (cargo-audit)"),
            ("Security Audit", "rollup"),
            ("Dependency Management & Security", "Security Audit & Dependency Analysis"),
            ("determinism-replay", "unrelated"),
            ("Performance Benchmarks", "hash (ubuntu-latest)"),
            ("Performance Benchmarks", "hash (windows-latest)"),
            ("Performance Benchmarks", "hash (macos-latest)"),
            ("Performance Benchmarks", "hash"),
            ("Aravath determinism", "Replay hash (ubuntu-latest)"),
            ("Performance Benchmarks", "compare"),
            ("Performance Benchmarks", "Workflow policy"),
            ("Performance Benchmarks", "Workflow policy tests"),
            ("Comprehensive CI Pipeline", "Gate (fmt, clippy, check)"),
            ("Comprehensive CI Pipeline", "Gate"),
            ("Comprehensive CI Pipeline", "Gate("),
            ("Comprehensive CI Pipeline", "gate extra"),
            ("Comprehensive CI Pipeline", "Ga\u200bte"),
            ("Comprehensive CI Pipeline", "G\u0430te"),
            ("Comprehensive CI Pipeline", "\uff27\uff41\uff54\uff45"),
            ("determinism replay", "unrelated"),
            ("Comprehensive CI Pipeline", "PR Rust checks"),
            ("Comprehensive CI Pipeline", "Detect affected crates"),
            ("Comprehensive CI Pipeline", "Test (ubuntu, build archive)"),
            ("Comprehensive CI Pipeline", "Test (ubuntu, 1/3)"),
            ("Comprehensive CI Pipeline", "Test (windows, 2/3)"),
            ("Comprehensive CI Pipeline", "Minimum Supported Rust Version"),
            ("Sanitizers", "Determinism Validation"),
        ]
        for workflow, job in cases:
            with self.subTest(workflow=workflow, job=job):
                self.assertTrue(auto_retry.job_denied(workflow, job), job)
                allow = _allow((workflow, job))
                decision = _decide(workflow, [job], allow, logs={job: LOG_143})
                self.assertFalse(decision.retry)
                self.assertEqual(decision.reason, "denylist")
        self.assertFalse(auto_retry.job_denied("Performance Benchmarks", "gatekeeper"))
        self.assertFalse(auto_retry.job_denied("Performance Benchmarks", "comparison"))
        self.assertFalse(
            auto_retry.job_denied("Performance Benchmarks", "Aggregate Benchmark Results")
        )
        self.assertFalse(
            auto_retry.job_denied("Performance Benchmarks", "Performance Benchmarks (shard 10)")
        )

    def test_denylist_rules_are_load_bearing(self) -> None:
        mutants = [
            (
                "return True  # deny:cargo-deny",
                "return False  # deny:cargo-deny",
                "Performance Benchmarks",
                "Cargo Deny Check",
            ),
            (
                "return True  # deny:cargo-audit",
                "return False  # deny:cargo-audit",
                "Performance Benchmarks",
                "cargo-audit",
            ),
            (
                "return True  # deny:security-audit",
                "return False  # deny:security-audit",
                "Security Audit",
                "rollup",
            ),
            (
                "return True  # deny:determinism-replay",
                "return False  # deny:determinism-replay",
                "determinism-replay",
                "unrelated",
            ),
            (
                "return True  # deny:replay-hash",
                "return False  # deny:replay-hash",
                "Aravath determinism",
                "Replay hash (ubuntu-latest)",
            ),
            (
                "return True  # deny:hash-job",
                "return False  # deny:hash-job",
                "Performance Benchmarks",
                "hash (ubuntu-latest)",
            ),
            (
                "return True  # deny:compare",
                "return False  # deny:compare",
                "Performance Benchmarks",
                "compare",
            ),
            (
                "return True  # deny:workflow-policy",
                "return False  # deny:workflow-policy",
                "Comprehensive CI Pipeline",
                "Workflow policy tests",
            ),
            (
                "return True  # deny:gate",
                "return False  # deny:gate",
                "Comprehensive CI Pipeline",
                "Gate (fmt, clippy, check)",
            ),
            (
                "return True  # deny:pr-rust",
                "return False  # deny:pr-rust",
                "Comprehensive CI Pipeline",
                "PR Rust checks",
            ),
            (
                "return True  # deny:detect-affected",
                "return False  # deny:detect-affected",
                "Comprehensive CI Pipeline",
                "Detect affected crates",
            ),
            (
                "return True  # deny:msrv",
                "return False  # deny:msrv",
                "Comprehensive CI Pipeline",
                "Minimum Supported Rust Version",
            ),
            (
                "return True  # deny:required-test",
                "return False  # deny:required-test",
                "Comprehensive CI Pipeline",
                "Test (ubuntu, 1/3)",
            ),
            (
                "return True  # deny:determinism-validation",
                "return False  # deny:determinism-validation",
                "Sanitizers",
                "Determinism Validation",
            ),
        ]
        for old, new, workflow, job in mutants:
            with self.subTest(job=job):
                allow = _allow((workflow, job))
                self.assertFalse(_decide(workflow, [job], allow, logs={job: LOG_143}).retry)
                namespace = _mutant_auto_retry(old, new)
                denied = namespace["job_denied"]
                self.assertTrue(callable(denied))
                self.assertFalse(denied(workflow, job))
                decision = _mutant_decide(
                    namespace, workflow, [job], allow, logs={job: LOG_143}
                )
                self.assertTrue(decision.retry)

    def test_deny_wins_mutant_retries_a_listed_gate(self) -> None:
        workflow = "Comprehensive CI Pipeline"
        job = "Gate (fmt, clippy, check)"
        real = _decide(workflow, [job], _allow((workflow, job)))
        self.assertEqual(real.reason, "denylist")
        namespace = _mutant_auto_retry(
            "denied = True  # deny-wins",
            "denied = False  # deny-wins",
        )
        allow = _allow((workflow, job))
        mutant = _mutant_decide(namespace, workflow, [job], allow, logs={job: LOG_143})
        self.assertTrue(mutant.retry)

    def test_allowlist_check_is_load_bearing(self) -> None:
        shard = "Performance Benchmarks (shard 10)"
        other = "Performance Benchmarks (shard 2)"
        allow = _allow(("Performance Benchmarks", shard))
        real = _decide("Performance Benchmarks", [shard, other], allow)
        self.assertEqual(real.reason, "not-allowlisted")
        logs = {shard: LOG_143, other: LOG_143}
        real = _decide("Performance Benchmarks", [shard, other], allow, logs=logs)
        self.assertEqual(real.reason, "not-allowlisted")
        namespace = _mutant_auto_retry(
            "if (workflow, job.name) not in allowed:  # allowlist-only",
            "if False:  # allowlist-only",
        )
        mutant = _mutant_decide(
            namespace,
            "Performance Benchmarks",
            [shard, other],
            allow,
            logs=logs,
        )
        self.assertTrue(mutant.retry)

    def test_attempt_cap_and_failure_conclusion(self) -> None:
        allow = auto_retry.load_allowlist(AUTO_RETRY_ALLOWLIST)
        shard = ["Performance Benchmarks (shard 10)"]
        logs = {shard[0]: LOG_143}
        self.assertEqual(auto_retry.MAX_ATTEMPT, 3)
        self.assertTrue(
            _decide("Performance Benchmarks", shard, allow, attempt=1, logs=logs).retry
        )
        self.assertTrue(
            _decide("Performance Benchmarks", shard, allow, attempt=2, logs=logs).retry
        )
        capped = _decide("Performance Benchmarks", shard, allow, attempt=3, logs=logs)
        self.assertFalse(capped.retry)
        self.assertEqual(capped.reason, "attempt-cap")
        self.assertEqual(
            _decide("Performance Benchmarks", shard, allow, attempt=0, logs=logs).reason,
            "attempt-cap",
        )
        for conclusion in ("success", "cancelled", "skipped"):
            decision = _decide(
                "Performance Benchmarks",
                shard,
                allow,
                conclusion=conclusion,
                logs=logs,
            )
            self.assertFalse(decision.retry)
            self.assertEqual(decision.reason, "not-failure")
        timed = _decide(
            "Performance Benchmarks",
            shard,
            allow,
            conclusion="timed_out",
            logs=logs,
        )
        self.assertTrue(timed.retry)
        timed_plain = _decide(
            "Performance Benchmarks", shard, allow, conclusion="timed_out"
        )
        self.assertEqual(timed_plain.reason, "no-signature")
        empty = _decide("Performance Benchmarks", [], allow)
        self.assertEqual(empty.reason, "no-failed-jobs")
        namespace = _mutant_auto_retry(
            "if attempt >= MAX_ATTEMPT:  # attempt-cap",
            "if False:  # attempt-cap",
        )
        self.assertTrue(
            _mutant_decide(
                namespace,
                "Performance Benchmarks",
                shard,
                allow,
                attempt=3,
                logs=logs,
            ).retry
        )
        namespace = _mutant_auto_retry(
            "if conclusion not in CANDIDATE_CONCLUSIONS:  # failure-only",
            "if False:  # failure-only",
        )
        self.assertTrue(
            _mutant_decide(
                namespace,
                "Performance Benchmarks",
                shard,
                allow,
                conclusion="success",
                logs=logs,
            ).retry
        )
        namespace = _mutant_auto_retry(
            "if not failed_jobs:  # empty-failed",
            "if False:  # empty-failed",
        )
        self.assertTrue(
            _mutant_decide(
                namespace, "Performance Benchmarks", [], allow, conclusion="failure"
            ).retry
        )

    def test_failed_job_names_ignore_success_and_cancelled(self) -> None:
        payload = [
            {
                "jobs": [
                    {"name": "Performance Benchmarks (shard 10)", "conclusion": "failure"},
                    {"name": "Performance Benchmarks (shard 0)", "conclusion": "success"},
                    {"name": "Benchmarks (aw_build)", "conclusion": "cancelled"},
                    {"name": "  ", "conclusion": "failure"},
                ]
            }
        ]
        self.assertEqual(
            auto_retry.failed_job_names(payload),
            ["Performance Benchmarks (shard 10)"],
        )
        timed = [
            {
                "jobs": [
                    {
                        "id": 7,
                        "name": "Performance Benchmarks (shard 10)",
                        "conclusion": "timed_out",
                        "steps": [
                            {"name": "Run benchmarks", "conclusion": "failure"},
                        ],
                    },
                    {"name": "Benchmarks (aw_build)", "conclusion": "cancelled"},
                ]
            }
        ]
        observed = auto_retry.candidate_jobs(timed)
        self.assertEqual(
            [(job.name, job.conclusion, job.job_id, job.steps) for job in observed],
            [
                (
                    "Performance Benchmarks (shard 10)",
                    "timed_out",
                    7,
                    (("Run benchmarks", "failure"),),
                )
            ],
        )
        self.assertEqual(auto_retry.failed_job_names(timed), [])

    def test_record_contains_run_attempt_jobs_and_conclusion(self) -> None:
        record = auto_retry.build_record(
            "https://github.com/lazyxeon/AstraWeave/actions/runs/41081301546",
            1,
            ["Aggregate Benchmark Results", "Performance Benchmarks (shard 10)"],
            "failure",
        )
        self.assertIn("https://github.com/lazyxeon/AstraWeave/actions/runs/41081301546", record)
        self.assertIn("- Attempt: 1", record)
        self.assertIn("Aggregate Benchmark Results", record)
        self.assertIn("Performance Benchmarks (shard 10)", record)
        self.assertIn("- Conclusion: failure", record)
        self.assertIn("- Signatures: (none)", record)
        self.assertIn(auto_retry.TRACKING_MARKER, record)
        self.assertEqual(record.splitlines()[0], auto_retry.BOT_MARKER)
        signed = auto_retry.build_record(
            "https://github.com/lazyxeon/AstraWeave/actions/runs/41081301546",
            1,
            ["Aggregate Benchmark Results"],
            "failure",
            ("artifact-download",),
        )
        self.assertIn("- Signatures: artifact-download", signed)
        self.assertTrue(auto_retry.tracking_issue_body().startswith(auto_retry.BOT_MARKER))
        self.assertIn(auto_retry.TRACKING_MARKER, auto_retry.tracking_issue_body())
        self.assertTrue(auto_retry.duplicate_comment(12).startswith(auto_retry.BOT_MARKER))

    def test_record_comments_start_with_the_bot_marker(self) -> None:
        self.assertEqual(_record_marker_violations(auto_retry.__dict__), [])
        mutants = {
            "drop-record-marker": (
                '            BOT_MARKER,\n            "Auto-retry record.",',
                '            "Auto-retry record.",',
                "record",
            ),
            "drop-duplicate-marker": (
                'return f"{BOT_MARKER}\\nDuplicate of #{keeper}."',
                'return f"Duplicate of #{keeper}."',
                "duplicate",
            ),
            "drop-issue-marker": (
                '        f"{BOT_MARKER}\\n"\n'
                '        "One issue for scoped auto-retry records. Each retry is a comment "',
                '        "One issue for scoped auto-retry records. Each retry is a comment "',
                "issue-body",
            ),
            "rename-marker": (
                'BOT_MARKER = "<!-- aw-bot: auto-retry -->"',
                'BOT_MARKER = "not a marker"',
                "constant",
            ),
        }
        for name, (old, new, expected) in mutants.items():
            with self.subTest(mutant=name):
                violations = _record_marker_violations(_mutant_auto_retry(old, new))
                self.assertIn(expected, violations)

    def test_record_target_is_pr_or_tracking_issue(self) -> None:
        self.assertEqual(auto_retry.record_destination("schedule", "main", "main"), "issue")
        self.assertEqual(auto_retry.record_destination("push", "main", "main"), "issue")
        self.assertEqual(
            auto_retry.record_destination("pull_request", "cursor/scoped-auto-retry-6226", "main"),
            "pr",
        )
        self.assertEqual(
            auto_retry.record_destination("workflow_dispatch", "feature", "main"),
            "pr",
        )
        issues = [
            {"number": 9, "title": auto_retry.TRACKING_TITLE, "pull_request": {"url": "x"}, "body": auto_retry.TRACKING_MARKER},
            {"number": 40, "title": auto_retry.TRACKING_TITLE, "body": auto_retry.TRACKING_MARKER},
            {"number": 12, "title": auto_retry.TRACKING_TITLE, "body": auto_retry.TRACKING_MARKER},
            {"number": 4, "title": "something else", "body": auto_retry.TRACKING_MARKER},
        ]
        self.assertEqual(auto_retry.select_tracking_issue(issues), 12)

    def test_record_is_posted_before_rerun(self) -> None:
        class Transport:
            def __init__(self) -> None:
                self.calls: list[str] = []

            def skip(self, reason: str) -> None:
                self.calls.append(f"skip:{reason}")

            def post_record(self, record: str) -> None:
                self.calls.append("post")

            def rerun(self) -> None:
                self.calls.append("rerun")

        transport = Transport()
        decision = auto_retry.Decision(True, "retry")
        auto_retry.run_retry(decision, "record", transport)
        self.assertEqual(transport.calls, ["post", "rerun"])
        skipped = Transport()
        auto_retry.run_retry(auto_retry.Decision(False, "denylist"), "record", skipped)
        self.assertEqual(skipped.calls, ["skip:denylist"])

        class Boom:
            def skip(self, reason: str) -> None:
                raise AssertionError(reason)

            def post_record(self, record: str) -> None:
                raise RuntimeError("comment failed")

            def rerun(self) -> None:
                raise AssertionError("rerun must wait for the record")

        with self.assertRaises(RuntimeError):
            auto_retry.run_retry(auto_retry.Decision(True, "retry"), "record", Boom())

        namespace = _mutant_auto_retry(
            "    transport.post_record(record)  # record-before-rerun\n    transport.rerun()\n",
            "    transport.rerun()\n    transport.post_record(record)  # record-before-rerun\n",
        )
        run_retry = namespace["run_retry"]
        decision_type = namespace["Decision"]
        assert callable(run_retry) and callable(decision_type)
        swapped = Transport()
        run_retry(decision_type(True, "retry"), "record", swapped)
        self.assertEqual(swapped.calls, ["rerun", "post"])

    def test_raw_url_rejects_traversal(self) -> None:
        url = auto_retry.default_branch_raw_url(
            "lazyxeon/AstraWeave",
            "main",
            ".github/flaky-jobs.json",
        )
        self.assertEqual(
            url,
            "https://raw.githubusercontent.com/lazyxeon/AstraWeave/main/.github/flaky-jobs.json",
        )
        with self.assertRaises(ValueError):
            auto_retry.default_branch_raw_url("lazyxeon/AstraWeave", "main/../../etc", "a")
        with self.assertRaises(ValueError):
            auto_retry.default_branch_raw_url("not a repo", "main", "a")

    def test_workflow_policy_accepts_the_checked_in_file(self) -> None:
        text = AUTO_RETRY_WORKFLOW.read_text(encoding="utf-8")
        allow = auto_retry.load_allowlist(AUTO_RETRY_ALLOWLIST)
        self.assertEqual(auto_retry_violations(text, {item.workflow for item in allow}), [])
        self.assertNotIn("actions/checkout", text)
        self.assertNotIn("pull_request_target", text)
        self.assertIn("GH_TOKEN: ${{ github.token }}", text)
        self.assertNotIn("github.token", (ROOT / "scripts" / "ci" / "auto_retry.py").read_text(encoding="utf-8"))
        self.assertNotIn("shell=True", (ROOT / "scripts" / "ci" / "auto_retry.py").read_text(encoding="utf-8"))
        bodies = run_script_bodies(text)
        self.assertGreaterEqual(len(bodies), 2)
        self.assertTrue(any("auto_retry.py" in body for body in bodies))
        for body in bodies:
            self.assertNotIn("${{", body)
            self.assertNotIn("github.event.workflow_run.head_sha", body)

    def test_workflow_mutants_fail_the_policy(self) -> None:
        text = AUTO_RETRY_WORKFLOW.read_text(encoding="utf-8")
        allow_workflows = {workflow for workflow, _job in EXPECTED_FLAKY_JOBS}
        mutants = {
            "contents-permission": text.replace(
                "    permissions:\n      actions: write\n",
                "    permissions:\n      contents: read\n      actions: write\n",
                1,
            ),
            "top-level-write": text.replace(
                "permissions: {}\n",
                "permissions:\n  actions: write\n",
                1,
            ),
            "attempt-cap": text.replace("run_attempt < 3", "run_attempt < 9", 1),
            "checkout-head": text.replace(
                "    steps:\n",
                "    steps:\n"
                "      - name: Checkout pull request head\n"
                "        uses: actions/checkout@v7\n"
                "        with:\n"
                "          ref: ${{ github.event.workflow_run.head_sha }}\n",
                1,
            ),
            "interpolate-branch": text.replace(
                "run: python3 /tmp/auto-retry/scripts/ci/auto_retry.py",
                "run: echo ${{ github.event.workflow_run.head_branch }}",
                1,
            ),
            "drop-record-step": text.replace(
                "name: Record the failure and retry allowlisted jobs",
                "name: Rerun quietly",
                1,
            ),
            "continue-on-error": text.replace(
                "        run: python3 /tmp/auto-retry/scripts/ci/auto_retry.py\n",
                "        run: python3 /tmp/auto-retry/scripts/ci/auto_retry.py\n"
                "        continue-on-error: true\n",
                1,
            ),
            "ignore-failure": text.replace(
                "run: python3 /tmp/auto-retry/scripts/ci/auto_retry.py",
                "run: python3 /tmp/auto-retry/scripts/ci/auto_retry.py || true",
                1,
            ),
            "ignore-exit-0": text.replace(
                "run: python3 /tmp/auto-retry/scripts/ci/auto_retry.py",
                "run: python3 /tmp/auto-retry/scripts/ci/auto_retry.py || exit 0",
                1,
            ),
            "foreign-raw-host": text.replace(
                "https://raw.githubusercontent.com/",
                "https://evil.example/",
                1,
            ),
            "drop-redirect-guard": text.replace(
                'host != "raw.githubusercontent.com"',
                'host == "raw.githubusercontent.com"',
                1,
            ),
            "unpinned-fetch": text.replace("/{sha}/", "/{branch}/", 1),
            "fork-repository": text.replace(
                "      github.event.workflow_run.head_repository.full_name == github.repository\n",
                "",
                1,
            ),
            "drop-timed-out": text.replace(
                "github.event.workflow_run.conclusion == 'timed_out'",
                "github.event.workflow_run.conclusion == 'success'",
                1,
            ),
            "extra-workflow": text.replace(
                "      - Performance Benchmarks\n",
                "      - Performance Benchmarks\n      - determinism-replay\n",
                1,
            ),
            "pull-request-target": text.replace(
                "on:\n",
                "on:\n  pull_request_target:\n",
                1,
            ),
        }
        self.assertEqual(auto_retry_violations(text, allow_workflows), [])
        for name, mutant in mutants.items():
            with self.subTest(mutant=name):
                self.assertNotEqual(mutant, text)
                self.assertTrue(auto_retry_violations(mutant, allow_workflows), name)

    def test_infra_signature_matches_cited_flakes_and_rejects_regressions(self) -> None:
        self.assertEqual(auto_retry.infra_signature(LOG_143), "exit-143")
        self.assertEqual(auto_retry.infra_signature(LOG_LOST_RUNNER), "lost-runner")
        self.assertEqual(auto_retry.infra_signature(LOG_ARTIFACT), "artifact-download")
        self.assertEqual(auto_retry.infra_signature(LOG_MISSING), "missing-shard-artifact")
        self.assertEqual(auto_retry.infra_signature(LOG_CRATES), "crates-io")
        self.assertEqual(auto_retry.infra_signature(LOG_TIMEOUT), "network-timeout")
        self.assertEqual(auto_retry.infra_signature(LOG_CACHE), "cache-download")
        self.assertEqual(auto_retry.infra_signature(LOG_CACHE_RESTORE), "cache-download")
        self.assertIsNone(auto_retry.infra_signature(LOG_PACKAGE))
        self.assertIsNone(auto_retry.infra_signature(LOG_BOILERPLATE))
        self.assertIsNone(auto_retry.infra_signature("exit code 1430"))
        allow = auto_retry.load_allowlist(AUTO_RETRY_ALLOWLIST)
        shard = "Performance Benchmarks (shard 10)"
        aggregate = "Aggregate Benchmark Results"
        package = _decide(
            "Performance Benchmarks", [shard], allow, logs={shard: LOG_PACKAGE}
        )
        self.assertEqual(package.reason, "no-signature")
        both = _decide(
            "Performance Benchmarks",
            [shard, aggregate],
            allow,
            logs={shard: LOG_LOST_RUNNER, aggregate: LOG_MISSING},
        )
        self.assertTrue(both.retry)
        self.assertEqual(both.signatures, ("lost-runner", "missing-shard-artifact"))
        strict = _decide(
            "Performance Benchmarks",
            [aggregate],
            allow,
            logs={aggregate: LOG_ARTIFACT},
            steps={
                aggregate: (("Strict threshold validation (main branch only)", "failure"),)
            },
        )
        self.assertEqual(strict.reason, "strict-threshold")
        self.assertFalse(strict.retry)

    def test_signature_and_strict_checks_are_load_bearing(self) -> None:
        allow = auto_retry.load_allowlist(AUTO_RETRY_ALLOWLIST)
        shard = "Performance Benchmarks (shard 10)"
        aggregate = "Aggregate Benchmark Results"
        real = _decide(
            "Performance Benchmarks", [shard], allow, logs={shard: LOG_PACKAGE}
        )
        self.assertEqual(real.reason, "no-signature")
        namespace = _mutant_auto_retry(
            "if any(infra_signature(job.log) is None for job in failed_jobs):  # infra-signature",
            "if False:  # infra-signature",
        )
        mutant = _mutant_decide(
            namespace,
            "Performance Benchmarks",
            [shard],
            allow,
            logs={shard: LOG_PACKAGE},
        )
        self.assertTrue(mutant.retry)
        steps = {
            aggregate: (("Strict threshold validation (main branch only)", "failure"),)
        }
        real_strict = _decide(
            "Performance Benchmarks",
            [aggregate],
            allow,
            logs={aggregate: LOG_143},
            steps=steps,
        )
        self.assertEqual(real_strict.reason, "strict-threshold")
        namespace = _mutant_auto_retry(
            "if any(strict_step_failed(job.steps) for job in failed_jobs):  # strict-exclusion",
            "if False:  # strict-exclusion",
        )
        mutant_strict = _mutant_decide(
            namespace,
            "Performance Benchmarks",
            [aggregate],
            allow,
            logs={aggregate: LOG_143},
            steps=steps,
        )
        self.assertTrue(mutant_strict.retry)

    def test_name_normalization_is_load_bearing(self) -> None:
        cases = [
            (
                'text = unicodedata.normalize("NFKC", value)  # norm:nfkc',
                "text = value  # norm:nfkc",
                "Comprehensive CI Pipeline",
                "\uff27\uff41\uff54\uff45",
            ),
            (
                'text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")  # norm:zero-width',
                "text = text  # norm:zero-width",
                "Comprehensive CI Pipeline",
                "Ga\u200bte",
            ),
            (
                "text = text.translate(_HOMOGLYPHS)  # norm:homoglyph",
                "text = text  # norm:homoglyph",
                "Comprehensive CI Pipeline",
                "G\u0430te",
            ),
            (
                'text = text.replace("-", " ").replace("_", " ")  # norm:separators',
                "text = text  # norm:separators",
                "determinism-replay",
                "unrelated",
            ),
        ]
        for old, new, workflow, job in cases:
            with self.subTest(job=job):
                self.assertTrue(auto_retry.job_denied(workflow, job))
                namespace = _mutant_auto_retry(old, new)
                denied = namespace["job_denied"]
                self.assertTrue(callable(denied))
                self.assertFalse(denied(workflow, job))
                allow = _allow((workflow, job))
                decision = _mutant_decide(
                    namespace, workflow, [job], allow, logs={job: LOG_143}
                )
                self.assertTrue(decision.retry)

    def test_open_pr_matches_head_branch_and_repository(self) -> None:
        repo = "lazyxeon/AstraWeave"
        branch = "cursor/scoped-auto-retry-6226"
        pulls = [
            {
                "number": 1,
                "state": "open",
                "head": {"ref": "other", "repo": {"full_name": repo}},
            },
            {
                "number": 3,
                "state": "open",
                "head": {"ref": branch, "repo": {"full_name": "fork/AstraWeave"}},
            },
            {
                "number": 9,
                "state": "open",
                "head": {"ref": branch, "repo": {"full_name": repo}},
            },
            {
                "number": 4,
                "state": "closed",
                "head": {"ref": branch, "repo": {"full_name": repo}},
            },
        ]
        self.assertEqual(auto_retry.select_open_pr(pulls, branch, repo), 9)
        self.assertIsNone(auto_retry.select_open_pr(pulls, "missing", repo))
        self.assertFalse(auto_retry.repository_matches("fork/AstraWeave", repo))
        self.assertFalse(auto_retry.repository_matches("", repo))
        self.assertTrue(auto_retry.repository_matches(repo, repo))

    def test_live_attempt_blocks_a_stale_listener(self) -> None:
        self.assertEqual(auto_retry.live_run_guard(1, 3, "completed"), "stale-attempt")
        self.assertEqual(auto_retry.live_run_guard(3, 3, "completed"), "attempt-cap")
        self.assertEqual(auto_retry.live_run_guard(1, 1, "in_progress"), "run-in-progress")
        self.assertIsNone(auto_retry.live_run_guard(2, 2, "completed"))
        attempt, status, conclusion = auto_retry.parse_run(
            {"run_attempt": 2, "status": "completed", "conclusion": "failure"}
        )
        self.assertEqual((attempt, status, conclusion), (2, "completed", "failure"))
        with self.assertRaises(ValueError):
            auto_retry.parse_run({"run_attempt": True, "status": "completed", "conclusion": "failure"})
        self.assertIn("filter=latest", auto_retry.jobs_path("lazyxeon/AstraWeave", "99"))
        namespace = _mutant_auto_retry("filter=latest", "filter=all")
        path = namespace["jobs_path"]
        assert callable(path)
        self.assertNotIn("filter=latest", path("lazyxeon/AstraWeave", "99"))

    def test_prune_keeps_the_newest_shard_attempt(self) -> None:
        import tempfile
        from pathlib import Path

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kept_names = []
            for name in (
                "benchmark-results-abc-shard-10-attempt-1",
                "benchmark-results-abc-shard-10-attempt-2",
                "benchmark-results-abc-shard-11",
                "notes.txt",
            ):
                path = root / name
                if name == "notes.txt":
                    path.write_text("keep", encoding="utf-8")
                    continue
                path.mkdir()
                (path / "benchmarks.json").write_text("[]", encoding="utf-8")
                kept_names.append(name)
            removed = auto_retry.prune_older_shard_attempts(root)
            self.assertEqual(removed, ["benchmark-results-abc-shard-10-attempt-1"])
            self.assertFalse((root / "benchmark-results-abc-shard-10-attempt-1").exists())
            self.assertTrue((root / "benchmark-results-abc-shard-10-attempt-2").is_dir())
            self.assertTrue((root / "benchmark-results-abc-shard-11").is_dir())
            self.assertTrue((root / "notes.txt").is_file())
            self.assertEqual(auto_retry.prune_older_shard_attempts(root / "missing"), [])

    def test_fetch_refuses_a_redirect_off_raw_githubusercontent(self) -> None:
        import textwrap
        import urllib.error
        import urllib.parse
        import urllib.request

        text = AUTO_RETRY_WORKFLOW.read_text(encoding="utf-8")
        marker = "def raw_url("
        start = text.rfind("\n", 0, text.index(marker)) + 1
        end = text.index("urllib.request.install_opener")
        chunk = textwrap.dedent(text[start:end])
        namespace: dict[str, object] = {"re": re, "urllib": urllib}
        exec(compile(chunk, "auto-retry.yml", "exec"), namespace)
        raw_url = namespace["raw_url"]
        reject_redirect = namespace["reject_redirect"]
        handler_type = namespace["RawRedirectHandler"]
        assert callable(raw_url) and callable(reject_redirect) and callable(handler_type)
        sha = "a" * 40
        url = raw_url("lazyxeon/AstraWeave", sha, "scripts/ci/auto_retry.py")
        self.assertEqual(
            url,
            f"https://raw.githubusercontent.com/lazyxeon/AstraWeave/{sha}/scripts/ci/auto_retry.py",
        )
        reject_redirect(url)
        for bad in (
            "https://evil.example/auto_retry.py",
            "https://raw.githubusercontent.com.evil.example/a",
            "http://raw.githubusercontent.com/lazyxeon/AstraWeave/main/a",
            "https://user:pass@raw.githubusercontent.com/lazyxeon/AstraWeave/a",
        ):
            with self.assertRaises(urllib.error.URLError):
                reject_redirect(bad)
        with self.assertRaises(SystemExit):
            raw_url("lazyxeon/AstraWeave", sha, "../etc/passwd")
        handler = handler_type()
        with self.assertRaises(urllib.error.URLError):
            handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/x")

    def test_benchmark_artifacts_are_attempt_aware(self) -> None:
        text = (WORKFLOWS / "benchmark.yml").read_text(encoding="utf-8")
        self.assertEqual(benchmark_artifact_violations(text), [])
        mutants = {
            "overwrite": text.replace(
                "name: benchmark-results-${{ github.sha }}-attempt-${{ github.run_attempt }}\n",
                "name: benchmark-results-${{ github.sha }}-attempt-${{ github.run_attempt }}\n"
                "          overwrite: true\n",
                1,
            ),
            "drop-attempt": text.replace(
                "-attempt-${{ github.run_attempt }}",
                "",
                1,
            ),
            "drop-success-guard": text.replace("success() &&\n", "", 1),
            "extra-continue-on-error": text.replace(
                "continue-on-error: true\n",
                "continue-on-error: true\n        continue-on-error: true\n",
                1,
            ),
        }
        for name, mutant in mutants.items():
            with self.subTest(mutant=name):
                self.assertNotEqual(mutant, text)
                self.assertTrue(benchmark_artifact_violations(mutant), name)


if __name__ == "__main__":
    unittest.main()
