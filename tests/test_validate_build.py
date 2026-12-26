"""Validation should never install after failed checks or erase an operator's audit."""

import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import validate_build as validator


class ValidationTests(unittest.TestCase):
    def test_preflight_and_tests_gate_live_installation(self):
        for preflight, tests in (("FAIL", "PASS"), ("PASS", "FAIL"), ("PASS", "WARN")):
            with self.subTest(preflight=preflight, tests=tests), \
                 patch.object(validator.loader, "current_build", return_value="26C60"), \
                 patch.object(validator, "stage_preflight", side_effect=lambda r: r.stage("preflight", preflight, {}, [])), \
                 patch.object(validator, "stage_tests", side_effect=lambda r: r.stage("tests", tests, {}, [])), \
                 patch.object(validator.Report, "write", return_value=ROOT), \
                 patch.object(validator, "stage_live") as live, \
                 patch.object(validator, "stage_audit") as audit, patch("sys.stdout", new=io.StringIO()):
                self.assertEqual(validator.main(["--live"]), 1)
                live.assert_not_called()
                audit.assert_not_called()

    def test_cannot_validate_a_different_os_or_use_a_path_as_a_build(self):
        for args in (["--build", "26C60"], ["--apply-support", "--build", "../26C60"],
                     ["--apply-support", "--live"]):
            with patch("sys.stderr", new=io.StringIO()), self.assertRaises(SystemExit) as error:
                validator.main(args)
            self.assertEqual(error.exception.code, 2)

    def test_support_requires_a_pass_at_this_commit_for_this_build(self):
        with tempfile.TemporaryDirectory() as folder, \
             patch.object(validator, "VALIDATION_DIR", Path(folder)), \
             patch.object(validator, "git", return_value="current"):
            build = "26Z123"
            target = Path(folder) / build / "report.json"
            target.parent.mkdir()
            for name, commit in ((build, "old"), ("26Z999", "current")):
                target.write_text(json.dumps({"build": name, "commit": commit, "verdict": "PASS"}))
                with self.assertRaisesRegex(SystemExit, "matching PASS"):
                    validator.apply_support(build)

    def test_grace_period_is_only_valid_for_on_demand_providers(self):
        patched = {"identity": "1@start", "matches_last_recorded": True}
        waiting = {"identity": "2@start", "matches_last_recorded": False, "settling": True}
        providers = {"music": patched, "clock": patched, "airdrop": waiting}
        doctor = {"menubar": patched, "providers": providers, "paused_components": [],
                  "architecture": {"installed_libraries": {}}}
        with patch.object(validator.subprocess, "run") as run, \
             patch.object(validator.time, "sleep"), patch("sys.stdout", new=io.StringIO()), \
             patch.object(validator, "doctor_json", return_value=doctor):
            run.return_value.returncode = 0
            report = validator.Report("26C60")
            validator.stage_live(report)
            self.assertEqual(report.verdict, "PASS")
            self.assertEqual(report.stages["live"]["details"]["deferred"], ["airdrop"])
            providers["music"] = waiting
            validator.stage_live(report)
            self.assertEqual(report.verdict, "FAIL")

    def test_interrupted_audit_keeps_old_log_and_prior_enabled_state(self):
        for enabled in (True, False):
            with tempfile.TemporaryDirectory() as folder, \
                 patch.object(validator.loader, "scene_audit_dir", return_value=Path(folder)), \
                 patch("builtins.input", side_effect=KeyboardInterrupt):
                flag = Path(folder) / validator.loader.AUDIT_FLAG_NAME
                log = Path(folder) / validator.loader.AUDIT_LOG_NAME
                log.write_bytes(b"old\n")
                if enabled:
                    flag.touch()
                with self.assertRaises(KeyboardInterrupt):
                    validator.stage_audit(validator.Report("26C60"), interactive=True)
                self.assertEqual(flag.exists(), enabled)
                self.assertEqual(log.read_bytes(), b"old\n")
