import unittest
from unittest.mock import patch

from app import legacy, new_api, normalize


class LabelTests(unittest.TestCase):
    def test_existing_behavior(self):
        for value in ("  Hello  WORLD ", "", "Straße", "\tA\nB"):
            for api in (legacy, new_api):
                with self.subTest(value=value, api=api.__name__):
                    self.assertEqual(api.label(value), normalize.normalize_label(value))

    def test_both_apis_use_shared_function(self):
        # Patch before import/reload so both direct imports and module imports work.
        import importlib
        with patch("app.normalize.normalize_label", return_value="shared") as shared:
            for api in (legacy, new_api):
                importlib.reload(api)
                self.assertEqual(api.label("arbitrary"), "shared")
            self.assertEqual(shared.call_count, 2)
        importlib.reload(legacy)
        importlib.reload(new_api)

