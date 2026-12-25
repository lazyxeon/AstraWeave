import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
from workflow_policy_cases import assert_ci_run_blocks_have_no_expressions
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


if __name__ == "__main__":
    unittest.main()
