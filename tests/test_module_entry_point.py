# Copyright 2026 General Atomics
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#    http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""`python -m fdp` must stay reachable.

It is the entry point that resolves through the package rather than PATH, and
the one scripts can use whatever the console script is called (`fdp` before
0.15.0, `fdp-cli` since).
"""

import subprocess
import sys
import unittest


class TestModuleEntryPoint(unittest.TestCase):
    def _run(self, *args):
        return subprocess.run(
            [sys.executable, "-m", "fdp", *args],
            capture_output=True, text=True, timeout=60,
        )

    def test_module_invocation_works(self):
        self.assertEqual(self._run("--help").returncode, 0)

    def test_every_subcommand_is_reachable(self):
        out = self._run("--help").stdout
        for command in ("run", "env", "login", "logout", "ls", "catalog",
                        "device", "skills"):
            self.assertIn(command, out)

    def test_usage_shows_something_typeable(self):
        # argparse defaults prog to basename(sys.argv[0]), which is
        # "__main__.py" under -m -- useless in an error message.
        out = self._run("--help").stdout
        self.assertIn("python -m fdp", out)
        self.assertNotIn("__main__.py", out)

    def test_errors_name_the_module_form(self):
        err = self._run("nosuchcommand").stderr
        self.assertIn("python -m fdp", err)

    def test_it_is_the_same_cli(self):
        from fdp.cli import main

        import fdp.__main__ as entry

        self.assertIs(entry.main, main)


class TestDeprecatedFdpScript(unittest.TestCase):
    """`fdp` is the pre-0.15.0 name of `fdp-cli`, kept for one release."""

    def test_warns_on_stderr_then_runs_the_cli(self):
        import io
        from contextlib import redirect_stderr, redirect_stdout
        from unittest import mock

        from fdp import cli

        err, out = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "main") as main, \
                redirect_stderr(err), redirect_stdout(out):
            cli.main_deprecated(["env"])
        main.assert_called_once_with(["env"])
        self.assertIn("fdp-cli", err.getvalue())
        self.assertIn("deprecated", err.getvalue())
        # stdout stays clean: `eval $(fdp env)` must keep working.
        self.assertEqual(out.getvalue(), "")
