import tempfile
from pathlib import Path
import unittest

from app.core.config import ConfigurationError, load_cli_settings
from app.core.paths import default_config_path, default_state_directory


class Phase5bConfigTests(unittest.TestCase):
    def test_precedence_is_cli_then_environment_then_toml_then_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            config = root / "agent.toml"
            config.write_text("[codeatlas]\nmodel_name = 'file-model'\nstate_dir = 'state-from-file'\npersist = true\n", encoding="utf-8")
            settings = load_cli_settings(
                {"workspace": str(workspace), "model_name": "cli-model"},
                {"CODEATLAS_CONFIG": str(config), "CODEATLAS_MODEL_NAME": "env-model"},
                cwd=root,
            )
            self.assertEqual(settings.config.model_name, "cli-model")
            self.assertEqual(settings.state_dir, (root / "state-from-file").resolve())
            self.assertEqual(settings.sources["model_name"], "command_line")
            self.assertEqual(settings.sources["state_dir"], "config_file")

    def test_cli_and_environment_relative_paths_use_invocation_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            settings = load_cli_settings({"workspace": "workspace"}, {"CODEATLAS_STATE_DIR": "state"}, cwd=root)
            self.assertEqual(settings.workspace, workspace.resolve())
            self.assertEqual(settings.state_dir, (root / "state").resolve())

    def test_absolute_workspace_keeps_default_state_directory_across_cwd(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            other = root / "other"
            other.mkdir()
            first = load_cli_settings({"workspace": str(workspace), "persist": True}, {}, cwd=root)
            second = load_cli_settings({"workspace": str(workspace), "persist": True}, {}, cwd=other)
            self.assertEqual(first.state_dir, second.state_dir)
            self.assertEqual(first.workspace, second.workspace)

    def test_relative_paths_in_toml_are_relative_to_config_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            config_root = root / "config"
            config_root.mkdir()
            config = config_root / "agent.toml"
            config.write_text("[codeatlas]\nworkspace = '../workspace'\nstate_dir = '../state'\npersist = true\n", encoding="utf-8")
            settings = load_cli_settings({}, {}, config_path=config, cwd=root)
            self.assertEqual(settings.workspace, workspace.resolve())
            self.assertEqual(settings.state_dir, (root / "state").resolve())

    def test_explicit_no_persist_wins_over_config_state_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            config = root / "agent.toml"
            config.write_text("[codeatlas]\npersist = true\nstate_dir = 'state'\n", encoding="utf-8")
            settings = load_cli_settings({"workspace": str(workspace), "persist": False}, {}, config_path=config, cwd=root)
            self.assertIsNone(settings.state_dir)

    def test_cli_state_directory_overrides_environment_persistence_opt_out(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            workspace = root / "workspace"
            workspace.mkdir()
            settings = load_cli_settings({"workspace": str(workspace), "state_dir": "state"}, {"CODEATLAS_PERSIST": "false"}, cwd=root)
            self.assertEqual(settings.state_dir, (root / "state").resolve())

    def test_cli_no_persist_overrides_environment_state_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            settings = load_cli_settings({"workspace": str(workspace), "persist": False}, {"CODEATLAS_STATE_DIR": "state"}, cwd=root)
            self.assertIsNone(settings.state_dir)

    def test_persist_uses_stable_workspace_scoped_default(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            settings = load_cli_settings({"workspace": str(workspace), "persist": True}, {}, cwd=root)
            self.assertEqual(settings.state_dir, default_state_directory(workspace, {}))
            self.assertNotEqual(settings.state_dir, workspace)

    def test_platform_default_directories_use_codeatlas_name(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            configuration_root = root / "configuration"
            state_root = root / "state"
            environment = {"APPDATA": str(configuration_root), "LOCALAPPDATA": str(state_root)}
            self.assertEqual(default_config_path(environment, platform="win32", home=root), configuration_root / "codeatlas" / "config.toml")
            self.assertEqual(default_state_directory(root, environment, platform="win32", home=root).parent, state_root / "codeatlas" / "workspaces")

    def test_explicit_config_must_exist_and_invalid_toml_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            with self.assertRaises(ConfigurationError):
                load_cli_settings({"workspace": str(workspace)}, {}, config_path=root / "missing.toml", cwd=root)
            config = root / "bad.toml"
            config.write_text("[codeatlas\n", encoding="utf-8")
            with self.assertRaises(ConfigurationError):
                load_cli_settings({"workspace": str(workspace)}, {}, config_path=config, cwd=root)

    def test_unknown_settings_and_invalid_value_types_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            config = root / "bad.toml"
            for body in ("unknown = true", "max_tool_calls = '4'", "persist = 1", "model_timeout_seconds = true"):
                with self.subTest(body=body):
                    config.write_text(f"[codeatlas]\n{body}\n", encoding="utf-8")
                    with self.assertRaises(ConfigurationError):
                        load_cli_settings({"workspace": str(workspace)}, {}, config_path=config, cwd=root)

    def test_default_invocation_uses_cwd_without_enabling_persistence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            settings = load_cli_settings({}, {}, cwd=root)
            self.assertEqual(settings.workspace, root.resolve())
            self.assertIsNone(settings.state_dir)

    def test_legacy_toml_section_and_environment_remain_compatible(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "legacy.toml"
            config.write_text("[coding_agent]\nmodel_name = 'file-model'\n", encoding="utf-8")
            settings = load_cli_settings({}, {"CODING_CONFIG": str(config), "CODING_MODEL_NAME": "legacy-model"}, cwd=root)
            self.assertEqual(settings.config.model_name, "legacy-model")
            self.assertEqual(settings.config_file, config)

    def test_mixed_current_and_legacy_toml_sections_are_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "ambiguous.toml"
            config.write_text("[codeatlas]\n[coding_agent]\n", encoding="utf-8")
            with self.assertRaises(ConfigurationError):
                load_cli_settings({}, {}, config_path=config, cwd=root)


if __name__ == "__main__":
    unittest.main()
