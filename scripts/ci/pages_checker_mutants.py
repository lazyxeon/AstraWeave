#!/usr/bin/env python3
"""In-process mutation sweep for the pages copy checker.

The checker is Python, so this is the reproducible stand-in for a cargo-mutants
run. It splices scripts/ci/workflow_policy_suite.py and reruns the TESTS tuple
below in this process. That tuple is the suite this file measures. It includes
the pages helpers, test_parsed_command_words_match_bash, the bash -e write
tests, and the operand, source-word, errexit-default, and allowlisted
eval/trap tests. test_shell_state_cap_bounds_conditional_directories is not
part of the suite: that test reloads the file from disk and cannot see an
in-process splice. test_shell_state_cap_boundary calls _shell_states directly.

Scope is every statement and constant from BENCHMARK_ALERT_PUBLISH_DIR through
assert_docs_no_archive_benchmark_dashboard_copy, plus _call_checker.

Operators: delete a statement, return None, swap a comparison, swap and/or,
drop not, flip a boolean, replace an int with 0, 1, or n+1, replace a code
string with Z or empty, swap break/continue, drop one element of a constant
set, list, or tuple. A splice that does not parse is unviable and is not run.
Each mutant times out after 20 seconds. Four worker processes.
Mutant sources are spooled to a temporary file. The parent does not retain
every rewritten checker in memory.
A kind names the operator, the replacement target, and the column, so each
viable mutant is one line.

Exit 0 prints the counts and writes scripts/ci/pages_checker_mutant_results.txt.
A survivor is a mutant the suite still passes.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import subprocess
import sys
import tempfile
import textwrap
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
POLICY = ROOT / "scripts" / "ci" / "workflow_policy_suite.py"
RESULTS = ROOT / "scripts" / "ci" / "pages_checker_mutant_results.txt"
TIMEOUT_S = 20
WORKERS = 4
TESTS = (
    "test_pages_publish_path_helpers",
    "test_shell_state_cap_boundary",
    "test_identical_conditional_directories_stay_deduped",
    "test_literal_expression_scan_terminates",
    "test_scan_loops_terminate",
    "test_parameter_expansion_and_option_prefixes",
    "test_call_checker_reports_a_crash",
    "test_benchmark_alert_gh_pages_publish_paths",
    "test_docs_no_archive_benchmark_dashboard_copy",
    "test_pages_checker_branch_results",
    "test_parsed_command_words_match_bash",
    "test_previous_directory_state_writes",
    "test_oldpwd_assignment_writes",
    "test_function_arguments_write",
    "test_eval_unquoted_words_write",
    "test_eval_stored_word_writes",
    "test_eval_function_definition_writes",
    "test_trap_option_end_writes",
    "test_trap_signal_words_write",
    "test_set_positionals_write",
    "test_cdpath_workspace_prefix_writes",
    "test_stored_directory_word_writes",
    "test_directory_parameter_forms_write",
    "test_modeled_operands_match_bash",
    "test_source_word_rejects_unreadable_script",
    "test_errexit_default_stops_after_failed_cd",
    "test_allowlisted_eval_and_trap_expand_parameters",
    "test_unquoted_field_split_matches_bash",
    "test_tilde_expands_when_assigned_matches_bash",
    "test_quoted_tilde_stays_literal_matches_bash",
    "test_locale_quote_keeps_backslash_matches_bash",
    "test_set_positionals_match_bash",
    "test_pathname_expansion_matches_bash",
    "test_echo_assignment_matches_bash",
    "test_partial_tilde_matches_bash",
    "test_clustered_set_matches_bash",
    "test_set_operand_expansion_matches_bash",
    "test_shift_matches_bash",
    "test_posix_class_and_cwd_glob_match_bash",
    "test_extglob_nocase_and_noglob_match_bash",
    "test_echo_and_printf_literals_match_bash",
    "test_copy_false_positives_match_bash",
    "test_cd_backslash_and_quoted_tilde_match_bash",
    "test_quoted_function_argument_stays_literal",
    "test_locale_escaped_dollar_stays_literal",
    "test_ansi_c_and_trailing_whitespace_match_bash",
    "test_shell_decoder_and_set_operands",
)

_CMP = {
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
    ast.Lt: ast.Gt,
    ast.Gt: ast.Lt,
    ast.LtE: ast.GtE,
    ast.GtE: ast.LtE,
    ast.Is: ast.IsNot,
    ast.IsNot: ast.Is,
    ast.In: ast.NotIn,
    ast.NotIn: ast.In,
}

_RUNNER = textwrap.dedent(
    """\
    import io
    import sys
    import types
    import unittest

    source = sys.stdin.read()
    module = types.ModuleType("policy_mutant")
    module.__file__ = sys.argv[1]
    module.__dict__["__file__"] = sys.argv[1]
    try:
        exec(compile(source, sys.argv[1], "exec"), module.__dict__)
    except Exception:
        sys.exit(3)
    suite = unittest.TestSuite()
    for name in sys.argv[2].split(","):
        suite.addTest(module.WorkflowPolicyTest(name))
    stream = io.StringIO()
    result = unittest.TextTestRunner(stream=stream, verbosity=0, failfast=True).run(suite)
    sys.exit(0 if result.wasSuccessful() else 1)
    """
)


def _ranges(tree: ast.AST) -> tuple[tuple[int, int], ...]:
    start = end = call_start = call_end = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            names = [target.id for target in node.targets if isinstance(target, ast.Name)]
            if "BENCHMARK_ALERT_PUBLISH_DIR" in names:
                start = node.lineno
        if isinstance(node, ast.FunctionDef) and node.name == "assert_docs_no_archive_benchmark_dashboard_copy":
            end = node.end_lineno
        if isinstance(node, ast.FunctionDef) and node.name == "_call_checker":
            call_start = node.lineno
            call_end = node.end_lineno
    if None in (start, end, call_start, call_end):
        raise RuntimeError("pages checker range is missing")
    return ((start, end), (call_start, call_end))


def _in_range(lineno: int | None, ranges: tuple[tuple[int, int], ...]) -> bool:
    if lineno is None:
        return False
    return any(start <= lineno <= end for start, end in ranges)


def _line_starts(source: str) -> list[int]:
    starts = [0]
    for line in source.splitlines(keepends=True):
        starts.append(starts[-1] + len(line))
    return starts


def _span(starts: list[int], node: ast.AST) -> tuple[int, int] | None:
    if not hasattr(node, "lineno") or not hasattr(node, "end_lineno"):
        return None
    end_col = getattr(node, "end_col_offset", None)
    if end_col is None or node.end_lineno is None:
        return None
    return starts[node.lineno - 1] + node.col_offset, starts[node.end_lineno - 1] + end_col


def _parents(tree: ast.AST) -> dict[ast.AST, ast.AST]:
    found: dict[ast.AST, ast.AST] = {}
    for node in ast.walk(tree):
        for child in ast.iter_child_nodes(node):
            found[child] = node
    return found


def _docstring(node: ast.AST, parent: ast.AST | None) -> bool:
    if parent is None or not isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Module)):
        return False
    body = getattr(parent, "body", [])
    if not body or body[0] is not node:
        return False
    return (
        isinstance(node, ast.Expr)
        and isinstance(node.value, ast.Constant)
        and isinstance(node.value.value, str)
    )


def _splice(source: str, start: int, end: int, replacement: str) -> str | None:
    mutant = source[:start] + replacement + source[end:]
    if mutant == source:
        return None
    try:
        ast.parse(mutant)
    except SyntaxError:
        return None
    return mutant


def _replace_node(source: str, starts: list[int], node: ast.AST, replacement: ast.AST) -> str | None:
    span = _span(starts, node)
    if span is None:
        return None
    return _splice(source, span[0], span[1], ast.unparse(replacement))


def generate(
    source: str, spool: tempfile.SpooledTemporaryFile[bytes]
) -> tuple[int, int, tuple[tuple[int, int], ...]]:
    """Write parseable mutants to ``spool``. Return the count, unviable count, and ranges."""
    tree = ast.parse(source)
    ranges = _ranges(tree)
    starts = _line_starts(source)
    parent = _parents(tree)
    written = 0
    unviable = 0
    seen: set[str] = set()
    identities: set[tuple[int, str]] = set()

    def add(
        line: int,
        col: int,
        kind: str,
        mutant: str | None,
        *,
        failed_parse: bool = False,
    ) -> None:
        nonlocal unviable, written
        label = f"{kind}@{col}"
        if failed_parse:
            unviable += 1
            return
        if mutant is None:
            return
        digest = hashlib.sha256(mutant.encode()).hexdigest()
        if digest in seen:
            return
        identity = (line, label)
        if identity in identities:
            raise RuntimeError("mutant line and kind are not unique")
        seen.add(digest)
        identities.add(identity)
        payload = mutant.encode()
        spool.write(f"{line}\t{label}\t{len(payload)}\n".encode())
        spool.write(payload)
        written += 1

    for node in ast.walk(tree):
        if not _in_range(getattr(node, "lineno", None), ranges):
            continue
        if _docstring(node, parent.get(node)):
            continue
        if isinstance(node, ast.stmt) and not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            span = _span(starts, node)
            if span is not None:
                deleted = source[: span[0]] + source[span[1] :]
                try:
                    ast.parse(deleted)
                except SyntaxError:
                    add(node.lineno, node.col_offset, "delete-statement", None, failed_parse=True)
                else:
                    add(
                        node.lineno,
                        node.col_offset,
                        "delete-statement",
                        deleted if deleted != source else None,
                    )
        if isinstance(node, ast.Return) and node.value is not None:
            if not (isinstance(node.value, ast.Constant) and node.value.value is None):
                changed = copy.deepcopy(node)
                changed.value = ast.Constant(value=None)
                add(node.lineno, node.col_offset, "return-none", _replace_node(source, starts, node, changed))
        if isinstance(node, ast.Compare) and len(node.ops) == 1:
            swapped = _CMP.get(type(node.ops[0]))
            if swapped is not None:
                changed = copy.deepcopy(node)
                changed.ops = [swapped()]
                add(node.lineno, node.col_offset, "compare-swap", _replace_node(source, starts, node, changed))
        if isinstance(node, ast.BoolOp):
            changed = copy.deepcopy(node)
            changed.op = ast.Or() if isinstance(node.op, ast.And) else ast.And()
            add(node.lineno, node.col_offset, "bool-swap", _replace_node(source, starts, node, changed))
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            add(node.lineno, node.col_offset, "drop-not", _replace_node(source, starts, node, node.operand))
        if isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, bool):
                changed = ast.Constant(value=not value)
                add(node.lineno, node.col_offset, "bool-flip", _replace_node(source, starts, node, changed))
            elif isinstance(value, int) and not isinstance(value, bool):
                for target in (0, 1, value + 1):
                    if target == value:
                        continue
                    add(
                        node.lineno,
                        node.col_offset,
                        f"int-{target}",
                        _replace_node(source, starts, node, ast.Constant(value=target)),
                    )
            elif isinstance(value, str) and parent.get(node) is not None and not _docstring(parent[node], parent.get(parent[node])):
                for target in ("Z", ""):
                    if target == value:
                        continue
                    label = "string-empty" if target == "" else f"string-{target}"
                    add(
                        node.lineno,
                        node.col_offset,
                        label,
                        _replace_node(source, starts, node, ast.Constant(value=target)),
                    )
        if isinstance(node, (ast.Break, ast.Continue)):
            changed: ast.AST = ast.Continue() if isinstance(node, ast.Break) else ast.Break()
            add(node.lineno, node.col_offset, "break-continue", _replace_node(source, starts, node, changed))
        if isinstance(node, (ast.Set, ast.List, ast.Tuple)) and len(node.elts) >= 2:
            if all(isinstance(elt, ast.Constant) for elt in node.elts):
                for index in range(len(node.elts)):
                    changed = copy.deepcopy(node)
                    del changed.elts[index]
                    add(
                        node.lineno,
                        node.col_offset,
                        f"drop-elt-{index}",
                        _replace_node(source, starts, node, changed),
                    )
    return written, unviable, ranges


def _read_mutant(spool: tempfile.SpooledTemporaryFile[bytes]) -> tuple[int, str, str] | None:
    header = spool.readline()
    if not header:
        return None
    line_text, kind, size_text = header.decode().rstrip("\n").split("\t")
    payload = spool.read(int(size_text))
    return int(line_text), kind, payload.decode()


def _run_one(mutant: str) -> str:
    try:
        completed = subprocess.run(
            [sys.executable, "-c", _RUNNER, str(POLICY), ",".join(TESTS)],
            input=mutant,
            text=True,
            capture_output=True,
            timeout=TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return "timeout"
    if completed.returncode == 0:
        return "survived"
    if completed.returncode == 3:
        return "crash"
    return "killed"


def main() -> int:
    source = POLICY.read_text(encoding="utf-8")
    spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024)
    viable, unviable, ranges = generate(source, spool)
    spool.seek(0)
    print(
        f"scope: {POLICY} lines {ranges[0][0]}-{ranges[0][1]} and {ranges[1][0]}-{ranges[1][1]}",
        flush=True,
    )
    print(f"generated: {viable} viable, {unviable} unviable", flush=True)
    counts = {"killed": 0, "survived": 0, "timeout": 0, "crash": 0}
    survivors: list[tuple[int, str]] = []
    timeouts: list[tuple[int, str]] = []
    crashes: list[tuple[int, str]] = []
    pending: dict[object, tuple[int, str]] = {}
    done = 0
    with ProcessPoolExecutor(max_workers=WORKERS) as pool:
        def submit_available() -> None:
            while len(pending) < WORKERS:
                item = _read_mutant(spool)
                if item is None:
                    return
                line, kind, mutant = item
                pending[pool.submit(_run_one, mutant)] = (line, kind)

        submit_available()
        while pending:
            finished, _ = wait(pending, return_when=FIRST_COMPLETED)
            for future in finished:
                line, kind = pending.pop(future)
                status = future.result()
                counts[status] += 1
                if status == "survived":
                    survivors.append((line, kind))
                elif status == "timeout":
                    timeouts.append((line, kind))
                elif status == "crash":
                    crashes.append((line, kind))
                done += 1
                if done % 200 == 0:
                    print(f"progress {done}/{viable} {counts}", flush=True)
            submit_available()
    summary = (
        f"killed={counts['killed']} survived={counts['survived']} "
        f"unviable={unviable} timeout={counts['timeout']} crash={counts['crash']}"
    )
    print(summary, flush=True)
    ordered = sorted(survivors)
    lines = [
        f"viable={viable}",
        f"unviable={unviable}",
        f"killed={counts['killed']}",
        f"survived={counts['survived']}",
        f"timeout={counts['timeout']}",
        f"crash={counts['crash']}",
        "suite=" + ",".join(TESTS),
        "note=Survivors are not equivalent mutants. Owner: lazyxeon. A GitHub tracking issue was not opened because this agent cannot create issues. Plan: kill or justify each survivor line in a follow-up. Do not treat this file as an equivalence proof.",
    ]
    lines.extend(f"timeout {line} {kind}" for line, kind in sorted(timeouts))
    lines.extend(f"crash {line} {kind}" for line, kind in sorted(crashes))
    lines.extend(f"survivor {line} {kind}" for line, kind in ordered)
    RESULTS.write_text("\n".join(lines) + "\n", encoding="utf-8")
    for line, kind in ordered:
        print(f"survivor {line} {kind}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
