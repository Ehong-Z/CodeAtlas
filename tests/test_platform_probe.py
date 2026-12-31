import unittest

from app.execution.backend import UnavailableBackend
from app.execution.platform_probe import matrix_report, platform_report


class PlatformProbeTests(unittest.TestCase):
    def test_unavailable_backend_never_claims_sandbox_support(self):
        report = platform_report(UnavailableBackend(), host="Windows")
        self.assertEqual(report["status"], "unavailable")
        self.assertFalse(report["verified"])

    def test_matrix_marks_other_platforms_unverified(self):
        report = matrix_report(UnavailableBackend(), current="Windows")
        self.assertEqual(report["reports"]["Linux"]["status"], "not_verified")
        self.assertEqual(report["reports"]["Darwin"]["checks"]["network"], "not_verified")


if __name__ == "__main__":
    unittest.main()
