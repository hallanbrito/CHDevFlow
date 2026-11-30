from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts.factory_001_docker_sandbox import (
    CONTAINER_USER,
    IMAGE_DIGESTS,
    IMAGE_REPOSITORY,
    MEMORY_BYTES,
    OUTPUT_LIMIT_BYTES,
    PID_LIMIT,
    TMPFS_DEFAULT_SIZE_BYTES,
    TMPFS_SIZE_BYTES,
    WORKSPACE_TARGET,
    DockerSandbox,
    SandboxError,
    _bounded_process_output,
    _docker_environment,
    _fake_credentials,
    _prepare_workspace,
    _start_bounded_process,
    _validate_container,
    image_reference,
)


class DockerSandboxUnitTests(unittest.TestCase):
    def test_official_images_are_pinned_by_architecture_digest(self):
        amd64, amd64_platform = image_reference("x86_64")
        arm64, arm64_platform = image_reference("aarch64")

        self.assertEqual(amd64_platform, "linux/amd64")
        self.assertEqual(arm64_platform, "linux/arm64")
        self.assertEqual(amd64, f"{IMAGE_REPOSITORY}@{IMAGE_DIGESTS['amd64']}")
        self.assertEqual(arm64, f"{IMAGE_REPOSITORY}@{IMAGE_DIGESTS['arm64']}")
        self.assertTrue(all("@sha256:" in ref for ref in (amd64, arm64)))

    def test_unknown_architecture_fails_closed(self):
        with self.assertRaisesRegex(SandboxError, "sem digest"):
            image_reference("mips")

    def test_docker_client_drops_fake_tokens_and_auth_config(self):
        fake = "FACTORY001-FAKE-CREDENTIAL-NOT-VALID"
        base = {
            "PATH": "/usr/bin",
            "COPILOT_GITHUB_TOKEN": fake,
            "GH_TOKEN": fake,
            "GITHUB_TOKEN": fake,
            "OPENAI_API_KEY": fake,
            "DOCKER_CONTEXT": "untrusted",
        }

        result = _docker_environment(base, "/tmp/empty-docker-config")

        self.assertEqual(result["PATH"], "/usr/bin")
        self.assertEqual(result["DOCKER_CONFIG"], "/tmp/empty-docker-config")
        self.assertNotIn("DOCKER_CONTEXT", result)
        for name in ("COPILOT_GITHUB_TOKEN", "GH_TOKEN", "GITHUB_TOKEN", "OPENAI_API_KEY"):
            self.assertNotIn(name, result)

    def test_remote_docker_daemon_is_rejected(self):
        with self.assertRaisesRegex(SandboxError, "socket Unix"):
            _docker_environment({"DOCKER_HOST": "tcp://example.invalid:2375"}, "/tmp/config")

    def test_workspace_is_readable_but_not_writable_by_container_user(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root) / "workspace"
            workspace.mkdir(mode=0o700)

            _prepare_workspace(workspace)

            self.assertEqual(stat.S_IMODE(workspace.stat().st_mode), 0o555)

    def test_stdout_and_stderr_capture_are_bounded(self):
        process, stdout_reader, stderr_reader = _start_bounded_process(
            [
                sys.executable,
                "-c",
                "import sys; "
                "sys.stdout.write('o' * 1000000); "
                "sys.stderr.write('e' * 1000000)",
            ],
            {"PATH": os.defpath},
        )

        self.assertEqual(process.wait(timeout=5), 0)
        stdout, stderr = _bounded_process_output(stdout_reader, stderr_reader)

        self.assertEqual(len(stdout.encode("utf-8")), OUTPUT_LIMIT_BYTES)
        self.assertEqual(len(stderr.encode("utf-8")), OUTPUT_LIMIT_BYTES)
        self.assertTrue(stdout_reader.truncated)
        self.assertTrue(stderr_reader.truncated)

    def _valid_inspect(self, workspace: Path) -> dict[str, object]:
        image, _ = image_reference("x86_64")
        return {
            "Config": {
                "Image": image,
                "User": CONTAINER_USER,
                "Env": [
                    "HOME=/tmp",
                    "TMPDIR=/var/tmp",
                    "XDG_CACHE_HOME=/var/tmp/.cache",
                    "COPILOT_HOME=/tmp/copilot-home",
                    "COPILOT_AUTO_UPDATE=false",
                ],
            },
            "HostConfig": {
                "Privileged": False,
                "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges=true"],
                "ReadonlyRootfs": True,
                "NetworkMode": "none",
                "PidsLimit": PID_LIMIT,
                "Memory": MEMORY_BYTES,
                "MemorySwap": MEMORY_BYTES,
                "NanoCpus": 1_000_000_000,
                "LogConfig": {"Type": "none", "Config": {}},
                "Tmpfs": {
                    "/tmp": (
                        "rw,nosuid,nodev,noexec,"
                        f"size={TMPFS_DEFAULT_SIZE_BYTES},mode=1777"
                    ),
                    "/var/tmp": (
                        f"rw,exec,nosuid,nodev,size={TMPFS_SIZE_BYTES},mode=1777"
                    ),
                },
            },
            "Mounts": [
                {
                    "Type": "bind",
                    "Source": str(workspace),
                    "Destination": WORKSPACE_TARGET,
                    "RW": False,
                },
            ],
        }

    def test_inspect_accepts_only_the_expected_sandbox_configuration(self):
        with self.subTest("accepted"):
            workspace = Path("/tmp/workspace")
            image, _ = image_reference("x86_64")
            _validate_container(self._valid_inspect(workspace), image, workspace)
            details = self._valid_inspect(workspace)
            details["HostConfig"]["Tmpfs"] = {
                "/tmp": "rw,nosuid,nodev,noexec,size=16m,mode=1777",
                "/var/tmp": "rw,exec,nosuid,nodev,size=1g,mode=1777",
            }
            _validate_container(details, image, workspace)

        cases = (
            ("privileged", {"Privileged": True}),
            ("capabilities", {"CapDrop": []}),
            (
                "seccomp",
                {
                    "SecurityOpt": [
                        "no-new-privileges=true",
                        "seccomp=unconfined",
                    ]
                },
            ),
            ("swap", {"MemorySwap": MEMORY_BYTES * 2}),
            ("container logs", {"LogConfig": {"Type": "json-file", "Config": {}}}),
            (
                "tmpfs flags",
                {
                    "Tmpfs": {
                        "/tmp": "rw,size=16777216,mode=1777",
                        "/var/tmp": "rw,exec,nosuid,nodev,size=1073741824,mode=1777",
                    }
                },
            ),
            (
                "exec cache",
                {
                    "Tmpfs": {
                        "/tmp": "rw,nosuid,nodev,noexec,size=16777216,mode=1777",
                        "/var/tmp": "rw,nosuid,nodev,size=1073741824,mode=1777",
                    }
                },
            ),
            (
                "extra tmpfs",
                {
                    "Tmpfs": {
                        "/tmp": "rw,nosuid,nodev,noexec,size=16777216,mode=1777",
                        "/var/tmp": "rw,exec,nosuid,nodev,size=1073741824,mode=1777",
                        "/var/cache": "rw,exec,nosuid,nodev,size=1073741824,mode=1777",
                    }
                },
            ),
            ("rootfs", {"ReadonlyRootfs": False}),
            ("network", {"NetworkMode": "bridge"}),
            ("pids", {"PidsLimit": 0}),
            ("memory", {"Memory": 0}),
            ("cpu", {"NanoCpus": 0}),
        )
        for label, change in cases:
            with self.subTest(label=label):
                workspace = Path("/tmp/workspace")
                details = self._valid_inspect(workspace)
                details["HostConfig"].update(change)
                with self.assertRaises(SandboxError):
                    _validate_container(
                        details, image_reference("x86_64")[0], workspace
                    )

    def test_inspect_requires_exact_no_new_privileges_value(self):
        workspace = Path("/tmp/workspace")
        image, _ = image_reference("x86_64")
        invalid_options = (
            ["no-new-privileges=false"],
            ["no-new-privileges"],
            ["no-new-privileges=true-extra"],
            ["no-new-privileges=true", "no-new-privileges=true"],
        )
        for options in invalid_options:
            with self.subTest(options=options):
                details = self._valid_inspect(workspace)
                details["HostConfig"]["SecurityOpt"] = options
                with self.assertRaisesRegex(SandboxError, "estritamente"):
                    _validate_container(details, image, workspace)

    def test_inspect_rejects_extra_mounts_and_credential_environment(self):
        workspace = Path("/tmp/workspace")
        image, _ = image_reference("x86_64")
        details = self._valid_inspect(workspace)
        details["Mounts"].append({"Type": "bind", "Source": "/home/user"})
        with self.assertRaisesRegex(SandboxError, "somente o bind do workspace"):
            _validate_container(details, image, workspace)

        details = self._valid_inspect(workspace)
        details["Config"]["Env"].append("COPILOT_GITHUB_TOKEN=fake")
        with self.assertRaisesRegex(SandboxError, "Credencial"):
            _validate_container(details, image, workspace)

        details = self._valid_inspect(workspace)
        details["Config"]["Env"][1] = "TMPDIR=/tmp"
        with self.assertRaisesRegex(SandboxError, "ambiente"):
            _validate_container(details, image, workspace)

        details = self._valid_inspect(workspace)
        details["Config"]["Env"][2] = "XDG_CACHE_HOME=/tmp/.cache"
        with self.assertRaisesRegex(SandboxError, "ambiente"):
            _validate_container(details, image, workspace)

    def test_missing_docker_blocks_before_any_execution(self):
        with patch("scripts.factory_001_docker_sandbox.shutil.which", return_value=None):
            with DockerSandbox() as sandbox:
                with self.assertRaisesRegex(SandboxError, "sem fallback"):
                    sandbox.preflight()

    def test_invalid_daemon_endpoint_cleans_temporary_config(self):
        with patch(
            "scripts.factory_001_docker_sandbox.tempfile.TemporaryDirectory"
        ) as temporary_directory:
            temporary_directory.return_value.name = "/tmp/empty-docker-config"
            sandbox = DockerSandbox()
            with patch.dict(os.environ, {"DOCKER_HOST": "tcp://example.invalid:2375"}):
                with self.assertRaisesRegex(SandboxError, "socket Unix"):
                    sandbox.__enter__()

            temporary_directory.return_value.cleanup.assert_called_once()
            self.assertIsNone(sandbox._docker_config)


@unittest.skipUnless(
    os.environ.get("CH_FACTORY001_DOCKER_INTEGRATION") == "1",
    "A prova real exige daemon Docker Linux; habilitada no job dedicado de CI.",
)
class DockerSandboxIntegrationTests(unittest.TestCase):
    def test_official_cli_and_negative_sandbox_controls(self):
        from scripts.factory_001_docker_sandbox import run_acceptance

        with DockerSandbox(extra_environment=_fake_credentials()) as sandbox:
            evidence = run_acceptance(sandbox)

        print("FACTORY001_DOCKER_EVIDENCE " + json.dumps(evidence, sort_keys=True))
        self.assertEqual(evidence["status"], "PASS")
        self.assertEqual(
            evidence["credentials"],
            {
                "real_values_supplied": False,
                "fake_values_injected_for_filter_test": True,
                "known_credential_variables_forwarded": 0,
                "scope": "Apenas variáveis conhecidas; não é inventário do host.",
            },
        )
        self.assertEqual(evidence["model_calls_initiated"], 0)
        self.assertIn("não é telemetria", evidence["model_call_scope"])
        self.assertEqual(
            evidence["output_capture"]["limit_bytes_per_stream"], OUTPUT_LIMIT_BYTES
        )
        self.assertEqual(evidence["output_capture"]["container_log_driver"], "none")
        self.assertTrue(evidence["timeout_container_removed"])
        self.assertTrue(evidence["cancelled_container_started"])
        self.assertTrue(evidence["cancelled_container_stopped"])
        self.assertTrue(evidence["cancelled_container_removed"])


if __name__ == "__main__":
    unittest.main()
