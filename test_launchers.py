#!/usr/bin/env python3
"""Offline tests of the shipped launchers, using real child processes.

The stub checks exact native argv, paths with spaces, and arbitrary nonzero
exit status. The real CLI smoke test uses demo mode (no API calls).
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

HERE = Path(__file__).resolve().parent
POWERSHELL = shutil.which("pwsh")
BASH = shutil.which("bash")
STUB = (
    "import json, sys\n"
    "print(json.dumps(sys.argv[1:]))\n"
    "sys.exit(37 if '--fail' in sys.argv[1:] else 0)\n"
)
ARGS = ["--problem", 'Service "Dropbox" (test)', "O'Brien", "*disk?",
        "C:\\folder with spaces\\", "--status", "active,suppressed",
        "", "$HOME; & |", "-leading-dash", "00123"]


class LauncherTestCase(unittest.TestCase):
    def setUp(self):
        # Run in a different directory and put the installation in a path
        # containing spaces. Avoid picking up actual ZPM credentials/defaults.
        self.temp = tempfile.TemporaryDirectory(prefix="zpm launcher tests ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.install = self.root / "installed ZPM"
        self.install.mkdir()
        self.cwd = self.root / "working directory"
        self.cwd.mkdir()
        self.env = {k: v for k, v in os.environ.items()
                    if not k.startswith(("ZPM_", "ZABBIX_"))}
        self.env["PATH"] = os.pathsep.join((str(self.install),
                                           str(Path(sys.executable).parent),
                                           os.environ.get("PATH", "")))
        for file in ("zpm", "zpm.ps1", "zpm-completion.ps1",
                     "zpm-completion.bash", "zpm.py"):
            shutil.copyfile(HERE / file, self.install / file)
        if os.name != "nt":
            (self.install / "zpm").chmod(0o755)
        self.program = self.install / "zpm.py"

    def run_launcher(self, args):
        raise NotImplementedError

    def check_argv_and_exit(self):
        self.program.write_text(STUB, encoding="utf-8")
        for extra, expected in (([], 0), (["--fail"], 37)):
            result = self.run_launcher(ARGS + extra)
            self.assertEqual(result.returncode, expected, result.stderr)
            self.assertEqual(json.loads(result.stdout), ARGS + extra)

    def check_demo_and_usage(self):
        result = self.run_launcher(["--version"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Zabbix Problem Manager CLI v", result.stdout)
        result = self.run_launcher(["--demo", "--status", "active", "--json"])
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["demo"])
        self.assertGreater(report["matched"], 0)
        self.assertTrue(all(p["status"] == "active" for p in report["problems"]))
        result = self.run_launcher(["--demo", "--not-a-zpm-option"])
        self.assertEqual(result.returncode, 2, result.stderr)

    def check_missing_program(self):
        self.program.unlink()
        result = self.run_launcher(["--version"])
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("zpm.py was not found", result.stderr)


@unittest.skipUnless(os.name == "nt" and POWERSHELL,
                     "PowerShell launcher integration runs on Windows")
class PowerShellLauncherTests(LauncherTestCase):
    def run_launcher(self, args):
        # Invoke by name on PATH, like an installation without a profile
        # function. Exercise Standard even if the calling shell uses Legacy.
        script = r"""
$ErrorActionPreference = 'Stop'
$PSNativeCommandArgumentPassing = 'Legacy'
$PSNativeCommandUseErrorActionPreference = $true
$payload = [Console]::In.ReadToEnd() | ConvertFrom-Json
$arguments = @($payload.argv | ForEach-Object { [string]$_ })
& zpm @arguments
exit $LASTEXITCODE
"""
        return subprocess.run(
            [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            input=json.dumps({"argv": args}), cwd=self.cwd, env=self.env,
            encoding="utf-8", capture_output=True, timeout=30,
        )

    def test_native_argv_and_exit(self):
        self.check_argv_and_exit()

    def test_demo_and_usage(self):
        self.check_demo_and_usage()

    def test_missing_program(self):
        self.check_missing_program()

    def test_installed_launcher_completion(self):
        # PowerShell can prepend its own directory to PATH at startup.
        # Source completion from the known installation directory instead.
        env = dict(self.env, LAUNCHER_TEST_INSTALL_DIR=str(self.install))
        script = r"""
$ErrorActionPreference = 'Stop'
. (Join-Path $env:LAUNCHER_TEST_INSTALL_DIR 'zpm-completion.ps1')
$global:LASTEXITCODE = 42
foreach ($command in @('zpm', 'zpm.ps1')) {
    $line = "$command --new"
    $actual = @((TabExpansion2 -inputScript $line -cursorColumn $line.Length).CompletionMatches.CompletionText)
    if ($actual.Count -ne 1 -or $actual[0] -ne '--newer-than') {
        throw "Unexpected completion for $line : [$($actual -join ', ')]"
    }
    if ($LASTEXITCODE -ne 42) { throw 'Completion changed LASTEXITCODE.' }
}
exit 0
"""
        result = subprocess.run(
            [POWERSHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            cwd=self.cwd, env=env, encoding="utf-8",
            capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


@unittest.skipUnless(os.name != "nt" and BASH and shutil.which("python3"),
                     "Bash launcher integration requires Unix and python3")
class BashLauncherTests(LauncherTestCase):
    def run_launcher(self, args):
        return subprocess.run(
            [BASH, "-c", 'exec zpm "$@"', "launcher-test", *args],
            cwd=self.cwd, env=self.env, encoding="utf-8",
            capture_output=True, timeout=30,
        )

    def test_native_argv_and_exit(self):
        self.check_argv_and_exit()

    def test_demo_and_usage(self):
        self.check_demo_and_usage()

    def test_missing_program(self):
        self.check_missing_program()

    def test_installed_launcher_completion(self):
        script = r'''
source "$1"
COMP_WORDS=(zpm --new)
COMP_CWORD=1
_zpm_complete
[[ "$COMPREPLY" == "--newer-than" ]]
'''
        result = subprocess.run(
            [BASH, "-c", script, "launcher-test", str(self.install / "zpm-completion.bash")],
            cwd=self.cwd, env=self.env, encoding="utf-8",
            capture_output=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)
