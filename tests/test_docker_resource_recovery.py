from copy import deepcopy
import json
import sys
import unittest
from unittest.mock import patch

from app.execution.docker import DockerBackend
from app.execution.process import ProcessResult


IMAGE = "sha256:" + "a" * 64
IDENTIFIER = "c" * 64
RESOURCE = {
    "kind": "docker_container", "name": "codeatlas-" + "b" * 32,
    "container_id": IDENTIFIER, "image": IMAGE,
    "labels": {"codeatlas.managed-by": "codeatlas", "codeatlas.owner": "d" * 64, "codeatlas.operation": "operation-one", "codeatlas.session": "session-one"},
}


def inspected(resource=RESOURCE):
    return {"Id": resource["container_id"] or IDENTIFIER, "Name": "/" + resource["name"], "Image": resource["image"], "Config": {"Image": resource["image"], "Labels": dict(resource["labels"])}, "State": {"Status": "running", "OOMKilled": False, "ExitCode": 0, "Error": ""}}


def response(container):
    return ProcessResult(0, json.dumps([container]).encode())


class DockerResourceRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.backend = DockerBackend(IMAGE, executable=sys.executable)

    def test_all_resource_identity_fields_and_labels_must_match_before_delete(self):
        variants = [("Name", "/codeatlas-" + "e" * 32), ("Id", "f" * 64), ("Image", "sha256:" + "e" * 64), ("Config.Image", "python:latest")]
        variants.extend(("Config.Labels." + key, "different") for key in RESOURCE["labels"])
        for field, value in variants:
            container = inspected()
            keys = field.split(".") if not field.startswith("Config.Labels.") else ["Config", "Labels", field[len("Config.Labels."):]]
            target = container
            for key in keys[:-1]:
                target = target[key]
            target[keys[-1]] = value
            with self.subTest(field=field), patch.object(DockerBackend, "_call", return_value=response(container)) as call:
                result = self.backend.cleanup_resource(deepcopy(RESOURCE))
                self.assertEqual(result["status"], "conflict")
                self.assertFalse(result["cleanup_confirmed"])
                self.assertTrue(all(arguments[1] == "container" for arguments, _ in call.call_args_list))

    def test_confirmed_cleanup_rechecks_identity_then_deletes_only_full_id(self):
        with patch.object(DockerBackend, "_call", side_effect=[response(inspected()), response(inspected()), ProcessResult(0, b"")]) as call:
            result = self.backend.cleanup_resource(deepcopy(RESOURCE))
        self.assertEqual(result, {"status": "cleaned", "cleanup_confirmed": True})
        commands = [arguments[1:] for arguments, _ in call.call_args_list]
        self.assertEqual(commands, [("container", "inspect", IDENTIFIER), ("container", "inspect", IDENTIFIER), ("rm", "--force", "--volumes", IDENTIFIER)])

    def test_inherited_oci_labels_are_allowed_but_extra_managed_labels_are_rejected(self):
        container = inspected()
        container["Config"]["Labels"]["org.opencontainers.image.title"] = "trusted runtime"
        with patch.object(DockerBackend, "_call", side_effect=[response(container), response(container), ProcessResult(0, b"")]):
            self.assertEqual(self.backend.cleanup_resource(deepcopy(RESOURCE))["status"], "cleaned")
        container["Config"]["Labels"]["codeatlas.unexpected"] = "unknown"
        with patch.object(DockerBackend, "_call", return_value=response(container)) as call:
            self.assertEqual(self.backend.cleanup_resource(deepcopy(RESOURCE))["status"], "conflict")
            self.assertEqual(call.call_count, 1)

    def test_identity_changes_between_inspection_and_deletion_block_cleanup(self):
        changed = inspected()
        changed["Config"]["Labels"]["codeatlas.session"] = "other-session"
        with patch.object(DockerBackend, "_call", side_effect=[response(inspected()), response(changed)]) as call:
            result = self.backend.cleanup_resource(deepcopy(RESOURCE))
        self.assertEqual(result["status"], "conflict")
        self.assertFalse(result["cleanup_confirmed"])
        self.assertEqual(call.call_count, 2)

    def test_initial_name_can_discover_full_id_but_cannot_authorize_late_container_cleanup(self):
        resource = {**RESOURCE, "container_id": None}
        with patch.object(DockerBackend, "_call", return_value=response(inspected())):
            found = self.backend.inspect_resource(resource)
            cleanup = self.backend.cleanup_resource(resource)
        self.assertEqual(found["status"], "present")
        self.assertEqual(found["resource"]["container_id"], IDENTIFIER)
        self.assertEqual(cleanup["status"], "conflict")
        self.assertFalse(cleanup["cleanup_confirmed"])

    def test_unknown_id_absence_cannot_confirm_cleanup_of_a_late_create_request(self):
        with patch.object(DockerBackend, "_call", side_effect=[ProcessResult(1, b"not found"), ProcessResult(0, b"")]):
            result = self.backend.cleanup_resource({**RESOURCE, "container_id": None})
        self.assertEqual(result["status"], "unknown")
        self.assertFalse(result["cleanup_confirmed"])
        self.assertEqual(result["error"]["code"], "resource_identity_unconfirmed")

    def test_shared_cleanup_keeps_unknown_id_absence_pending_then_allows_full_id_recovery(self):
        resource = {**RESOURCE, "container_id": None}
        with patch.object(DockerBackend, "_call", side_effect=[ProcessResult(1, b"not found"), ProcessResult(0, b"")]):
            missing = self.backend._cleanup_resource("fixture", resource, deadline=12345.0)
        self.assertEqual(missing["status"], "unknown")
        self.assertFalse(missing["cleanup_confirmed"])
        with patch.object(DockerBackend, "_call", return_value=response(inspected())):
            found = self.backend.inspect_resource(resource)
        self.assertEqual(found["status"], "present")
        self.assertEqual(found["resource"]["container_id"], IDENTIFIER)
        with patch.object(DockerBackend, "_call", side_effect=[response(inspected()), response(inspected()), ProcessResult(0, b"")]):
            cleaned = self.backend.cleanup_resource(found["resource"])
        self.assertEqual(cleaned, {"status": "cleaned", "cleanup_confirmed": True})

    def test_shared_cleanup_confirms_absence_only_for_a_fixed_full_id(self):
        with patch.object(DockerBackend, "_call", side_effect=[ProcessResult(1, b"not found"), ProcessResult(0, b"")]):
            result = self.backend._cleanup_resource("fixture", deepcopy(RESOURCE), deadline=12345.0)
        self.assertEqual(result, {"status": "absent", "cleanup_confirmed": True})

    def test_absence_requires_successful_exact_resource_listing(self):
        for resource in (RESOURCE, {**RESOURCE, "container_id": None}):
            with self.subTest(resource=resource), patch.object(DockerBackend, "_call", side_effect=[ProcessResult(1, b"not found"), ProcessResult(0, b"")]) as call:
                found = self.backend.inspect_resource(resource)
            self.assertEqual(found["status"], "absent")
            selector = call.call_args_list[-1].args[-1]
            self.assertEqual(selector, "id=" + IDENTIFIER if resource["container_id"] else "name=^/" + RESOURCE["name"] + "$")
        with patch.object(DockerBackend, "_call", return_value=ProcessResult(None, b"", "timeout")):
            self.assertEqual(self.backend.inspect_resource(RESOURCE)["status"], "unavailable")

    def test_invalid_resource_does_not_contact_docker(self):
        for field, value in (("container_id", "short"), ("name", "another-container"), ("image", "python:latest"), ("labels", {})):
            with self.subTest(field=field), patch.object(DockerBackend, "_call") as call:
                result = self.backend.cleanup_resource({**RESOURCE, field: value})
                self.assertEqual(result["status"], "conflict")
                call.assert_not_called()

    def test_diagnostic_failure_still_attempts_cleanup_with_same_bounded_deadline(self):
        calls = []

        def call(config, *arguments, **options):
            calls.append((arguments, options))
            if len(calls) == 1:
                raise OSError("diagnostic transport failure")
            return response(inspected()) if arguments[0] == "container" else ProcessResult(0, b"")

        with patch.object(DockerBackend, "_call", side_effect=call):
            with self.assertRaises(OSError):
                self.backend._finalize_resource("fixture", deepcopy(RESOURCE))
        self.assertEqual(calls[-1][0], ("rm", "--force", "--volumes", IDENTIFIER))
        self.assertLess(calls[0][1]["deadline"], calls[-1][1]["deadline"])
        self.assertEqual(len({options["deadline"] for _, options in calls[1:]}), 1)
        self.assertTrue(all("cancelled" not in options for _, options in calls))

    def test_diagnostic_timeout_reserves_eight_seconds_for_cleanup(self):
        clock = [100.0]
        calls = []

        def call(config, *arguments, **options):
            calls.append((arguments, options))
            if len(calls) == 1:
                clock[0] = options["deadline"]
                return ProcessResult(None, b"", "timeout")
            return response(inspected()) if arguments[0] == "container" else ProcessResult(0, b"")

        with patch("app.execution.docker.time.monotonic", side_effect=lambda: clock[0]), patch.object(DockerBackend, "_call", side_effect=call):
            inspected_result, cleanup = self.backend._finalize_resource("fixture", deepcopy(RESOURCE))
        self.assertEqual(inspected_result["status"], "unavailable")
        self.assertTrue(cleanup["cleanup_confirmed"])
        self.assertEqual(calls[0][1]["deadline"], 102.0)
        self.assertEqual(calls[-1][1]["deadline"], 110.0)
        self.assertEqual(calls[-1][0], ("rm", "--force", "--volumes", IDENTIFIER))


if __name__ == "__main__":
    unittest.main()
