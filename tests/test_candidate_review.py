import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from app.execution.docker import TEST_RUNNER, _tests_run
from app.execution.snapshot import capture_snapshot
from tests import test_completion


def run_suite(root, source):
    (root / "test_receipt.py").write_text(source, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", TEST_RUNNER,
         json.dumps({"start_directory": ".", "pattern": "test_receipt.py"})],
        cwd=root, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, timeout=5,
    )


class RunnerReceiptTests(unittest.TestCase):
    def test_receipt_counts_actual_cases_including_fixture_and_subtest_skips(self):
        cases = (
            ("class Case(unittest.TestCase):\n    @unittest.skip('fixture')\n    def test_skip(self): pass\n", 0, 0),
            ("@unittest.skip('fixture')\nclass Skipped(unittest.TestCase):\n    def test_skip(self): pass\n", 0, 0),
            ("def setUpModule(): raise unittest.SkipTest('fixture')\nclass Case(unittest.TestCase):\n    def test_skip(self): pass\n", 0, 0),
            ("class Skipped(unittest.TestCase):\n    @classmethod\n    def setUpClass(cls): raise unittest.SkipTest('fixture')\n    def test_skip(self): pass\nclass Passed(unittest.TestCase):\n    def test_pass(self): pass\n", 1, 0),
            ("class Case(unittest.TestCase):\n    def test_subtests(self):\n        for item in range(2):\n            with self.subTest(item=item): self.skipTest('fixture')\n", 0, 0),
            ("class Case(unittest.TestCase):\n    def test_subtests(self):\n        for item in range(2):\n            with self.subTest(item=item):\n                if item == 0: self.skipTest('fixture')\n                self.assertEqual(item, 1)\n", 1, 0),
            ("class Case(unittest.TestCase):\n    @unittest.expectedFailure\n    def test_expected(self): self.fail('expected')\n", 1, 0),
            ("class Case(unittest.TestCase):\n    def test_failed(self): self.fail('fixture')\n", 1, 1),
        )
        for source, count, exit_code in cases:
            with self.subTest(source=source), tempfile.TemporaryDirectory() as directory:
                process = run_suite(Path(directory), "import unittest\n" + source)
                self.assertEqual(process.returncode, exit_code, process.stdout)
                self.assertEqual(_tests_run(process.stdout.decode("utf-8")), count)


class SkippedCompletionTests(unittest.TestCase):
    setUp = test_completion.CompletionTests.setUp
    report = test_completion.CompletionTests.report

    def test_only_skipped_cases_cannot_complete_a_patch(self):
        process = run_suite(self.root / "tests", "import unittest\nclass Case(unittest.TestCase):\n    @unittest.skip('fixture')\n    def test_skip(self): pass\n")
        self.assertEqual(process.returncode, 0, process.stdout)
        self.history[-1]["result"].update(
            tests_run=_tests_run(process.stdout.decode("utf-8")),
            snapshot_sha256=capture_snapshot(self.root, self.request["paths"]).fingerprint,
        )
        self.assertFalse(self.report()["is_complete"])




if __name__ == "__main__":
    unittest.main()
