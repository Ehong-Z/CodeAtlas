import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from app.core.config import CodeAtlasConfig, load_cli_settings


class CliModelSettingsTests(unittest.TestCase):
    def test_reasoning_changes_preserve_connection_key_and_survive_restart(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "config.toml"
            config = CodeAtlasConfig(model_endpoint="https://model.example/v1", model_name="keep")
            with patch("app.cli.model_settings.save_api_key") as save, patch("app.cli.model_settings.discover_models") as discover, patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO):
                settings = ModelSettingsSession(config, target, environ={"CODEATLAS_MODEL_API_KEY": "synthetic-secret"})
                self.assertTrue(settings.configure_reasoning("high"))
                self.assertEqual(settings.config.model_reasoning_effort, "high")
                self.assertEqual(settings.config.model_endpoint, config.model_endpoint)
                self.assertEqual(settings.config.model_name, "keep")
                self.assertEqual(settings.api_key, "synthetic-secret")
                self.assertEqual(load_cli_settings({}, {}, config_path=target, cwd=root).config.model_reasoning_effort, "high")
                self.assertTrue(settings.configure_reasoning("default"))
                self.assertIsNone(load_cli_settings({}, {}, config_path=target, cwd=root).config.model_reasoning_effort)
                save.assert_not_called()
                discover.assert_not_called()
                self.assertNotIn("synthetic-secret", target.read_text())

    def test_reasoning_selector_keeps_current_level_and_cancel_changes_nothing(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config.toml"
            config = CodeAtlasConfig(model_endpoint="https://model.example", model_reasoning_effort="medium")
            settings = ModelSettingsSession(config, target, environ={"CODEATLAS_MODEL_API_KEY": "synthetic-secret"})
            with patch("builtins.input", return_value=""), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO) as output:
                self.assertTrue(settings.configure_reasoning())
            self.assertEqual(settings.config.model_reasoning_effort, "medium")
            self.assertIn("✓ medium", output.getvalue())
            with patch("builtins.input", return_value="6"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO):
                self.assertTrue(settings.configure_reasoning())
            self.assertEqual(settings.config.model_reasoning_effort, "high")
            saved = target.read_bytes()
            for value in ("/cancel", "invalid", "0", "999"):
                with self.subTest(value=value), patch("builtins.input", return_value=value), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO):
                    self.assertFalse(settings.configure_reasoning())
                    self.assertEqual(target.read_bytes(), saved)
                    self.assertEqual(settings.config.model_reasoning_effort, "high")

    def test_reasoning_choices_filter_protocol_constraints_without_network(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config.toml"
            config = CodeAtlasConfig(model_endpoint="https://api.anthropic.com/v1/messages", model_name="claude-sonnet-4-6", model_protocol="anthropic_messages")
            settings = ModelSettingsSession(config, target, environ={"CODEATLAS_MODEL_API_KEY": "synthetic-secret"})
            self.assertEqual([level for level, _ in settings.reasoning_choices()], ["default", "none", "low", "medium", "high"])
            with patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO):
                self.assertFalse(settings.configure_reasoning("ultra"))
            self.assertFalse(target.exists())
            self.assertIsNone(settings.config.model_reasoning_effort)

    def test_numbered_custom_setup_needs_only_connection_key_model_and_enter_to_save(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config.toml"
            with patch("app.cli.model_settings.load_api_key", return_value=None), patch("app.cli.model_settings.save_api_key") as save:
                settings = ModelSettingsSession(CodeAtlasConfig(), target, environ={})
                with patch("builtins.input", side_effect=["5", "https://relay.example/v1", "relay-model", ""]), patch("app.cli.model_settings.PromptSession.prompt", return_value="synthetic-new-key"), patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO) as output:
                    self.assertTrue(settings.configure())
            self.assertEqual(settings.config.model_endpoint, "https://relay.example/v1/chat/completions")
            self.assertEqual(settings.config.model_name, "relay-model")
            self.assertIsNone(settings.config.model_reasoning_effort)
            self.assertEqual(save.call_args.args[-1], "synthetic-new-key")
            self.assertNotIn("synthetic-new-key", output.getvalue())
            self.assertIn("5. Custom relay / local service", output.getvalue())
            self.assertIn("Choose [5]", output.getvalue())
            self.assertIn("Endpoint [Empty]", output.getvalue())
            self.assertIn("Confirm before saving", output.getvalue())

    def test_saved_endpoint_becomes_default_and_replacement_survives_restart(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "config.toml"
            with patch("app.cli.model_settings.load_api_key", return_value=None):
                settings = ModelSettingsSession(CodeAtlasConfig(), target, environ={})
                settings.update({"model_endpoint": "https://first.example/v1", "model_name": "keep"})
                for current, replacement in (("first", "second"), ("second", None)):
                    loaded = load_cli_settings({}, {}, config_path=target, cwd=root)
                    settings = ModelSettingsSession(loaded.config, target, environ={})
                    address = f"https://{replacement}.example/v1" if replacement else ""
                    with patch("builtins.input", side_effect=["", address, "", ""]), patch("app.cli.model_settings.PromptSession.prompt", return_value=""), patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO) as output:
                        self.assertTrue(settings.configure())
                    self.assertIn(f"Endpoint [https://{current}.example/v1/chat/completions]", output.getvalue())
                    self.assertEqual(settings.config.model_endpoint, f"https://{replacement or current}.example/v1/chat/completions")
                    self.assertEqual(settings.config.model_name, "keep")

    def test_explicit_provider_preset_pairs_protocol_and_endpoint(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config.toml"
            with patch("app.cli.model_settings.load_api_key", return_value="old-secret"), patch("app.cli.model_settings.save_api_key") as save:
                settings = ModelSettingsSession(CodeAtlasConfig(model_endpoint="https://api.deepseek.com", model_name="old"), target, environ={})
                with patch("builtins.input", side_effect=["3", "", "claude-test", ""]), patch("app.cli.model_settings.PromptSession.prompt", return_value="synthetic-new-key"), patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO):
                    self.assertTrue(settings.configure())
            self.assertEqual(settings.config.model_protocol, "anthropic_messages")
            self.assertEqual(settings.config.model_endpoint, "https://api.anthropic.com/v1/messages")
            self.assertEqual(save.call_args.args[0], settings.config.model_endpoint)


    def test_unsafe_legacy_endpoint_is_not_displayed_or_preserved(self):
        from app.cli.model_settings import ModelSettingsSession
        for endpoint in ("https://user:synthetic-url-secret@model.example/v1", "https://model.example/v1?key=synthetic-url-secret"):
            with self.subTest(endpoint=endpoint), tempfile.TemporaryDirectory() as directory:
                settings = ModelSettingsSession(CodeAtlasConfig(model_endpoint=endpoint), Path(directory) / "config.toml", environ={})
                with patch("builtins.input", side_effect=["", ""]), patch("app.cli.model_settings.PromptSession.prompt", return_value=""), patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO) as output:
                    self.assertFalse(settings.configure())
                self.assertNotIn("synthetic-url-secret", output.getvalue())
                self.assertFalse(settings.path.exists())

    def test_save_preserves_other_settings_and_never_writes_key(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "config.toml"
            target.write_text('[codeatlas]\nmax_tool_calls = 11\npersist = false\n', encoding="utf-8")
            config = CodeAtlasConfig(model_endpoint="https://model.example/v1", model_name="old")
            with patch("app.cli.model_settings.load_api_key", return_value=None), patch("app.cli.model_settings.save_api_key") as save:
                settings = ModelSettingsSession(config, target, environ={})
                settings.update({"model_endpoint": "https://model.example/v1", "model_name": "new", "api_key": "synthetic-secret"})
            loaded = load_cli_settings({}, {}, config_path=target, cwd=root)
            self.assertEqual(loaded.config.model_name, "new")
            self.assertEqual(loaded.config.max_tool_calls, 11)
            self.assertIsNone(loaded.state_dir)
            self.assertNotIn("synthetic-secret", target.read_text())
            self.assertEqual(save.call_args.args[-1], "synthetic-secret")

    def test_failed_credential_commit_restores_file_and_uses_memory(self):
        from app.cli.model_settings import ModelSettingsSession
        from app.core.credentials import CredentialError
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config.toml"
            original = '[codeatlas]\nmodel_name = "old"\n'
            target.write_text(original)
            with patch("app.cli.model_settings.load_api_key", return_value="old-secret"), patch("app.cli.model_settings.save_api_key", side_effect=CredentialError()):
                settings = ModelSettingsSession(CodeAtlasConfig(model_endpoint="https://model.example"), target, environ={})
                message = settings.update({"model_name": "new", "api_key": "new-secret"})
            self.assertEqual(target.read_text(), original)
            self.assertEqual(settings.config.model_name, "new")
            self.assertEqual(settings.api_key, "new-secret")
            self.assertIn("this session only", message)

    def test_changed_file_and_invalid_payload_leave_everything_unchanged(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config.toml"
            with patch("app.cli.model_settings.load_api_key", return_value=None), patch("app.cli.model_settings.save_api_key") as save:
                settings = ModelSettingsSession(CodeAtlasConfig(), target, environ={})
                target.write_text('[codeatlas]\nmodel_name = "external"\n')
                with self.assertRaises(ValueError):
                    settings.update({"model_endpoint": "https://model.example", "api_key": "hidden"})
                with self.assertRaises(ValueError):
                    settings.update({"model_endpoint": "http://remote.example"})
                save.assert_not_called()
                self.assertIsNone(settings.config.model_endpoint)
                self.assertIn("external", target.read_text())

    def test_identity_change_disables_old_environment_key_and_delete_is_explicit(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            with patch("app.cli.model_settings.load_api_key", return_value=None), patch("app.cli.model_settings.delete_api_key") as delete:
                settings = ModelSettingsSession(CodeAtlasConfig(model_endpoint="https://old.example"), Path(directory) / "config.toml", environ={"CODEATLAS_MODEL_API_KEY": "environment-secret"})
                self.assertEqual(settings.api_key, "environment-secret")
                settings.update({"model_endpoint": "https://new.example"})
                self.assertEqual(settings.api_key, "")
                settings.update({"clear_api_key": True})
                self.assertEqual(settings.api_key, "")
                delete.assert_called_once()

    def test_cancel_and_enter_defaults_do_not_erase_fields_or_echo_key(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config.toml"
            with patch("app.cli.model_settings.load_api_key", return_value="synthetic-secret"), patch("builtins.input", side_effect=["", "", "", "cancel"]), patch("app.cli.model_settings.PromptSession.prompt", return_value=""), patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO) as output:
                settings = ModelSettingsSession(CodeAtlasConfig(model_endpoint="https://model.example", model_name="keep"), target, environ={})
                self.assertFalse(settings.configure())
            self.assertFalse(target.exists())
            self.assertEqual(settings.config.model_name, "keep")
            self.assertNotIn("synthetic-secret", output.getvalue())

    def test_delete_requires_confirmation_and_failed_config_does_not_touch_credentials(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config.toml"
            with patch("app.cli.model_settings.load_api_key", return_value="keep"), patch("app.cli.model_settings.delete_api_key") as delete:
                settings = ModelSettingsSession(CodeAtlasConfig(model_endpoint="https://model.example"), target, environ={})
                with patch("app.cli.model_settings._replace_config", side_effect=OSError()):
                    message = settings.update({"clear_api_key": True})
                delete.assert_not_called()
                self.assertEqual(settings.api_key, "")
                self.assertIn("this session only", message)

    def test_switching_back_loads_only_matching_system_credential(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            def load(endpoint, protocol):
                return "saved-a" if endpoint.startswith("https://a.example/") else None
            with patch("app.cli.model_settings.load_api_key", side_effect=load):
                settings = ModelSettingsSession(CodeAtlasConfig(model_endpoint="https://a.example/v1"), Path(directory) / "config.toml", environ={})
                settings.update({"model_endpoint": "https://b.example/v1"})
                self.assertEqual(settings.api_key, "")
                settings.update({"model_endpoint": "https://a.example/v1"})
                self.assertEqual(settings.api_key, "saved-a")
                self.assertEqual(settings.key_source, "system")

    def test_concurrent_settings_writer_is_rejected_without_file_or_credential_change(self):
        from app.cli.model_settings import ModelSettingsSession, _config_lock
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config.toml"
            settings = ModelSettingsSession(CodeAtlasConfig(), target, environ={})
            with _config_lock(target), patch("app.cli.model_settings.save_api_key") as save:
                with self.assertRaises(ValueError):
                    settings.update({"model_endpoint": "https://model.example", "api_key": "synthetic-key"})
                save.assert_not_called()
            self.assertFalse(target.exists())

    def test_api_key_uses_masked_input_and_cancel_does_not_save(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config.toml"
            settings = ModelSettingsSession(CodeAtlasConfig(), target, environ={})
            with patch("builtins.input", side_effect=["5", "https://model.example"]) as prompt, patch("app.cli.model_settings.PromptSession.prompt", return_value="/cancel") as key_prompt, patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO) as output:
                self.assertFalse(settings.configure())
            self.assertEqual(prompt.call_count, 2)
            self.assertIn("*", output.getvalue())
            self.assertTrue(key_prompt.call_args.kwargs["is_password"])
            self.assertFalse(target.exists())

    def test_enter_keeps_existing_values_and_saved_key_without_model_request(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            config = CodeAtlasConfig(model_endpoint="https://model.example/v1", model_name="keep", model_protocol="openai_responses", model_reasoning_effort="high")
            with patch("app.cli.model_settings.load_api_key", return_value="synthetic-secret"), patch("app.cli.model_settings.discover_models") as discover, patch("app.cli.model_settings.save_api_key") as save, patch("builtins.input", side_effect=["", "", "", ""]), patch("app.cli.model_settings.PromptSession.prompt", return_value=""), patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO):
                settings = ModelSettingsSession(config, Path(directory) / "config.toml", environ={})
                self.assertTrue(settings.configure())
            self.assertEqual(settings.config.model_name, "keep")
            self.assertEqual(settings.config.model_protocol, "openai_responses")
            self.assertEqual(settings.config.model_reasoning_effort, "high")
            self.assertEqual(settings.api_key, "synthetic-secret")
            discover.assert_not_called()
            save.assert_not_called()

    def test_optional_protocol_and_reasoning_commands_preserve_other_fields(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            with patch("app.cli.model_settings.load_api_key", return_value=None), patch("builtins.input", side_effect=["5", "/protocol", "2", "https://relay.example/v1", "/reasoning", "6", "model", ""]), patch("app.cli.model_settings.PromptSession.prompt", return_value=""), patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO):
                settings = ModelSettingsSession(CodeAtlasConfig(), Path(directory) / "config.toml", environ={})
                self.assertTrue(settings.configure())
            self.assertEqual(settings.config.model_protocol, "openai_responses")
            self.assertEqual(settings.config.model_reasoning_effort, "high")
            self.assertEqual(settings.config.model_endpoint, "https://relay.example/v1/responses")

    def test_explicit_model_list_uses_draft_key_and_numbered_selection(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            with patch("app.cli.model_settings.load_api_key", return_value=None), patch("app.cli.model_settings.save_api_key"), patch("app.cli.model_settings.discover_models", return_value={"models": [{"id": "first"}, {"id": "second"}], "truncated": True}) as discover, patch("builtins.input", side_effect=["5", "https://relay.example/v1", "/models", "2", ""]), patch("app.cli.model_settings.PromptSession.prompt", return_value="synthetic-list-key"), patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO) as output:
                settings = ModelSettingsSession(CodeAtlasConfig(), Path(directory) / "config.toml", environ={})
                self.assertTrue(settings.configure())
            self.assertEqual(settings.config.model_name, "second")
            self.assertEqual(discover.call_args.args[1], "synthetic-list-key")
            self.assertEqual(discover.call_args.args[0].model_endpoint, "https://relay.example/v1/chat/completions")
            self.assertIn("List truncated", output.getvalue())
            self.assertNotIn("synthetic-list-key", output.getvalue())

    def test_model_discovery_on_changed_connection_never_uses_old_key(self):
        from app.cli.model_settings import ModelSettingsSession
        from app.models.model_discovery import ModelDiscoveryError
        with tempfile.TemporaryDirectory() as directory:
            with patch("app.cli.model_settings.load_api_key", return_value=None), patch("app.cli.model_settings.discover_models", side_effect=ModelDiscoveryError("authentication_error")) as discover, patch("builtins.input", side_effect=["5", "https://new.example/v1", "/models", "manual-model", ""]), patch("app.cli.model_settings.PromptSession.prompt", return_value=""), patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO) as output:
                settings = ModelSettingsSession(CodeAtlasConfig(model_endpoint="https://old.example/v1", model_name="old"), Path(directory) / "config.toml", environ={"CODEATLAS_MODEL_API_KEY": "old-secret"})
                self.assertTrue(settings.configure())
            self.assertEqual(discover.call_args.args[1], "")
            self.assertEqual(settings.config.model_name, "manual-model")
            self.assertIn("Model list failed", output.getvalue())
            self.assertNotIn("old-secret", output.getvalue())

    def test_single_model_is_default_and_cancel_does_not_save_or_replace_credentials(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / "config.toml"
            with patch("app.cli.model_settings.load_api_key", return_value=None), patch("app.cli.model_settings.save_api_key") as save, patch("app.cli.model_settings.discover_models", return_value={"models": [{"id": "single"}], "truncated": False}), patch("builtins.input", side_effect=["1", "", "/models", "", "cancel"]), patch("app.cli.model_settings.PromptSession.prompt", return_value="new-secret"), patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO) as output:
                settings = ModelSettingsSession(CodeAtlasConfig(), target, environ={})
                self.assertFalse(settings.configure())
            save.assert_not_called()
            self.assertFalse(target.exists())
            self.assertIsNone(settings.config.model_endpoint)
            self.assertIn("single", output.getvalue())
            self.assertNotIn("new-secret", output.getvalue())

    def test_model_discovery_loads_only_saved_key_for_new_connection(self):
        from app.cli.model_settings import ModelSettingsSession
        with tempfile.TemporaryDirectory() as directory:
            def load(endpoint, protocol):
                return "new-connection-secret" if endpoint == "https://new.example/v1/responses" and protocol == "openai_responses" else None
            with patch("app.cli.model_settings.load_api_key", side_effect=load), patch("app.cli.model_settings.discover_models", return_value={"models": [], "truncated": False}) as discover, patch("builtins.input", side_effect=["5", "https://new.example/v1", "/protocol", "2", "/models", "manual", ""]), patch("app.cli.model_settings.PromptSession.prompt", return_value=""), patch("app.cli.model_settings.create_output"), patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO) as output:
                settings = ModelSettingsSession(CodeAtlasConfig(model_endpoint="https://old.example", model_name="old"), Path(directory) / "config.toml", environ={"CODEATLAS_MODEL_API_KEY": "old-environment-secret"})
                self.assertTrue(settings.configure())
            self.assertEqual(discover.call_args.args[1], "new-connection-secret")
            self.assertEqual(settings.api_key, "new-connection-secret")
            self.assertEqual(settings.config.model_name, "manual")
            self.assertIn("No models", output.getvalue())
            self.assertNotIn("new-connection-secret", output.getvalue())
            self.assertNotIn("old-environment-secret", output.getvalue())


class AsyncModelSettingsTests(unittest.IsolatedAsyncioTestCase):
    async def test_real_masked_prompt_inside_terminal_event_loop(self):
        from prompt_toolkit.application import create_app_session, run_in_terminal
        from prompt_toolkit.data_structures import Size
        from prompt_toolkit.input import create_pipe_input
        from prompt_toolkit.output import DummyOutput
        from app.cli.model_settings import ModelSettingsSession

        class RecordingOutput(DummyOutput):
            def get_size(self):
                return Size(rows=24, columns=160)

            def write(self, data):
                rendered.write(data)

            def write_raw(self, data):
                rendered.write(data)

        for key, answers in (("/cancel", ["5", "https://model.example"]),
                             ("synthetic-private-key", ["5", "https://model.example", "model", "cancel"]),
                             ("k" * 4096, ["5", "https://model.example", "model", "cancel"]),
                             ("", ["5", "https://model.example", "model", "cancel"]),
                             ("\x03", ["5", "https://model.example"])):
            with self.subTest(key=bool(key)), tempfile.TemporaryDirectory() as directory, create_pipe_input() as pipe:
                rendered = io.StringIO()
                output = RecordingOutput()
                settings = ModelSettingsSession(CodeAtlasConfig(), Path(directory) / "config.toml", environ={})
                pipe.send_text(key + "\n")
                with create_app_session(input=pipe, output=output), patch("builtins.input", side_effect=answers), \
                        patch("app.cli.model_settings.create_output", return_value=output), \
                        patch("app.cli.model_settings.sys.stderr", new_callable=io.StringIO) as stderr:
                    self.assertFalse(await run_in_terminal(settings.configure))
                self.assertFalse(settings.path.exists())
                self.assertNotIn("synthetic-private-key", rendered.getvalue() + stderr.getvalue())
                if key == "synthetic-private-key":
                    self.assertIn("*" * len(key), rendered.getvalue())
                if len(key) == 4096:
                    self.assertLess(rendered.getvalue().count("*"), 160 * 3)


if __name__ == "__main__":
    unittest.main()
