"""Registry configuration and failure handling, without external downloads."""

import base64
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("registry_setup", ROOT / "registry/setup.py")
setup = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(setup)


class RegistryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="scfw registry test ")
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name)
        self.project = self.directory / "project"
        self.project.mkdir()
        self.env = {
            **os.environ, "INPUT_PACKAGE_MANAGER": "npm", "INPUT_VERSION": "latest",
            "INPUT_DD_SITE": "app.datadoghq.com", "INPUT_SAT": "test-sat",
            "INPUT_WORKING_DIRECTORY": str(self.project), "RUNNER_TEMP": str(self.directory),
        }
        for name in ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT"):
            path = self.directory / name
            path.touch()
            self.env[name] = str(path)
        self.patch = patch.dict(os.environ, self.env, clear=True)
        self.patch.start()
        self.addCleanup(self.patch.stop)

    def configure(self, manager, sat="test-sat", env=None, version=None):
        with patch.object(setup, "run") as command:
            values, url = setup.configure(
                manager, "https://app.datadoghq.com", sat, self.directory,
                self.project, self.directory / manager, {} if env is None else env,
                version=version,
            )
        return values, url, command

    def decode_token(self, header):
        tokens = [part for part in header.split() if part.startswith("scfw/")]
        self.assertEqual(len(tokens), 1, header)
        encoded = tokens[0].removeprefix("scfw/")
        self.assertLessEqual(len(encoded), setup.MAX_METADATA_PAYLOAD_BYTES)
        raw = base64.b64decode(encoded.encode("ascii"), validate=True)
        self.assertEqual(base64.b64encode(raw).decode("ascii"), encoded)
        return json.loads(raw.decode("utf-8"))

    def test_npm_credentials_are_path_scoped_and_not_in_configuration(self):
        for manager in ("npm", "pnpm", "bun"):
            with self.subTest(manager=manager):
                values, url, _ = self.configure(manager)
                config = Path(values["NPM_CONFIG_USERCONFIG"])
                self.assertEqual(url, "https://app.datadoghq.com/api/v2/scfw/registry/npm/")
                self.assertIn("//app.datadoghq.com/api/v2/scfw/registry/npm/:_authToken=${SCFW_REGISTRY_SAT}", config.read_text())
                self.assertNotIn("test-sat", config.read_text())
                self.assertEqual(config.stat().st_mode & 0o777, 0o600)
                self.assertEqual(values["NPM_CONFIG_REGISTRY"], url)

    def test_yarn_berry_uses_native_per_registry_credentials(self):
        values, url, command = self.configure("yarn")
        self.assertEqual(command.call_count, 3)
        args = [call.args[0] for call in command.call_args_list]
        self.assertIn("npmRegistries[\"//app.datadoghq.com/api/v2/scfw/registry/npm\"].npmAuthToken", args[-1])
        self.assertEqual(args[-1][-1], "${SCFW_REGISTRY_SAT}")
        self.assertEqual(values["YARN_NPM_REGISTRY_SERVER"], url.rstrip("/"))
        self.assertNotIn("YARN_NPM_AUTH_TOKEN", values)

    def test_python_uses_basic_proxy_and_encodes_password(self):
        for manager, key in (("pip", "PIP_INDEX_URL"), ("uv", "UV_DEFAULT_INDEX")):
            with self.subTest(manager=manager):
                values, url, _ = self.configure(manager, sat="test:@/#%")
                self.assertEqual(url, "https://app.datadoghq.com/api/v2/scfw/registry/pypi-proxy/simple/")
                self.assertIn("__token__:test%3A%40%2F%23%25@", values[key])
                self.assertEqual(values["PIP_EXTRA_INDEX_URL" if manager == "pip" else "UV_EXTRA_INDEX_URL"], "")

    def test_poetry_configures_install_source_and_separate_auth(self):
        values, url, command = self.configure("poetry")
        self.assertEqual(command.call_args.args[0][1:], ["source", "add", "--priority=primary", "scfw", url])
        self.assertEqual(values["POETRY_HTTP_BASIC_SCFW_PASSWORD"], "test-sat")
        self.assertNotIn("test-sat", str(command.call_args.args))

    def test_bootstrap_does_not_inherit_credentials_or_registry_overrides(self):
        with patch.dict(os.environ, {
            "SCFW_REGISTRY_SAT": "old", "PIP_INDEX_URL": "old",
            "PIP_USER_AGENT_USER_DATA": "old", "npm_config_registry": "old",
            "NPM_CONFIG_USER_AGENT": "old", "PNPM_CONFIG_USER_AGENT": "old",
            "YARN_NPM_AUTH_TOKEN": "old", "RUNNER_NAME": "github-runner-1",
            "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": "DataDog/demo",
        }):
            env = setup.bootstrap_environment()
        self.assertNotIn("INPUT_SAT", env)
        self.assertNotIn("SCFW_REGISTRY_SAT", env)
        self.assertNotIn("PIP_INDEX_URL", env)
        self.assertNotIn("PIP_USER_AGENT_USER_DATA", env)
        self.assertNotIn("npm_config_registry", env)
        self.assertNotIn("NPM_CONFIG_USER_AGENT", env)
        self.assertNotIn("PNPM_CONFIG_USER_AGENT", env)
        self.assertNotIn("YARN_NPM_AUTH_TOKEN", env)
        self.assertEqual(env["RUNNER_NAME"], "github-runner-1")
        self.assertEqual(env["GITHUB_SERVER_URL"], "https://github.com")
        self.assertEqual(env["GITHUB_REPOSITORY"], "DataDog/demo")

    def test_all_clients_are_installed_into_private_directory(self):
        for manager, version, package in (
            ("npm", "latest", "npm@latest"), ("pnpm", "10.0.0", "pnpm@10.0.0"),
            ("yarn", "4.9.2", "@yarnpkg/cli-dist@4.9.2"),
            ("bun", "latest", "bun@latest"), ("pip", "25.1", "pip==25.1"),
            ("uv", "latest", "uv"), ("poetry", "latest", "poetry"),
        ):
            with self.subTest(manager=manager, version=version):
                with patch.object(setup, "run", return_value="1.0.0") as command:
                    binary_path, _ = setup.install(manager, version, self.directory, {})
                commands = [call.args[0] for call in command.call_args_list]
                self.assertIn(package, commands[-2])
                self.assertEqual(commands[-1], [str(binary_path / manager), "--version"])
                if manager in setup.JS_MANAGERS:
                    self.assertEqual("--ignore-scripts" in commands[0], manager not in ("bun", "pnpm"))

    def test_python_versions_reach_installer_unchanged(self):
        (self.project / "pyproject.toml").write_text('[project]\nname = "fixture-project"\n')
        for manager in ("pip", "uv", "poetry"):
            for version in ("latest", "25.1", "26.1", "1", "1.2.3.4", "2!1.2",
                            "1.2rc1", "1.2.post1", "1.2.dev1", "1.2+local.1",
                            "v1.2", "1.2-rc.1", "1.2_rev2"):
                with self.subTest(manager=manager, version=version):
                    with patch.dict(os.environ, INPUT_PACKAGE_MANAGER=manager, INPUT_VERSION=version):
                        with patch.object(setup, "install", side_effect=RuntimeError("installer reached")) as install:
                            with self.assertRaisesRegex(RuntimeError, "installer reached"):
                                setup.main()
                            self.assertEqual(install.call_args.args[:2], (manager, version))

    def test_invalid_python_versions_are_rejected_before_installation(self):
        for manager in ("pip", "uv", "poetry"):
            for version in ("", "1..2", "1.2.invalid", ">=25.1", "25.*", "25.1,!=25.1.1",
                            "25.1 --extra-index-url=https://example.com", "25.1\nINJECT=1",
                            "25.1 @ https://example.com", "25.1+"):
                with self.subTest(manager=manager, version=version):
                    with patch.dict(os.environ, INPUT_PACKAGE_MANAGER=manager, INPUT_VERSION=version):
                        with patch.object(setup, "install") as install, self.assertRaises(ValueError):
                            setup.main()
                        install.assert_not_called()
        for name in ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT"):
            self.assertEqual(Path(self.env[name]).read_text(), "")

    def test_two_component_javascript_versions_are_still_rejected(self):
        for manager in ("npm", "pnpm", "yarn", "bun"):
            with self.subTest(manager=manager):
                with patch.dict(os.environ, INPUT_PACKAGE_MANAGER=manager, INPUT_VERSION="25.1"):
                    with patch.object(setup, "install") as install, self.assertRaises(ValueError):
                        setup.main()
                    install.assert_not_called()

    def test_yarn_classic_is_rejected_before_installation(self):
        for version in ("0.27.5", "1.22.22"):
            with self.subTest(version=version), patch.dict(os.environ, INPUT_PACKAGE_MANAGER="yarn", INPUT_VERSION=version):
                with patch.object(setup, "install") as install, self.assertRaisesRegex(ValueError, "Yarn Classic is not supported"):
                    setup.main()
                install.assert_not_called()
        self.assertEqual(Path(self.env["GITHUB_ENV"]).read_text(), "")

    def test_site_normalization_and_rejection(self):
        self.assertEqual(setup.registry_origin("app.datadoghq.com"), "https://app.datadoghq.com")
        self.assertEqual(setup.registry_origin("https://APP.datadoghq.eu/"), "https://app.datadoghq.eu")
        for site in ("http://example.com", "https://user:pass@example.com", "example.com/path",
                     "example.com?query", "example.com#fragment", "example.com\nINJECT=1", "", "host:99999"):
            with self.subTest(site=site), self.assertRaises(ValueError):
                setup.registry_origin(site)

    def test_invalid_inputs_do_not_install_or_publish(self):
        for key, value in (("INPUT_SAT", ""), ("INPUT_SAT", "a\nb"),
                           ("INPUT_PACKAGE_MANAGER", "npm,pip"), ("INPUT_VERSION", "--evil"),
                           ("INPUT_DD_SITE", "https://token@example.com")):
            with self.subTest(key=key, value=value), patch.dict(os.environ, {key: value}):
                with patch.object(setup, "install") as install, self.assertRaises(ValueError):
                    setup.main()
                install.assert_not_called()
        for name in ("GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT"):
            self.assertEqual(Path(self.env[name]).read_text(), "")

    def test_failed_install_does_not_publish_partial_configuration(self):
        with patch.object(setup, "install", side_effect=RuntimeError("download failed")):
            with self.assertRaises(RuntimeError):
                setup.main()
        self.assertEqual(Path(self.env["GITHUB_ENV"]).read_text(), "")
        self.assertEqual(Path(self.env["GITHUB_PATH"]).read_text(), "")

    def test_poetry_rejects_existing_alternate_sources_before_install(self):
        (self.project / "pyproject.toml").write_text('[[tool.poetry.source]]\nname = "private"\nurl = "https://private.example/simple/"\n')
        with patch.dict(os.environ, INPUT_PACKAGE_MANAGER="poetry"), patch.object(setup, "install") as install:
            with self.assertRaisesRegex(ValueError, "Reconcile existing Poetry sources"):
                setup.main()
        install.assert_not_called()

    def test_report_metadata_encodes_ci_context_and_omits_missing_or_invalid_fields(self):
        ci_env = {
            "RUNNER_NAME": "GitHub Actions 4",
            "GITHUB_SERVER_URL": "https://github.com/",
            "GITHUB_REPOSITORY": "/DataDog/supply-chain-firewall-action/",
        }
        project = self.directory / "my project \U0001f5ff"
        executable = self.directory / "bin" / "npm"
        token = setup.report_metadata_token(project, executable, ci_env)
        self.assertEqual(self.decode_token(token), {
            "hostname": "GitHub Actions 4",
            "cwd": str(project),
            "executable": str(executable),
            "repository_url": "https://github.com/DataDog/supply-chain-firewall-action",
        })

        # Missing env vars omit optional fields rather than sending empty strings.
        minimal = setup.report_metadata_token(self.project, executable, {"GITHUB_SERVER_URL": "https://github.com"})
        self.assertEqual(self.decode_token(minimal), {
            "cwd": str(self.project),
            "executable": str(executable),
        })

        # Control characters, blank values, credentials in server URL, and oversized fields are dropped.
        bad_env = {
            "RUNNER_NAME": "bad\nrunner",
            "GITHUB_SERVER_URL": "https://user:secret@github.com",
            "GITHUB_REPOSITORY": "DataDog/repo",
        }
        self.assertEqual(
            setup.report_metadata_token("   ", "\x00/bin/npm", bad_env),
            "",
        )
        for bad_server, bad_repo in (
            ("file:///tmp", "DataDog/repo"),
            ("https://github.com?token=secret", "DataDog/repo"),
            ("https://github.com#frag", "DataDog/repo"),
            ("https://github.com", "DataDog/../secret"),
            ("https://github.com", "DataDog\\repo"),
        ):
            with self.subTest(server=bad_server, repo=bad_repo):
                token = setup.report_metadata_token(
                    self.project, executable,
                    {"GITHUB_SERVER_URL": bad_server, "GITHUB_REPOSITORY": bad_repo},
                )
                self.assertNotIn("repository_url", self.decode_token(token))

    def test_report_metadata_enforces_field_and_payload_byte_limits(self):
        over_hostname = "h" * 256
        over_utf8_hostname = "\u00e9" * 128  # 256 UTF-8 bytes
        for hostname in (over_hostname, over_utf8_hostname):
            token = setup.report_metadata_token(
                self.project, self.directory / "npm", {"RUNNER_NAME": hostname},
            )
            self.assertNotIn("hostname", self.decode_token(token))

        # Combined fields that each fit under 2048 bytes can exceed the 4096-byte Base64 cap.
        long_cwd = "/" + "c" * 2000
        long_exec = "/" + "e" * 2000
        long_repo = "DataDog/" + "r" * 1900
        token = setup.report_metadata_token(
            long_cwd, long_exec,
            {"RUNNER_NAME": "runner-1", "GITHUB_SERVER_URL": "https://github.com", "GITHUB_REPOSITORY": long_repo},
        )
        decoded = self.decode_token(token)
        self.assertEqual(decoded["hostname"], "runner-1")
        self.assertEqual(decoded["repository_url"], f"https://github.com/{long_repo}")
        self.assertNotIn("cwd", decoded)

    def test_clients_configure_metadata_without_leaking_credentials(self):
        ci_env = {
            "RUNNER_NAME": "runner-42",
            "GITHUB_SERVER_URL": "https://github.com",
            "GITHUB_REPOSITORY": "DataDog/demo",
        }
        expected = {
            "hostname": "runner-42",
            "cwd": str(self.project),
            "repository_url": "https://github.com/DataDog/demo",
        }

        npm_values, _, _ = self.configure("npm", env=ci_env, version="12.2.3")
        self.assertEqual(self.decode_token(npm_values["NPM_CONFIG_USER_AGENT"]),
                         {**expected, "executable": str(self.directory / "npm")})
        self.assertNotIn("test-sat", npm_values["NPM_CONFIG_USER_AGENT"])

        pnpm_values, _, _ = self.configure("pnpm", env=ci_env, version="12.29.0")
        self.assertTrue(pnpm_values["PNPM_CONFIG_USER_AGENT"].startswith("pnpm/12.29.0 "))
        self.assertEqual(self.decode_token(pnpm_values["PNPM_CONFIG_USER_AGENT"]),
                         {**expected, "executable": str(self.directory / "pnpm")})
        self.assertNotIn("test-sat", pnpm_values["PNPM_CONFIG_USER_AGENT"])

        pip_values, _, _ = self.configure("pip", env=ci_env, version="pip 26.3.1")
        pip_user_data = pip_values["PIP_USER_AGENT_USER_DATA"]
        self.assertEqual(pip_user_data, pip_user_data.strip())
        # Verify the token stays whitespace-delimited inside pip's JSON User-Agent string.
        simulated_pip_ua = "pip/26.3.1 " + json.dumps({"user_data": pip_user_data}, separators=(",", ":"))
        self.assertEqual(self.decode_token(simulated_pip_ua),
                         {**expected, "executable": str(self.directory / "pip")})
        self.assertNotIn("test-sat", pip_user_data)

        for manager in ("yarn", "bun", "uv", "poetry"):
            with self.subTest(manager=manager):
                values, _, _ = self.configure(manager, env=ci_env, version="1.0.0")
                self.assertNotIn("NPM_CONFIG_USER_AGENT", values)
                self.assertNotIn("PNPM_CONFIG_USER_AGENT", values)
                self.assertNotIn("PIP_USER_AGENT_USER_DATA", values)


if __name__ == "__main__":
    unittest.main()
