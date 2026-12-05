import unittest
from unittest.mock import patch


class CredentialTests(unittest.TestCase):
    def test_normalized_endpoint_identity_isolated_by_protocol_and_host(self):
        from app.core.credentials import credential_target
        first = credential_target("https://model.example/v1/", "openai_chat")
        self.assertEqual(first, credential_target("https://model.example/v1/chat/completions", "openai_chat"))
        self.assertNotEqual(first, credential_target("https://other.example/v1", "openai_chat"))
        self.assertNotEqual(first, credential_target("https://model.example/v1", "openai_responses"))

    def test_load_missing_delete_missing_and_native_error_are_safe(self):
        from app.core.credentials import CredentialError, delete_api_key, load_api_key
        with patch("app.core.credentials._read", return_value=None):
            self.assertIsNone(load_api_key("https://model.example", "openai_chat"))
        with patch("app.core.credentials._delete", return_value=None):
            delete_api_key("https://model.example", "openai_chat")
        with patch("app.core.credentials._read", side_effect=CredentialError()):
            with self.assertRaises(CredentialError) as error:
                load_api_key("https://model.example", "openai_chat")
            self.assertNotIn("model.example", str(error.exception))

    def test_invalid_key_is_rejected_before_native_write(self):
        from app.core.credentials import CredentialError, save_api_key
        with patch("app.core.credentials._write") as write:
            for key in ("", "line\nbreak", "space key", "x" * 2561):
                with self.subTest(key_length=len(key)), self.assertRaises((ValueError, CredentialError)):
                    save_api_key("https://model.example", "openai_chat", key)
            write.assert_not_called()

    def test_non_windows_backend_does_not_write_a_file(self):
        from app.core.credentials import CredentialError, load_api_key
        with patch("app.core.credentials.sys.platform", "linux"), patch("app.core.credentials.import_module", side_effect=ImportError()), self.assertRaises(CredentialError):
            load_api_key("https://model.example", "openai_chat")

    def test_native_backend_selection_read_write_and_idempotent_delete(self):
        from app.core.credentials import credential_target, delete_api_key, load_api_key, save_api_key
        for platform, module in (("linux", "keyring.backends.SecretService"), ("darwin", "keyring.backends.macOS")):
            with self.subTest(platform=platform), patch("app.core.credentials.sys.platform", platform), patch("app.core.credentials.import_module") as load:
                backend = load.return_value.Keyring.return_value
                backend.get_password.return_value = "synthetic-stored-key"
                target = credential_target("https://model.example", "openai_chat")
                self.assertEqual(load_api_key("https://model.example", "openai_chat"), "synthetic-stored-key")
                load.assert_called_with(module)
                backend.get_password.assert_called_once_with(target, "CodeAtlas")
                save_api_key("https://model.example", "openai_chat", "synthetic-new-key")
                backend.set_password.assert_called_once_with(target, "CodeAtlas", "synthetic-new-key")
                delete_api_key("https://model.example", "openai_chat")
                backend.delete_password.assert_called_once_with(target, "CodeAtlas")
                backend.reset_mock()
                backend.get_password.return_value = None
                self.assertIsNone(load_api_key("https://model.example", "openai_chat"))
                delete_api_key("https://model.example", "openai_chat")
                backend.delete_password.assert_not_called()

    def test_unavailable_locked_and_denied_backends_fail_without_secret_details(self):
        from app.core.credentials import CredentialError, delete_api_key, load_api_key, save_api_key
        for action in (load_api_key, delete_api_key, lambda endpoint, protocol: save_api_key(endpoint, protocol, "synthetic-key")):
            for platform in ("linux", "darwin"):
                for failure in (ImportError("private detail"), RuntimeError("locked private detail"), OSError("denied private detail")):
                    with self.subTest(platform=platform, failure=type(failure).__name__), patch("app.core.credentials.sys.platform", platform), patch("app.core.credentials.import_module") as load:
                        backend = load.return_value.Keyring.return_value
                        backend.get_password.side_effect = failure
                        backend.set_password.side_effect = failure
                        with self.assertRaises(CredentialError) as error:
                            action("https://model.example", "openai_chat")
                        self.assertNotIn("private detail", str(error.exception))
                        self.assertIsNone(error.exception.__cause__)

    def test_stored_keys_are_validated_before_use(self):
        from app.core.credentials import CredentialError, load_api_key
        for key in ("", "line\nbreak", "space key", "中文", "x" * 2561, 17):
            with self.subTest(key_type=type(key).__name__), patch("app.core.credentials._read", return_value=key), self.assertRaises(CredentialError):
                load_api_key("https://model.example", "openai_chat")

    def test_unknown_platform_never_loads_a_fallback_backend(self):
        from app.core.credentials import CredentialError, load_api_key
        with patch("app.core.credentials.sys.platform", "unknown"), patch("app.core.credentials.import_module") as load, self.assertRaises(CredentialError):
            load_api_key("https://model.example", "openai_chat")
        load.assert_not_called()


if __name__ == "__main__":
    unittest.main()
