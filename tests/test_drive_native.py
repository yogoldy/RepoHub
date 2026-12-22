"""Compile and run the native Google Drive code against the fake Google and the real worker."""
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
import tempfile
import unittest

import age_tools
from fake_google import FakeGoogle
from repohub import snapshot

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ("GoogleSignIn.swift", "DriveVault.swift", "RecoveryCode.swift", "DriveWorker.swift", "DriveCopies.swift")


class NativeDriveTests(unittest.TestCase):
    def test_sign_in_recovery_code_choices_restore_and_unlinking(self):
        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder).resolve()
            checks = base / "checks"
            built = subprocess.run(["/usr/bin/xcrun", "swiftc", "-module-cache-path", str(base / "modules"),
                            "-target", platform.machine() + "-apple-macos13.0", "-parse-as-library",
                            *(str(ROOT / "native" / name) for name in NATIVE), str(ROOT / "tests/drive_checks.swift"),
                            "-o", str(checks)], capture_output=True, text=True, timeout=170)
            self.assertEqual(built.returncode, 0, built.stderr)
            mac = base / "mac"
            source = mac / "source/Example"
            source.mkdir(parents=True)
            (source / "notes.txt").write_text("synthetic contents")
            entry = snapshot(source, mac / "cloud", mac / "state/staging")
            second = mac / "source/Second"
            second.mkdir()
            (second / "notes.txt").write_text("second contents")
            other = snapshot(second, mac / "cloud", mac / "state/staging")
            (mac / "state/backups.json").write_text(json.dumps({"Example-1": {**entry, "name": "Example"},
                                                                "Second-1": {**other, "name": "Second"}}))
            google = FakeGoogle().start()
            self.addCleanup(google.stop)
            result = subprocess.run([str(checks), google.address, str(age_tools.folder()), str(mac), sys.executable, str(ROOT)],
                                    capture_output=True, text=True, timeout=120, env={**os.environ, "NO_PROXY": "127.0.0.1"})
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr[-3000:])
            self.assertIn("passed", result.stdout)
