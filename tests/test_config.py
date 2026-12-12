"""Tests for the TETRAD_* environment parser and the entry point.

Nothing here starts the server: the two ``main()`` cases use a refusal path,
which returns before ``App(config).serve()`` is reached.
"""
from __future__ import annotations

import contextlib
import io
import os
import unittest
from unittest import mock

from tetrad.__main__ import main
from tetrad.config import Config, ConfigError


def from_env(environ: dict[str, str], uid: int = 1) -> Config:
    """Parse a mapping with a fixed uid, so the scope does not depend on who
    runs the tests."""
    with mock.patch("tetrad.config.os.getuid", return_value=uid, create=True):
        return Config.from_env(environ)


class DefaultsTests(unittest.TestCase):
    def test_empty_mapping_as_an_ordinary_account_is_user_scope(self):
        config = from_env({}, uid=1)
        self.assertEqual(config.scope, "user")
        self.assertEqual(config.host, "127.0.0.1")
        self.assertEqual(config.port, 8765)
        self.assertEqual(config.token, "")
        self.assertEqual(config.podman, ["podman"])
        self.assertEqual(config.systemctl, ["systemctl"])
        self.assertEqual(config.journalctl, ["journalctl"])
        self.assertEqual(config.check_ttl, 1800)
        self.assertEqual(config.backup_keep, 100)
        self.assertTrue(config.write_enabled)
        self.assertFalse(config.multi_user)
        self.assertEqual(config.user_runner, ["runuser", "-u"])
        self.assertEqual(config.state_dir.name, "tetrad")
        self.assertTrue(any("containers/systemd" in str(p).replace("\\", "/")
                            for p in config.quadlet_dirs))

    def test_empty_mapping_as_root_is_system_scope(self):
        config = from_env({}, uid=0)
        self.assertEqual(config.scope, "system")
        self.assertEqual(config.state_dir, Config().state_dir)
        self.assertIn("/etc/containers/systemd", [str(p).replace("\\", "/")
                                                  for p in config.quadlet_dirs])
        self.assertIn("/var/lib/tetrad", str(config.state_dir).replace("\\", "/"))

    def test_explicit_scope(self):
        self.assertEqual(from_env({"TETRAD_SCOPE": "system"}, uid=1).scope, "system")
        self.assertEqual(from_env({"TETRAD_SCOPE": "user"}, uid=0).scope, "user")
        self.assertEqual(from_env({"TETRAD_SCOPE": "auto"}, uid=0).scope, "system")

    def test_invalid_scope(self):
        with self.assertRaises(ConfigError):
            from_env({"TETRAD_SCOPE": "rootless"})


class ListenTests(unittest.TestCase):
    def test_host_and_port(self):
        config = from_env({"TETRAD_LISTEN": "127.0.0.1:8819"})
        self.assertEqual((config.host, config.port), ("127.0.0.1", 8819))

    def test_port_only_is_loopback(self):
        config = from_env({"TETRAD_LISTEN": "8819"})
        self.assertEqual((config.host, config.port), ("127.0.0.1", 8819))

    def test_empty_host_is_loopback(self):
        config = from_env({"TETRAD_LISTEN": ":8819"})
        self.assertEqual((config.host, config.port), ("127.0.0.1", 8819))

    def test_ipv6_needs_brackets(self):
        config = from_env({"TETRAD_LISTEN": "[::1]:8765"})
        self.assertEqual((config.host, config.port), ("::1", 8765))

    def test_invalid_ports(self):
        for value in ("127.0.0.1:notaport", "127.0.0.1:0", "127.0.0.1:70000",
                      "127.0.0.1:", "::1:8765"):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                from_env({"TETRAD_LISTEN": value})


class PathTests(unittest.TestCase):
    def test_quadlet_dirs_split_on_pathsep(self):
        # os.pathsep keeps the test honest on both Windows and Linux.
        raw = os.pathsep.join(["/srv/one", "/srv/two"])
        config = from_env({"TETRAD_QUADLET_DIRS": raw})
        self.assertEqual([str(p).replace("\\", "/") for p in config.quadlet_dirs],
                         ["/srv/one", "/srv/two"])

    def test_empty_path_parts_are_dropped(self):
        raw = os.pathsep.join(["/srv/one", "", "/srv/two", " "])
        config = from_env({"TETRAD_QUADLET_DIRS": raw})
        self.assertEqual(len(config.quadlet_dirs), 2)

    def test_state_dir_and_quadlet_bin(self):
        config = from_env({
            "TETRAD_STATE_DIR": "/srv/tetrad-state",
            "TETRAD_QUADLET_BIN": "/opt/quadlet",
        })
        self.assertEqual(str(config.state_dir).replace("\\", "/"), "/srv/tetrad-state")
        self.assertEqual(config.quadlet_bin, "/opt/quadlet")


class CommandTests(unittest.TestCase):
    def test_plain_prefix(self):
        config = from_env({"TETRAD_PODMAN": "/usr/bin/env podman"})
        self.assertEqual(config.podman, ["/usr/bin/env", "podman"])

    def test_quoted_path_with_a_space(self):
        config = from_env({'TETRAD_SYSTEMCTL': '"/opt/my tools/systemctl"'})
        self.assertEqual(config.systemctl, ["/opt/my tools/systemctl"])

    def test_empty_keeps_the_default(self):
        config = from_env({"TETRAD_JOURNALCTL": "", "TETRAD_USER_RUNNER": "  "})
        self.assertEqual(config.journalctl, ["journalctl"])
        self.assertEqual(config.user_runner, ["runuser", "-u"])

    def test_unclosed_quote_is_an_error(self):
        with self.assertRaises(ConfigError):
            from_env({"TETRAD_PODMAN": '"podman'})

    def test_user_runner_prefix(self):
        config = from_env({"TETRAD_USER_RUNNER": "sudo -u"})
        self.assertEqual(config.user_runner, ["sudo", "-u"])


class BooleanTests(unittest.TestCase):
    def test_true_words(self):
        for word in ("1", "true", "yes", "on", "TRUE", " On "):
            with self.subTest(word=word):
                self.assertFalse(from_env({"TETRAD_READ_ONLY": word}).write_enabled)

    def test_false_words(self):
        for word in ("0", "false", "no", "off", ""):
            with self.subTest(word=word):
                self.assertTrue(from_env({"TETRAD_READ_ONLY": word}).write_enabled)

    def test_invalid_boolean(self):
        with self.assertRaises(ConfigError):
            from_env({"TETRAD_READ_ONLY": "maybe"})

    def test_all_users(self):
        config = from_env({"TETRAD_ALL_USERS": "1"})
        self.assertTrue(config.all_users)
        self.assertTrue(config.multi_user)
        self.assertFalse(from_env({"TETRAD_ALL_USERS": "0"}).multi_user)


class ListTests(unittest.TestCase):
    def test_users(self):
        config = from_env({"TETRAD_USERS": "alice, bob=/srv/bob,,"})
        self.assertEqual(config.users, ["alice", "bob=/srv/bob"])
        self.assertTrue(config.multi_user)

    def test_origins_and_registries(self):
        config = from_env({
            "TETRAD_ALLOW_ORIGIN": "https://a.example, https://b.example",
            "TETRAD_INSECURE_REGISTRY": "registry.local:5000,docker.io",
        })
        self.assertEqual(config.allow_origins, ["https://a.example", "https://b.example"])
        self.assertEqual(config.insecure_registries, {"registry.local:5000", "docker.io"})


class IntegerTests(unittest.TestCase):
    def test_values(self):
        config = from_env({"TETRAD_CHECK_TTL": "60", "TETRAD_BACKUP_KEEP": "7"})
        self.assertEqual(config.check_ttl, 60)
        self.assertEqual(config.backup_keep, 7)

    def test_zero_is_allowed(self):
        self.assertEqual(from_env({"TETRAD_CHECK_TTL": "0"}).check_ttl, 0)

    def test_non_ascii_digits_are_not_a_number(self):
        for value in ("\u0666\u0660", "\uff11\uff10"):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                from_env({"TETRAD_CHECK_TTL": value})

    def test_negative_and_junk(self):
        for value in ("-1", "-60"):
            with self.subTest(value=value), self.assertRaises(ConfigError):
                from_env({"TETRAD_CHECK_TTL": value})
        with self.assertRaises(ConfigError):
            from_env({"TETRAD_BACKUP_KEEP": "many"})


class MappingTests(unittest.TestCase):
    def test_a_mapping_wins_over_the_process_environment(self):
        with mock.patch.dict(os.environ, {"TETRAD_TOKEN": "from-the-shell"}, clear=False):
            config = from_env({
                "TETRAD_TOKEN": "from-the-mapping",
                "TETRAD_QUADLET_DIRS": "/srv/quadlets",
                "TETRAD_STATE_DIR": "/srv/state",
            })
        self.assertEqual(config.token, "from-the-mapping")


class EntryPointTests(unittest.TestCase):
    def run_main(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_arguments_are_refused(self):
        code, _, err = self.run_main(["serve"])
        self.assertEqual(code, 2)
        self.assertIn("Tetrad takes no arguments", err)
        self.assertIn("python3 -m tetrad", err)

    def test_public_bind_without_a_token_is_refused(self):
        with mock.patch.dict(os.environ, {"TETRAD_LISTEN": "0.0.0.0:8765",
                                         "TETRAD_TOKEN": ""}, clear=True):
            code, _, err = self.run_main([])
        self.assertEqual(code, 2)
        self.assertIn("TETRAD_TOKEN", err)

    def test_invalid_listen_is_an_error_not_a_traceback(self):
        with mock.patch.dict(os.environ, {"TETRAD_LISTEN": "nonsense"}, clear=True):
            code, _, err = self.run_main([])
        self.assertEqual(code, 2)
        self.assertTrue(err.startswith("error: "), err)
        self.assertIn("TETRAD_LISTEN", err)


if __name__ == "__main__":
    unittest.main()
