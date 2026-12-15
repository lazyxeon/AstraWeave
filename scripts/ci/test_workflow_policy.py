import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ci"))
from workflow_policy_suite import WorkflowPolicyTest

if __name__ == "__main__":
    import unittest

    unittest.main()
