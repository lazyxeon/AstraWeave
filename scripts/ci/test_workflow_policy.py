import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
from workflow_policy_cases import (
    _ci_executed_texts,
    _ci_join_continuations,
    _ci_load,
    assert_ci_action_pins,
    assert_ci_checkouts_drop_credentials,
    assert_ci_repo_scripts_follow_checkout,
    assert_ci_run_blocks_have_no_expressions,
    ci_watched_use_violations,
)
from workflow_policy_suite import WorkflowPolicyTest

_CLASSIFY_ANCHOR = 'if [ "$EVENT_NAME" != "pull_request" ]; then'
_PAYLOAD = 'import os; os.system("printenv EVENT_NAME")'


class CiYmlEchoCaptureBypassTest(unittest.TestCase):
    """Compound echo and capture forms must fail the ci.yml watched-name check."""

    def _mutant(self, splice: str) -> str:
        text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        mutant = text.replace(
            _CLASSIFY_ANCHOR,
            splice + "\n          " + _CLASSIFY_ANCHOR,
            1,
        )
        self.assertNotEqual(mutant, text)
        self.assertEqual(mutant.count("${{"), text.count("${{"))
        return mutant

    def _assert_rejected(self, splice: str) -> None:
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(self._mutant(splice))

    def test_brace_group_echo_piped_to_python3(self) -> None:
        self._assert_rejected("{ echo '" + _PAYLOAD + "'; } | python3")

    def test_subshell_echo_piped_to_python3(self) -> None:
        self._assert_rejected("( echo '" + _PAYLOAD + "'; ) | python3")

    def test_if_echo_piped_to_python3(self) -> None:
        self._assert_rejected(
            "if true; then echo '" + _PAYLOAD + "'; fi | python3"
        )

    def test_multiline_brace_echo_piped_to_python3(self) -> None:
        self._assert_rejected(
            "{\n            echo '" + _PAYLOAD + "'\n          } | python3"
        )

    def test_command_substitution_echo_then_python3_c(self) -> None:
        self._assert_rejected(
            "code=$(echo '" + _PAYLOAD + "')\n          python3 -c \"$code\""
        )

    def test_command_substitution_printenv_then_python3_system(self) -> None:
        self._assert_rejected(
            "code=$(echo 'printenv EVENT_NAME')\n"
            "          python3 -c \"import os; os.system('$code')\""
        )


_CHECKOUT_PIN = "actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1"
_ARCHIVE_CHECKOUT = (
    "      - name: Checkout\n"
    "        uses: " + _CHECKOUT_PIN + "\n"
    "        with:\n"
    "          persist-credentials: false\n"
    "\n"
    "      - name: Require the archive build and every partition\n"
)


class CiYmlGuardGapTest(unittest.TestCase):
    """Ordinary spellings the ci.yml guard must reject."""

    def setUp(self) -> None:
        self.text = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")

    def _run_mutant(self, splice: str) -> str:
        mutant = self.text.replace(
            _CLASSIFY_ANCHOR,
            splice + "\n          " + _CLASSIFY_ANCHOR,
            1,
        )
        self.assertNotEqual(mutant, self.text)
        self.assertEqual(mutant.count("${{"), self.text.count("${{"))
        return mutant

    def _assert_run_rejected(self, splice: str) -> None:
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(self._run_mutant(splice))

    def _assert_run_allowed(self, splice: str) -> None:
        assert_ci_run_blocks_have_no_expressions(self._run_mutant(splice))

    def _later_checkout(self, path_line: str, uses: str = _CHECKOUT_PIN) -> str:
        self.assertEqual(self.text.count(_ARCHIVE_CHECKOUT), 1)
        inserted = (
            "          persist-credentials: false\n"
            "\n"
            "      - name: Replace the workspace\n"
            "        uses: " + uses + "\n"
            "        with:\n"
            "          persist-credentials: false\n"
            "          repository: octocat/Hello-World\n"
            + path_line
            + "\n"
            "      - name: Require the archive build and every partition\n"
        )
        mutant = self.text.replace(
            "          persist-credentials: false\n"
            "\n"
            "      - name: Require the archive build and every partition\n",
            inserted,
            1,
        )
        self.assertNotEqual(mutant, self.text)
        return mutant

    def test_quote_split_watched_name(self) -> None:
        self._assert_run_rejected("printenv EVENT_NA''ME")

    def test_double_quote_split_watched_name(self) -> None:
        self._assert_run_rejected('printenv EVENT_NA""ME')

    def test_backslash_split_watched_name(self) -> None:
        self._assert_run_rejected("printenv EVENT_NA\\ME")

    def test_env_combined_split_flag(self) -> None:
        self._assert_run_rejected('env -iS "bash -c true"')

    def test_env_abbreviated_split_flag(self) -> None:
        self._assert_run_rejected('env --split="bash -c true"')

    def test_shell_dash_o_before_command(self) -> None:
        self._assert_run_rejected("bash -o pipefail -c true")

    def test_shell_combined_dash_o_before_command(self) -> None:
        self._assert_run_rejected("bash -euo pipefail -c true")

    def test_shell_dash_o_upper_before_command(self) -> None:
        self._assert_run_rejected("bash -O extglob -c true")

    def test_pipe_ampersand_shell(self) -> None:
        self._assert_run_rejected("echo hi |& bash")

    def test_pipe_newline_shell(self) -> None:
        self._assert_run_rejected("echo hi |\n          bash")

    def test_pipe_subshell_shell(self) -> None:
        self._assert_run_rejected("echo hi | (bash)")

    def test_piped_shell_with_output_redirect(self) -> None:
        self._assert_run_rejected("env | bash > /tmp/aw_pipe_out")

    def test_exec_dash_a_hides_shell(self) -> None:
        self._assert_run_rejected("exec -a name bash -c true")

    def test_xargs_dash_d_hides_shell(self) -> None:
        self._assert_run_rejected("xargs -d x bash -c true")

    def test_unknown_wrapper_option_fails_closed(self) -> None:
        self._assert_run_rejected("exec --wat bash -c true")

    def test_later_checkout_expression_path_clears_flag(self) -> None:
        mutant = self._later_checkout('          path: "${{ github.workspace }}"\n')
        with self.assertRaises(AssertionError):
            assert_ci_repo_scripts_follow_checkout(mutant)

    def test_later_checkout_absolute_path_clears_flag(self) -> None:
        mutant = self._later_checkout("          path: /home/runner/work/AstraWeave/AstraWeave\n")
        with self.assertRaises(AssertionError):
            assert_ci_repo_scripts_follow_checkout(mutant)

    def test_mixed_case_checkout_without_persist_credentials(self) -> None:
        mutant = self.text.replace(
            "    steps:\n      - name: Checkout\n",
            "    steps:\n"
            "      - uses: Actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1\n"
            "      - name: Checkout\n",
            1,
        )
        self.assertNotEqual(mutant, self.text)
        with self.assertRaises(AssertionError):
            assert_ci_checkouts_drop_credentials(mutant)
        with self.assertRaises(AssertionError):
            assert_ci_action_pins(mutant)

    def test_bash_rcfile_before_command(self) -> None:
        self._assert_run_rejected("bash --rcfile /dev/null -c true")

    def test_bash_init_file_before_command(self) -> None:
        self._assert_run_rejected("bash --init-file /dev/null -c true")

    def test_bash_plus_flag_before_command(self) -> None:
        self._assert_run_rejected("bash +x -c true")

    def test_sh_plus_flag_before_command(self) -> None:
        self._assert_run_rejected("sh +x -c true")

    def test_dash_plus_flag_before_command(self) -> None:
        self._assert_run_rejected("dash +x -c true")

    def test_zsh_plus_flag_before_command(self) -> None:
        self._assert_run_rejected("zsh +x -c true")

    def test_env_dash_is_a_wrapper_option(self) -> None:
        self._assert_run_rejected("env - bash -c true")

    def test_brace_expansion_watched_name(self) -> None:
        self._assert_run_rejected("printenv EVENT_NA{M,}E")

    def test_ansi_c_watched_name(self) -> None:
        self._assert_run_rejected("printenv $'EVENT_NA\\x4dE'")

    def test_ansi_c_unicode_escape(self) -> None:
        self._assert_run_rejected("printenv $'EVENT_NA\\u004dE'")

    def test_ansi_c_long_unicode_escape(self) -> None:
        self._assert_run_rejected("printenv $'EVENT_NA\\U0000004dE'")

    def test_ansi_c_concatenated_hex(self) -> None:
        self._assert_run_rejected("printenv EVENT_NA$'\\x4d'E")

    def test_ansi_c_concatenated_letter(self) -> None:
        self._assert_run_rejected("printenv EVENT_NA$'M'E")

    def test_ansi_c_concatenated_hex_tail(self) -> None:
        self._assert_run_rejected("printenv EVENT_NA$'\\x4dE'")

    def test_ansi_c_without_watched_name(self) -> None:
        self._assert_run_rejected("echo $'hello'")

    def test_locale_string(self) -> None:
        self._assert_run_rejected('echo $"hello"')

    def test_letter_range_brace(self) -> None:
        self._assert_run_rejected("printenv EVENT_NA{M..M}E")

    def test_digit_range_brace(self) -> None:
        self._assert_run_rejected("echo {1..3}")

    def test_stepped_range_brace(self) -> None:
        self._assert_run_rejected("echo {1..5..2}")

    def test_letter_range_brace_word(self) -> None:
        self._assert_run_rejected("echo {a..c}")

    def test_nested_brace_expansion(self) -> None:
        self._assert_run_rejected("echo {a,{b,c}}")

    def test_comma_brace_expansion(self) -> None:
        self._assert_run_rejected("echo {x,y}")

    def test_continuation_watched_name(self) -> None:
        self._assert_run_rejected("printenv EVENT_NA\\\n          ME")

    def test_continuation_double_quoted_watched_name(self) -> None:
        self._assert_run_rejected('printenv "EVENT_NA\\\n          ME"')

    def test_continuation_ansi_c(self) -> None:
        self._assert_run_rejected("printenv $\\\n          'EVENT_NA\\x4dE'")

    def test_continuation_concatenated_hex(self) -> None:
        self._assert_run_rejected("printenv EVENT_NA$\\\n          '\\x4d'E")

    def test_continuation_concatenated_unicode(self) -> None:
        self._assert_run_rejected("printenv EVENT_NA$\\\n          '\\u004d'E")

    def test_continuation_banned_command_word(self) -> None:
        self._assert_run_rejected("ba\\\n          sh -c true")

    def test_repeated_continuation_watched_name(self) -> None:
        self._assert_run_rejected("printenv EVENT_\\\n          NA\\\n          ME")

    def test_join_continuations_crlf_and_escaped_backslash(self) -> None:
        self.assertEqual(_ci_join_continuations("EVENT_NA\\\r\nME"), "EVENT_NAME")
        self.assertEqual(_ci_join_continuations("EVENT_NA\\\\\nME"), "EVENT_NA\\ME")
        self.assertEqual(_ci_join_continuations("printenv 'EVENT_NA\\\nME'"), "printenv 'EVENT_NAME'")
        live = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        mutant = live.replace(
            _CLASSIFY_ANCHOR,
            "echo hi\\\\\n          echo ok\n          " + _CLASSIFY_ANCHOR,
            1,
        )
        self.assertNotEqual(mutant, live)
        assert_ci_run_blocks_have_no_expressions(mutant)

    def _assert_after_apostrophe_rejected(self, splice: str) -> None:
        anchor = "            # branch's whole history.\n"
        mutant = self.text.replace(anchor, anchor + splice, 1)
        self.assertNotEqual(mutant, self.text)
        self.assertEqual(mutant.count("${{"), self.text.count("${{"))
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(mutant)

    def test_continuation_after_live_apostrophe_comment(self) -> None:
        self._assert_after_apostrophe_rejected(
            "          printenv EVENT_NA\\\n          ME\n"
        )

    def test_brace_continuation_after_live_apostrophe_comment(self) -> None:
        self._assert_after_apostrophe_rejected(
            "          printenv EVENT_NA{\\\n          M..M}E\n"
        )

    def test_reparse_after_live_apostrophe_comment(self) -> None:
        self._assert_after_apostrophe_rejected("          bash -c true\n")

    def test_inline_comment_quote_then_continuation(self) -> None:
        self._assert_run_rejected(
            "echo ok # don't\n          printenv EVENT_NA\\\n          ME"
        )

    def test_inline_comment_quote_then_reparse(self) -> None:
        self._assert_run_rejected("echo ok # don't\n          bash -c true")

    def test_comment_ending_in_backslash_keeps_next_command(self) -> None:
        self._assert_run_rejected("# note \\\n          printenv EVENT_NAME")

    def test_live_classify_continuation_is_joined(self) -> None:
        body = ""
        for where, text in _ci_executed_texts(_ci_load(self.text)):
            if where == "changes step 2 run":
                body = text
        self.assertIn("python3 scripts/ci/affected_crates.py \\\n", body)
        joined = _ci_join_continuations(body)
        self.assertNotIn("\\\n", joined)
        self.assertIn('python3 scripts/ci/affected_crates.py     --base "HEAD^1"', joined)

    def test_crlf_continuation_watched_name(self) -> None:
        self.assertEqual(
            ci_watched_use_violations("printenv EVENT_NA\\\r\nME", {"EVENT_NAME"}),
            ["EVENT_NAME"],
        )

    def test_shell_long_command_flag(self) -> None:
        self._assert_run_rejected("bash --command true")

    def test_coproc_bash_command(self) -> None:
        self._assert_run_rejected("coproc bash -c true")

    def test_coproc_named_brace_bash_command(self) -> None:
        self._assert_run_rejected("coproc FOO { bash -c true; }")

    def test_coproc_allowed_command(self) -> None:
        self._assert_run_allowed("coproc echo ok")

    def test_time_p_bash_command(self) -> None:
        self._assert_run_rejected("time -p bash -c true")

    def test_time_p_dashdash_bash_command(self) -> None:
        self._assert_run_rejected("time -p -- bash -c true")

    def test_function_body_bash_command(self) -> None:
        self._assert_run_rejected("function foo { bash -c true; }")

    def test_leading_stderr_redirect_bash_command(self) -> None:
        self._assert_run_rejected("2>/dev/null bash -c true")

    def test_leading_stderr_redirect_bash_lc_command(self) -> None:
        self._assert_run_rejected("2>/dev/null bash -lc true")

    def test_leading_spaced_stdout_redirect_bash_command(self) -> None:
        self._assert_run_rejected("> /dev/null bash -c true")

    def test_leading_stdout_redirect_bash_command(self) -> None:
        self._assert_run_rejected(">/dev/null bash -c true")

    def test_leading_combined_redirect_bash_command(self) -> None:
        self._assert_run_rejected("&>/dev/null bash -c true")

    def test_leading_dup_redirect_bash_command(self) -> None:
        self._assert_run_rejected("2>&1 bash -c true")

    def test_leading_stdin_redirect_bash_command(self) -> None:
        self._assert_run_rejected("</dev/null bash -c true")

    def test_leading_herestring_redirect_bash_command(self) -> None:
        self._assert_run_rejected("<<< hi bash -c true")

    def test_assignment_then_redirect_bash_command(self) -> None:
        self._assert_run_rejected("FOO=1 2>/dev/null bash -c true")

    def test_time_then_redirect_bash_command(self) -> None:
        self._assert_run_rejected("time 2>/dev/null bash -c true")

    def test_leading_redirect_eval_command(self) -> None:
        self._assert_run_rejected("2>/dev/null eval true")

    def test_leading_redirect_allowed_command(self) -> None:
        self._assert_run_allowed("2>/dev/null echo ok")

    def test_noclobber_redirect_bash_command(self) -> None:
        self._assert_run_rejected(">|/tmp/x bash -c true")

    def test_noclobber_spaced_redirect_bash_command(self) -> None:
        self._assert_run_rejected(">| /tmp/x bash -c true")

    def test_noclobber_fd_redirect_bash_command(self) -> None:
        self._assert_run_rejected("2>|/tmp/x bash -c true")

    def test_noclobber_redirect_eval_command(self) -> None:
        self._assert_run_rejected(">|/tmp/x eval true")

    def test_assignment_then_noclobber_redirect_bash_command(self) -> None:
        self._assert_run_rejected("FOO=1 >|/tmp/x bash -c true")

    def test_time_then_noclobber_redirect_bash_command(self) -> None:
        self._assert_run_rejected("time >|/tmp/x bash -c true")

    def test_command_then_noclobber_redirect_bash_command(self) -> None:
        self._assert_run_rejected("command >|/tmp/x bash -c true")

    def test_noclobber_redirect_allowed_command(self) -> None:
        self._assert_run_allowed(">|/tmp/x echo ok")

    def test_pipe_bash_command_still_rejected(self) -> None:
        self._assert_run_rejected("echo hi | bash -c true")

    def test_backtick_argument_bash_command(self) -> None:
        self._assert_run_rejected("echo `bash -c true`")

    def test_backtick_assignment_bash_command(self) -> None:
        self._assert_run_rejected("x=`bash -c true`")

    def test_quoted_backtick_assignment_bash_command(self) -> None:
        self._assert_run_rejected('x="`bash -c true`"')

    def test_quoted_dollar_substitution_command(self) -> None:
        self._assert_run_rejected('"$(bash -c true)"')

    def test_quoted_dollar_substitution_argument(self) -> None:
        self._assert_run_rejected('echo "$(bash -c true)"')

    def test_single_quoted_substitution_is_literal(self) -> None:
        self._assert_run_allowed("echo '$(bash -c true)'")

    def test_continuation_expression(self) -> None:
        mutant = self._run_mutant("echo ${\\\n          { github.sha }}")
        with self.assertRaises(AssertionError):
            assert_ci_run_blocks_have_no_expressions(mutant)

    def test_mixed_case_later_checkout_clears_flag(self) -> None:
        mutant = self._later_checkout(
            "",
            uses="Actions/Checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1",
        )
        with self.assertRaises(AssertionError):
            assert_ci_repo_scripts_follow_checkout(mutant)


if __name__ == "__main__":
    unittest.main()
