"""Checks on the unit file install.sh generates.

systemd does not unquote path settings: ``WorkingDirectory="/opt/tetrad"`` is a
unit that will not load, while ``Environment="TETRAD_STATE_DIR=/a b"`` is fine.
These tests render the unit the way the installer renders it and inspect the
result, so a quoted path cannot be committed again.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
INSTALL = ROOT / "install.sh"
BASH = shutil.which("bash")

UNIT_BLOCK = re.compile(r'^cat >"\$UNIT" <<EOF\n(.*?)^EOF$', re.M | re.S)
MANIFEST_FN = re.compile(r"^load_manifest\(\) \{\n(.*?)^\}$", re.M | re.S)
VERSION_FN = re.compile(r"^read_version\(\) \{\n(.*?)^\}$", re.M | re.S)
NORMALISE_FN = re.compile(r"^normalise_tree\(\) \{\n(.*?)^\}$", re.M | re.S)
GUARD_BLOCK = re.compile(
    r"^if grep -qE .*WorkingDirectory.*?\n(.*?)^fi$", re.M | re.S)

SAMPLE = {
    "UNIT": "",  # filled in by the test
    "PREFIX": "/opt/tetrad",
    "STATE": "/var/lib/tetrad",
    "LISTEN": "127.0.0.1:8765",
    "ALL_USERS": "1",
    "ALLOW_LINE": "",
    "ENVLINE": "EnvironmentFile=-/etc/tetrad.env",
    "PYTHON_BIN": "/usr/bin/python3",
    "WANTED_BY": "multi-user.target",
    "TETRAD_SCOPE_VALUE": "system",
}


@unittest.skipUnless(BASH, "bash is not available")
class GeneratedUnit(unittest.TestCase):
    def run_block(self, source: str, path: str, extra_env: dict[str, str] | None = None,
                  prelude: str = "") -> str:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp, "block.sh")
            script.write_text(prelude + source, encoding="utf-8")
            env = {"PATH": os.environ.get("PATH", "")}
            env.update({k: v for k, v in SAMPLE.items() if k != "UNIT"})
            env["UNIT"] = path
            env.update(extra_env or {})
            result = subprocess.run([BASH, str(script)], capture_output=True, text=True,
                                    env=env)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

    def render(self) -> str:
        block = UNIT_BLOCK.search(INSTALL.read_text(encoding="utf-8"))
        self.assertIsNotNone(block, "the unit template moved; update this test")
        with tempfile.TemporaryDirectory() as tmp:
            unit = Path(tmp, "tetrad.service")
            self.run_block(block.group(0), str(unit))
            return unit.read_text(encoding="utf-8")

    def test_path_settings_carry_no_quotes(self):
        for line in self.render().splitlines():
            if line.startswith(("WorkingDirectory=", "EnvironmentFile=",
                                "ReadWritePaths=", "StateDirectory=")):
                self.assertNotIn('"', line,
                                 f"systemd would read the quotes as part of the path: {line}")

    def test_environment_values_may_be_quoted(self):
        # Here systemd parses the quotes itself, and they are what keeps a path
        # with a space intact.
        lines = [line for line in self.render().splitlines()
                 if line.startswith("Environment=\"")]
        self.assertTrue(lines)
        self.assertIn('Environment="TETRAD_SCOPE=system"', lines)

    def test_the_exec_line_runs_the_module(self):
        exec_line = next(line for line in self.render().splitlines()
                         if line.startswith("ExecStart="))
        self.assertTrue(exec_line.endswith("-m tetrad"), exec_line)
        self.assertNotIn("serve", exec_line)

    def test_a_quoted_path_is_rejected(self):
        block = GUARD_BLOCK.search(INSTALL.read_text(encoding="utf-8"))
        self.assertIsNotNone(block, "the quoted-path guard moved; update this test")
        guard = block.group(0)
        with tempfile.TemporaryDirectory() as tmp:
            quoted = Path(tmp, "bad.service")
            quoted.write_text('[Service]\nWorkingDirectory="/opt/tetrad"\n', encoding="utf-8")
            bare = Path(tmp, "good.service")
            bare.write_text("[Service]\nWorkingDirectory=/opt/tetrad\n", encoding="utf-8")
            for path, expected in ((quoted, False), (bare, True)):
                result = subprocess.run([BASH, "-c", guard], capture_output=True, text=True,
                                        env={"PATH": os.environ.get("PATH", ""),
                                             "UNIT": str(path)})
                self.assertEqual(result.returncode == 0 and "internal error" not in result.stderr,
                                 expected, f"{path.name}: {result.stderr}")

    def test_a_manifest_with_quotes_is_cleaned(self):
        # An older installer recorded the value with the same quotes it put in
        # the unit, and the next install would copy them into WorkingDirectory.
        fn = MANIFEST_FN.search(INSTALL.read_text(encoding="utf-8"))
        self.assertIsNotNone(fn, "load_manifest moved; update this test")
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp, "tetrad.install")
            manifest.write_text('PREFIX="/opt/tetrad"\nSTATE="/var/lib/tetrad"\n',
                                encoding="utf-8")
            prelude = (
                'PREFIX=""; STATE=""; PREFIX_SET=0; STATE_SET=0; PORT_SET=0\n'
                'BIND_SET=0; ALLOW_SET=0; ALL_USERS_SET=0; PORT=8765; BIND=""\n'
                'ALLOW_ORIGINS=""; ALL_USERS=0; LEGACY_BIN=""; ENVFILE=""; UNIT=""\n'
                f'MANIFEST="{manifest}"\n'
            )
            out = self.run_block(fn.group(0) + '\nload_manifest\nprintf "%s|%s\\n" "$PREFIX" "$STATE"\n',
                                 str(Path(tmp, "unused")), prelude=prelude)
            self.assertEqual(out.splitlines()[-1], "/opt/tetrad|/var/lib/tetrad")


@unittest.skipUnless(BASH, "bash is not available")
class VersionRead(unittest.TestCase):
    """The update banner names the old and new version, read out of the tree.

    Only the version line matters, and a copy made on Windows ends it with CR.
    """

    def read(self, body: bytes | None) -> str:
        fn = VERSION_FN.search(INSTALL.read_text(encoding="utf-8"))
        self.assertIsNotNone(fn, "read_version moved; update this test")
        with tempfile.TemporaryDirectory() as tmp:
            if body is not None:
                Path(tmp, "tetrad").mkdir()
                Path(tmp, "tetrad", "__init__.py").write_bytes(body)
            script = Path(tmp, "read.sh")
            script.write_text(fn.group(0) + '\nread_version "$1"\n', encoding="utf-8")
            result = subprocess.run([BASH, str(script), tmp], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

    def test_reads_the_version_of_a_unix_copy(self):
        self.assertEqual(self.read(b'__version__ = "0.5.0"\n'), "0.5.0\n")

    def test_reads_the_version_of_a_copy_made_on_windows(self):
        self.assertEqual(self.read(b'__version__ = "0.5.0"\r\n'), "0.5.0\n")

    def test_a_missing_tree_is_silent(self):
        self.assertEqual(self.read(None), "")


@unittest.skipUnless(BASH, "bash is not available")
class NormalisedTree(unittest.TestCase):
    """A Windows copy carries CRLF, and the installed tree must not."""

    def run_normalise(self, tmp: Path) -> None:
        fn = NORMALISE_FN.search(INSTALL.read_text(encoding="utf-8"))
        self.assertIsNotNone(fn, "normalise_tree moved; update this test")
        script = Path(tmp, "normalise.sh")
        script.write_text(fn.group(0) + '\nnormalise_tree "$1"\n', encoding="utf-8")
        result = subprocess.run([BASH, str(script), str(tmp)], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_windows_line_endings_are_converted(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tetrad").mkdir()
            code = root / "tetrad" / "__init__.py"
            code.write_bytes(b'__version__ = "0.5.0"\r\nprint("hi")\r\n')
            readme = root / "README.md"
            readme.write_bytes(b"# Tetrad\r\n")
            self.run_normalise(root)
            self.assertNotIn(b"\r", code.read_bytes())
            self.assertEqual(code.read_bytes(), b'__version__ = "0.5.0"\nprint("hi")\n')
            self.assertEqual(readme.read_bytes(), b"# Tetrad\n")

    def test_other_files_are_left_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            blob = root / "logo.png"
            blob.write_bytes(b"\x89PNG\r\n\x1a\n")
            self.run_normalise(root)
            self.assertEqual(blob.read_bytes(), b"\x89PNG\r\n\x1a\n")


if __name__ == "__main__":
    unittest.main()
