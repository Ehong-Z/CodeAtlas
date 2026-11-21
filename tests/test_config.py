import unittest

from app.core.config import CodeAtlasConfig, CodingConfig, ConfigurationError, load_codeatlas_config, load_coding_config


class ConfigTests(unittest.TestCase):
    def test_defaults_do_not_enable_model_requests(self):
        config = load_codeatlas_config({})
        self.assertIsNone(config.model_endpoint)
        self.assertEqual(config.model_name, "codeatlas")

    def test_budget_values_are_validated(self):
        with self.assertRaises(ConfigurationError):
            load_codeatlas_config({"CODEATLAS_MAX_MODEL_TURNS": "0"})
        with self.assertRaises(ConfigurationError):
            load_codeatlas_config({"CODEATLAS_MODEL_TIMEOUT_SECONDS": "nan"})

    def test_endpoint_is_optional_but_empty_is_invalid(self):
        config = load_codeatlas_config({"CODEATLAS_MODEL_ENDPOINT": " http://localhost:9000 "})
        self.assertEqual(config.model_endpoint, "http://localhost:9000")
        with self.assertRaises(ConfigurationError):
            load_codeatlas_config({"CODEATLAS_MODEL_ENDPOINT": " "})

    def test_legacy_config_names_remain_compatible(self):
        config = load_coding_config({"CODING_MODEL_NAME": "legacy-model", "CODING_MAX_MODEL_TURNS": "3"})
        self.assertIs(CodingConfig, CodeAtlasConfig)
        self.assertEqual(config.model_name, "legacy-model")
        self.assertEqual(config.max_model_turns, 3)

    def test_codeatlas_environment_values_override_legacy_aliases(self):
        config = load_codeatlas_config({
            "CODEATLAS_MODEL_NAME": "current-model",
            "CODING_MODEL_NAME": "legacy-model",
            "CODEATLAS_MODEL_ENDPOINT": "http://localhost:9001",
            "CODING_MODEL_ENDPOINT": "http://localhost:9000",
        })
        self.assertEqual(config.model_name, "current-model")
        self.assertEqual(config.model_endpoint, "http://localhost:9001")


if __name__ == "__main__":
    unittest.main()
