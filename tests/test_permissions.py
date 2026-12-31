import unittest

from app.policy.permissions import PermissionProfileError, ResourceLimits, permission_profile
from app.policy.authorization import AuthorizationContext, ExecutionPolicy
import tempfile


class PermissionProfileTests(unittest.TestCase):
    def test_presets_are_explicit_and_serializable(self):
        readonly = permission_profile("readonly")
        restricted = permission_profile("restricted_development")
        self.assertFalse(readonly.shell)
        self.assertEqual(restricted.resources.memory_mb, 256)
        self.assertEqual(restricted.resources.pids, 64)
        self.assertEqual(restricted.export()["network"], "none")

    def test_invalid_limits_and_profiles_are_rejected(self):
        with self.assertRaises(PermissionProfileError):
            ResourceLimits(timeout_seconds=0)
        with self.assertRaises(PermissionProfileError):
            permission_profile("unknown")

    def test_child_permissions_are_intersection(self):
        with tempfile.TemporaryDirectory() as directory:
            parent = AuthorizationContext("parent", "run", directory, capabilities={"run_tests", "apply_patch"})
            child = parent.child(actor="child", run_id="child-run", capabilities={"run_tests"},
                                 permission_profile_override=permission_profile("readonly"))
            self.assertEqual(child.capabilities, frozenset({"run_tests"}))
            self.assertEqual(child.permission_profile.writable_paths, ())
            self.assertEqual(ExecutionPolicy(child).effective_permissions()["network"], "none")


if __name__ == "__main__":
    unittest.main()
