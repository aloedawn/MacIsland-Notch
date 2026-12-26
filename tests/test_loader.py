"""Exercise the loader and installer without restarting any desktop service."""

from contextlib import nullcontext
import io
import os
from pathlib import Path
import plistlib
import struct
import subprocess
import sys
import tempfile
import types
import unittest
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install.sh"
TEXT = SCRIPT.read_text(encoding="utf-8")
MODULAR_LOADER = (ROOT / "src/loader/loader.py").read_text(encoding="utf-8")
MODULAR_MANAGER = (ROOT / "src/installer/manager.py").read_text(encoding="utf-8")
EMBEDDED_LOADER = TEXT.split("<<'MACISLAND_LOADER_PY'\n", 1)[1].split("\nMACISLAND_LOADER_PY", 1)[0]
EMBEDDED_MANAGER = TEXT.split("<<'MACISLAND_MANAGER'\n", 1)[1].split("\nMACISLAND_MANAGER", 1)[0]

loader = types.ModuleType("embedded_loader")
with patch.object(sys, "path", [str(ROOT / "src/loader"), *sys.path]):
    exec(compile(MODULAR_LOADER, str(ROOT / "src/loader/loader.py"), "exec"), loader.__dict__)


class SourceParityTests(unittest.TestCase):
    def test_embedded_loader_and_manager_match_modular_sources(self):
        self.assertEqual(MODULAR_LOADER.rstrip("\n"), EMBEDDED_LOADER.rstrip("\n"))
        self.assertEqual(MODULAR_MANAGER.rstrip("\n"), EMBEDDED_MANAGER.rstrip("\n"))


class LaunchEnvironmentTests(unittest.TestCase):
    def test_prior_value_is_restored_after_launch_failure(self):
        domain = "\tenvironment = {\n\t\tDYLD_INSERT_LIBRARIES => /old.dylib\n\t}\n"
        with patch.object(loader.subprocess, "check_output", return_value=domain), \
             patch.object(loader.subprocess, "run") as run, \
             patch("sys.stdout", new=io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "launch failed"):
                with loader.temporary_launch_environment(Path("/new.dylib")):
                    raise RuntimeError("launch failed")
        self.assertEqual(run.call_args_list[-1].args[0],
                         [loader.LAUNCHCTL, "setenv", loader.ENVIRONMENT_KEY, "/old.dylib"])

    def test_duplicate_library_entry_is_not_appended_twice(self):
        domain = "\tenvironment = {\n\t\tDYLD_INSERT_LIBRARIES => /a.dylib:/new.dylib\n\t}\n"
        with patch.object(loader.subprocess, "check_output", return_value=domain), \
             patch.object(loader.subprocess, "run") as run, \
             patch("sys.stdout", new=io.StringIO()):
            with loader.temporary_launch_environment(Path("/new.dylib")):
                pass
        self.assertEqual(run.call_args_list[0].args[0],
                         [loader.LAUNCHCTL, "setenv", loader.ENVIRONMENT_KEY, "/a.dylib:/new.dylib"])

    def test_absent_variable_is_unset_after_success(self):
        with patch.object(loader.subprocess, "check_output",
                          return_value="\tenvironment = {\n\t}\n"), \
             patch.object(loader.subprocess, "run") as run, \
             patch("sys.stdout", new=io.StringIO()):
            with loader.temporary_launch_environment(Path("/new.dylib")):
                pass
        self.assertEqual(run.call_args_list[-1].args[0],
                         [loader.LAUNCHCTL, "unsetenv", loader.ENVIRONMENT_KEY])

    def test_unreadable_prior_environment_does_not_change_it(self):
        with patch.object(loader.subprocess, "check_output", return_value="unexpected format"), \
             patch.object(loader.subprocess, "run") as run:
            with self.assertRaisesRegex(RuntimeError, "prior launch environment"):
                with loader.temporary_launch_environment(Path("/new.dylib")):
                    self.fail("An unverified environment must not be changed")
        run.assert_not_called()


class DebuggerLoadingTests(unittest.TestCase):
    def run_candidate(self, command):
        with patch.object(loader, "temporary_launch_environment", return_value=nullcontext()), \
             patch.object(loader.subprocess, "run", side_effect=command) as run, \
             patch("sys.stdout", new=io.StringIO()):
            result = loader.debugger_load("gui/502/test.service", Path("/patch.dylib"), "/test/lldb")
        return result, run

    def test_success_requires_the_expected_library_mapping(self):
        def command(argv, **kwargs):
            if "-p" in argv:
                return subprocess.CompletedProcess(argv, 0, "123\n", "")
            if argv[0] == "/usr/bin/vmmap":
                return subprocess.CompletedProcess(argv, 0, "__TEXT /patch.dylib\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        pid, run = self.run_candidate(command)
        self.assertEqual(pid, 123)
        self.assertTrue(any(c.args[0][0] == "/usr/bin/vmmap" for c in run.call_args_list))
        self.assertFalse(any("SIGKILL" in c.args[0] for c in run.call_args_list))

    def test_debugger_failure_kills_suspended_process_and_restarts_normally(self):
        calls = []

        def command(argv, **kwargs):
            calls.append(argv)
            if "-p" in argv:
                return subprocess.CompletedProcess(argv, 0, "123\n", "")
            if argv[0] == "/test/lldb":
                raise subprocess.CalledProcessError(1, argv, stderr="attach denied")
            return subprocess.CompletedProcess(argv, 0, "", "")

        with self.assertRaises(subprocess.CalledProcessError):
            self.run_candidate(command)
        self.assertEqual(calls[-2:], [
            [loader.LAUNCHCTL, "kill", "SIGKILL", "gui/502/test.service"],
            [loader.LAUNCHCTL, "kickstart", "gui/502/test.service"],
        ])

    def test_running_pid_without_library_mapping_is_failure(self):
        calls = []

        def command(argv, **kwargs):
            calls.append(argv)
            output = "123\n" if "-p" in argv else ""
            return subprocess.CompletedProcess(argv, 0, output, "")

        with patch.object(loader.time, "monotonic", side_effect=[0, 0, 31]), \
             patch.object(loader.time, "sleep"), \
             self.assertRaisesRegex(RuntimeError, "not verified"):
            self.run_candidate(command)
        self.assertEqual(calls[-1], [loader.LAUNCHCTL, "kickstart", "gui/502/test.service"])


MUSIC_SPEC = next(spec for spec in loader.PROVIDERS if spec.name == "music")


class MusicProviderTests(unittest.TestCase):
    def test_unrelated_mapping_does_not_stop_the_provider(self):
        with patch.object(loader, "music_pid", return_value="123"), \
             patch.object(loader.subprocess, "check_output", return_value="__TEXT /other/notch-music.dylib"), \
             patch.object(loader.os, "kill") as kill:
            loader.stop_managed_provider(Path("/managed/notch-music.dylib"), loader.music_pid)
        kill.assert_not_called()

    def test_exiting_provider_during_pgrep_ps_race_returns_none(self):
        def run_cmd(argv, **kwargs):
            if argv[0] == "/usr/bin/pgrep":
                return subprocess.CompletedProcess(argv, 0, "444\n555\n", "")
            if argv[0] == "/bin/ps" and "444" in argv:
                return subprocess.CompletedProcess(argv, 1, "", "")
            if argv[0] == "/bin/ps" and "555" in argv:
                return subprocess.CompletedProcess(argv, 0, loader.MUSIC_EXE + "\n", "")
            raise AssertionError(argv)

        with patch.object(loader.subprocess, "run", side_effect=run_cmd):
            self.assertEqual(loader.music_pid(), "555")

    def test_is_traced_returns_false_when_process_exited(self):
        with patch.object(
            loader.subprocess,
            "check_output",
            side_effect=subprocess.CalledProcessError(1, ["/bin/ps"]),
        ):
            self.assertFalse(loader.is_traced(999))

    def prepare(self, statuses, *, enable_rc="0", build=None, env=None, hang=False):
        statuses = iter(statuses)
        lldb_commands = []

        def execute(argv, **kwargs):
            lldb_commands.append(argv)
            if hang:
                raise subprocess.TimeoutExpired(argv, kwargs.get("timeout"))
            joined = " ".join(argv)
            value = next(statuses) if "mi_music_status" in joined else enable_rc
            return subprocess.CompletedProcess(argv, 0, f"(int) $0 = {value}\n", "")

        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp) / "notch-music.dylib"
            library.touch()
            with patch.dict(os.environ, env or {}, clear=False), \
                 patch.object(loader, "music_pid", return_value="123"), \
                 patch.object(loader, "available_provider_pid"), \
                 patch.object(loader, "process_identity", return_value="123@start"), \
                 patch.object(loader.subprocess, "check_output", return_value=build or loader.SUPPORTED_BUILDS[0]), \
                 patch.object(loader.subprocess, "run", side_effect=execute), \
                 patch.object(loader.time, "sleep"), \
                 patch("sys.stdout", new=io.StringIO()), \
                 patch("sys.stderr", new=io.StringIO()):
                pid = loader.prepare_provider(MUSIC_SPEC, library, "/test/lldb", launch=True)
                self.last_lldb_commands = lldb_commands
                return pid

    def test_dlopen_failure_and_missing_symbol_have_distinct_diagnostics(self):
        with self.assertRaisesRegex(RuntimeError, "Could not load notch-music.dylib"):
            self.prepare([], enable_rc="-101")
        with self.assertRaisesRegex(RuntimeError, "Symbol mi_music_enable is missing"):
            self.prepare([], enable_rc="-100")
        with self.assertRaisesRegex(RuntimeError, "rejected the build or bundle"):
            self.prepare([], enable_rc="-1")

    def test_failed_witness_install_is_not_reported_as_ready(self):
        with self.assertRaisesRegex(RuntimeError, "state -6"):
            self.prepare(["-6"])

    def test_slow_provider_main_queue_is_awaited(self):
        self.assertEqual(self.prepare(["0", "0", "0", "1"]), "123")

    def test_lldb_timeout_marks_the_provider_tainted(self):
        with self.assertRaisesRegex(loader.TaintedProviderError, "did not finish mi_music_enable"):
            self.prepare([], hang=True)

    def test_outer_lldb_limit_leaves_room_for_the_injected_call_timeout(self):
        self.prepare(["1"])
        enable = " ".join(self.last_lldb_commands[0])
        self.assertIn(f"-t {loader.PROVIDER_EXPR_TIMEOUT_US} ", enable)
        self.assertGreater(loader.PROVIDER_LLDB_TIMEOUT, 5 * loader.PROVIDER_EXPR_TIMEOUT_US / 1e6)

    def test_tainted_provider_is_killed_and_relaunched_only_when_needed(self):
        clock = next(spec for spec in loader.PROVIDERS if spec.name == "clock")
        for spec, reopened in ((MUSIC_SPEC, False), (clock, True)):
            with self.subTest(spec=spec.name):
                pids = iter(["123", "456"])
                with patch.object(loader, "prepare_provider",
                                  side_effect=loader.TaintedProviderError("hung", "123", "123@start")), \
                     patch.object(loader, f"{spec.name}_pid", side_effect=lambda: next(pids)), \
                     patch.object(loader, "process_identity", return_value="123@start"), \
                     patch.object(loader.os, "kill") as kill, \
                     patch.object(loader.subprocess, "run") as run, \
                     patch.object(loader.time, "sleep"), \
                     patch("sys.stderr", new=io.StringIO()) as err:
                    self.assertIsNone(loader.prepare_spec_safely(spec, Path("/x"), "/test/lldb", launch=False))
                kill.assert_called_once_with(123, loader.signal.SIGKILL)
                self.assertEqual(run.called, reopened)
                self.assertIn("restarted the provider", err.getvalue())

    def test_tainted_provider_that_already_restarted_is_left_alone(self):
        with patch.object(loader, "music_pid", return_value="999"), \
             patch.object(loader.os, "kill") as kill:
            self.assertFalse(loader.restart_tainted_provider(MUSIC_SPEC, "123", "123@old"))
        kill.assert_not_called()

    def test_timeout_never_kills_a_replacement_process_or_reused_pid(self):
        for pid, identity in (("456", "456@new"), ("123", "123@new"), ("123", None)):
            with self.subTest(pid=pid, identity=identity), \
                 patch.object(loader, "prepare_provider",
                              side_effect=loader.TaintedProviderError("hung", "123", "123@old")), \
                 patch.object(loader, "music_pid", return_value=pid), \
                 patch.object(loader, "process_identity", return_value=identity), \
                 patch.object(loader.os, "kill") as kill, patch("sys.stderr", new=io.StringIO()):
                self.assertIsNone(loader.prepare_spec_safely(MUSIC_SPEC, Path("/x"), "/lldb", launch=False))
                kill.assert_not_called()

    def test_ordinary_provider_failure_does_not_restart_it(self):
        with patch.object(loader, "prepare_provider", side_effect=RuntimeError("rejected")), \
             patch.object(loader.os, "kill") as kill, \
             patch("sys.stderr", new=io.StringIO()):
            self.assertIsNone(loader.prepare_spec_safely(MUSIC_SPEC, Path("/x"), "/test/lldb", launch=False))
        kill.assert_not_called()

    def test_provider_that_never_becomes_ready_fails(self):
        with self.assertRaisesRegex(RuntimeError, "state 0"):
            self.prepare(["0"] * len(loader.PROVIDER_READY_DELAYS))

    def test_unsupported_build_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp) / "notch-music.dylib"
            library.touch()
            with patch.dict(os.environ, {loader.ALLOW_UNVERIFIED_ENV: ""}, clear=False), \
                 patch.object(loader.subprocess, "check_output", return_value="99A999"), \
                 self.assertRaisesRegex(RuntimeError, "Unsupported OS build"):
                loader.prepare_provider(MUSIC_SPEC, library, "/test/lldb", launch=True)

    def test_all_supported_builds_and_opt_in_unverified_build_pass_native_flag(self):
        for build in loader.SUPPORTED_BUILDS:
            with self.subTest(build=build):
                with patch.dict(os.environ, {loader.ALLOW_UNVERIFIED_ENV: ""}, clear=False):
                    self.assertEqual(self.prepare(["1"], build=build), "123")
                    self.assertFalse(
                        any("mi_set_allow_unverified_build" in " ".join(cmd) for cmd in self.last_lldb_commands)
                    )
        self.assertEqual(
            self.prepare(["1"], build="99A999", env={loader.ALLOW_UNVERIFIED_ENV: "1"}),
            "123",
        )
        self.assertTrue(
            any("mi_set_allow_unverified_build" in " ".join(cmd) for cmd in self.last_lldb_commands)
        )

    def test_lldb_expr_uses_casts_without_top_level_extern_or_module_import(self):
        for build, env in ((loader.SUPPORTED_BUILDS[0], {loader.ALLOW_UNVERIFIED_ENV: ""}),
                           ("99A999", {loader.ALLOW_UNVERIFIED_ENV: "1"})):
            with patch.dict(os.environ, env, clear=False):
                self.assertEqual(self.prepare(["1"], build=build, env=env), "123")
            expr_args = [
                arg for cmd in self.last_lldb_commands for arg in cmd
                if arg.startswith("expr ")
            ]
            self.assertTrue(expr_args)
            for expr in expr_args:
                self.assertIn("(void *)dlopen(", expr)
                self.assertIn("(void *)dlsym(", expr)
                self.assertIn("(int)dlclose(", expr)
                self.assertNotIn('extern "C"', expr)
                self.assertNotIn("@import Darwin", expr)

    def test_redirected_music_library_is_rejected_before_contacting_the_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "other.dylib"
            target.touch()
            library = Path(tmp) / "notch-music.dylib"
            library.symlink_to(target)
            with patch.object(loader, "require_supported_build"), \
                 patch.object(loader, "music_pid") as provider, \
                 self.assertRaisesRegex(RuntimeError, "symbolic link"):
                loader.prepare_provider(MUSIC_SPEC, library, "/test/lldb", launch=True)
            provider.assert_not_called()


class StrategyTests(unittest.TestCase):
    def test_no_amfi_flag_uses_debugger_strategy(self):
        self.check_strategy("", traced=False, expected="debugger")

    def test_existing_amfi_disabled_boot_keeps_legacy_strategy(self):
        self.check_strategy("other=1 amfi_get_out_of_my_way=0x1", traced=False, expected="legacy")

    def test_existing_debugger_prevents_a_restart(self):
        self.check_strategy("", traced=True, expected="blocked")

    def test_unsupported_build_leaves_service_unchanged(self):
        with patch.dict(os.environ, {loader.ALLOW_UNVERIFIED_ENV: ""}, clear=False):
            self.check_strategy("", traced=False, expected="unsupported", build="99A999")

    def test_all_supported_builds_and_opt_in_unverified_build_use_debugger_strategy(self):
        for build in loader.SUPPORTED_BUILDS:
            with self.subTest(build=build):
                self.check_strategy("", traced=False, expected="debugger", build=build)
        with patch.dict(os.environ, {loader.ALLOW_UNVERIFIED_ENV: "1"}, clear=False):
            self.check_strategy("", traced=False, expected="debugger", build="99A999")

    def test_music_failure_does_not_block_the_island(self):
        self.check_strategy("", traced=False, expected="debugger", music_error=True)

    def test_music_only_and_providers_only_do_not_restart_menu_bar_agent(self):
        self.check_strategy("", traced=False, expected="music", argv=["--music-only"])
        self.check_strategy("", traced=False, expected="music", argv=["--providers-only"])

    def test_only_unpatched_providers_skips_already_patched_instances(self):
        with tempfile.TemporaryDirectory() as scratch:
            library = Path(scratch) / "island.dylib"
            library.touch()
            state = {
                "music": "77@t", "clock": "88@t", "spotlight": None,
                "banner": None, "airdrop": None, "facetime": None,
            }
            with patch.object(loader, "LIBRARY", str(library)), \
                 patch.object(loader, "require_supported_build"), \
                 patch.object(loader, "amfi_globally_disabled", return_value=False), \
                 patch.object(loader, "find_lldb", return_value="/test/lldb"), \
                 patch.object(loader.subprocess, "check_output", return_value="status: disabled"), \
                 patch.object(loader, "menu_bar_agent_pid", return_value=123), \
                 patch.object(loader, "is_traced", return_value=False), \
                 patch.object(loader, "music_pid", return_value="77"), \
                 patch.object(loader, "clock_pid", return_value="88"), \
                 patch.object(loader, "spotlight_pid", return_value=None), \
                 patch.object(loader, "banner_pid", return_value=None), \
                 patch.object(loader, "airdrop_pid", return_value=None), \
                 patch.object(loader, "facetime_pid", return_value=None), \
                 patch.object(loader, "process_identity", side_effect=lambda pid: pid and f"{pid}@t"), \
                 patch.object(loader, "prepare_spec_safely", return_value=None) as prep, \
                 patch.object(loader, "debugger_load", return_value=456):
                library.with_name("notch-music.dylib").touch()
                loader.apply_providers(library, state, automatic=True)
            prep.assert_not_called()
            self.assertEqual(state["music"], "77@t")
            self.assertEqual(state["clock"], "88@t")

    def test_inject_leaves_a_fresh_on_demand_provider_for_the_watcher(self):
        with tempfile.TemporaryDirectory() as scratch:
            library = Path(scratch) / "island.dylib"
            library.touch()
            state = {"airdrop": "5@old"}
            with patch.object(loader, "LIBRARY", str(library)), \
                 patch.object(loader, "require_supported_build"), \
                 patch.object(loader, "amfi_globally_disabled", return_value=False), \
                 patch.object(loader, "find_lldb", return_value="/test/lldb"), \
                 patch.object(loader.subprocess, "check_output", return_value="status: disabled"), \
                 patch.object(loader, "menu_bar_agent_pid", return_value=123), \
                 patch.object(loader, "is_traced", return_value=False), \
                 patch.object(loader, "music_pid", return_value=None), \
                 patch.object(loader, "clock_pid", return_value=None), \
                 patch.object(loader, "spotlight_pid", return_value=None), \
                 patch.object(loader, "banner_pid", return_value=None), \
                 patch.object(loader, "airdrop_pid", return_value="44"), \
                 patch.object(loader, "facetime_pid", return_value=None), \
                 patch.object(loader, "process_identity", side_effect=lambda pid: pid and f"{pid}@t"), \
                 patch.object(loader, "process_age", return_value=3), \
                 patch.object(loader, "prepare_spec_safely", return_value=None) as prep, \
                 patch.object(loader, "debugger_load", return_value=456):
                loader.inject(state)
            self.assertNotIn("airdrop", [call.args[0].name for call in prep.call_args_list])
            self.assertNotIn("airdrop", state)

    def test_shared_writable_install_is_rejected_before_loading_either_patch(self):
        with tempfile.TemporaryDirectory() as scratch:
            directory = Path(scratch)
            library = directory / "island.dylib"
            library.touch()
            for writable in (directory, library):
                with self.subTest(writable=writable):
                    mode = writable.stat().st_mode & 0o777
                    writable.chmod(mode | 0o020)
                    try:
                        with patch.object(loader, "LIBRARY", str(library)), \
                             patch.object(loader, "require_supported_build"), \
                             patch.object(loader, "amfi_globally_disabled") as boot_args, \
                             self.assertRaisesRegex(RuntimeError, "group- or world-writable"):
                            loader.inject({})
                        boot_args.assert_not_called()
                    finally:
                        writable.chmod(mode)

    def check_strategy(self, boot_arguments, *, traced, expected, build=None,
                       music_error=False, argv=()):
        build = build or loader.SUPPORTED_BUILDS[0]

        def output(argv, **kwargs):
            if argv[0] == "/usr/bin/sw_vers":
                return build + "\n"
            if argv[0] == "/usr/bin/xcrun":
                return "/test/lldb\n"
            if argv[0] == "/usr/bin/csrutil":
                return "System Integrity Protection status: disabled.\n"
            if argv[0] == "/bin/ps":
                return "00000800\n" if traced else "00000000\n"
            raise AssertionError(argv)

        def music(spec, *args, **kwargs):
            if spec.name != "music":
                return None
            if music_error:
                raise RuntimeError("provider busy")
            return "77"

        with tempfile.TemporaryDirectory() as scratch:
            library = Path(scratch) / "island.dylib"
            library.touch()
            with patch("sys.argv", ["loader.py", *argv]), \
                 patch.object(loader, "LIBRARY", str(library)), \
                 patch.object(loader, "current_boot_arguments", return_value=boot_arguments), \
                 patch.object(loader.subprocess, "check_output", side_effect=output), \
                 patch.object(loader, "menu_bar_agent_pid", return_value=123), \
                 patch.object(loader, "clock_pid", return_value=None), \
                 patch.object(loader, "spotlight_pid", return_value=None), \
                 patch.object(loader, "banner_pid", return_value=None), \
                 patch.object(loader, "airdrop_pid", return_value=None), \
                 patch.object(loader, "facetime_pid", return_value=None), \
                 patch.object(loader, "process_identity", side_effect=lambda pid: pid and f"{pid}@t"), \
                 patch.object(loader, "prepare_provider", side_effect=music) as prepare, \
                 patch.object(loader, "debugger_load", return_value=456) as debugger, \
                 patch.object(loader, "legacy_main", return_value=456) as legacy, \
                 patch("sys.stderr", new=io.StringIO()):
                if expected in ("blocked", "unsupported"):
                    pattern = "being debugged" if expected == "blocked" else "Unsupported OS build"
                    with self.assertRaisesRegex(RuntimeError, pattern):
                        loader.main()
                else:
                    loader.main()
                state = loader.load_state()
        self.assertEqual(debugger.call_count, int(expected == "debugger"))
        self.assertEqual(legacy.call_count, int(expected == "legacy"))
        if expected in ("debugger", "legacy"):
            self.assertEqual(state["menubar"], "456@t")
            self.assertEqual(state["music"], None if music_error else "77@t")
        if expected == "music":
            self.assertEqual([call.args[0].name for call in prepare.call_args_list],
                             [spec.name for spec in loader.PROVIDERS])
            self.assertEqual(state["music"], "77@t")


class EnsureTests(unittest.TestCase):
    def run_ensure(self, state, *, menubar="10@a", music=None, spotlight=None, build=None, music_library=False,
                   overloaded=False, airdrop=None, airdrop_age=None):
        with tempfile.TemporaryDirectory() as scratch:
            library = Path(scratch) / "island.dylib"
            library.touch()
            if music_library:
                library.with_name("notch-music.dylib").touch()
            with patch.object(loader, "LIBRARY", str(library)):
                loader.save_state(state)
                with patch.object(loader, "current_build", return_value=build or loader.SUPPORTED_BUILDS[0]), \
                     patch.object(loader, "menu_bar_agent_pid", return_value=1), \
                     patch.object(loader, "music_pid", return_value="2"), \
                     patch.object(loader, "clock_pid", return_value=None), \
                     patch.object(loader, "spotlight_pid", return_value="3"), \
                     patch.object(loader, "banner_pid", return_value=None), \
                     patch.object(loader, "airdrop_pid", return_value="4" if airdrop else None), \
                     patch.object(loader, "facetime_pid", return_value=None), \
                     patch.object(loader, "process_identity",
                                  side_effect=lambda pid: {1: menubar, "2": music, "3": spotlight,
                                                           "4": airdrop}.get(pid)), \
                     patch.object(loader, "process_age", return_value=airdrop_age), \
                     patch.object(loader, "find_lldb", return_value="/test/lldb"), \
                     patch.object(loader, "system_overloaded", return_value=overloaded), \
                     patch.object(loader, "inject") as inject, \
                     patch.object(loader, "prepare_spec_safely",
                                  side_effect=lambda spec, *a, **k: {"music": "2", "airdrop": "4"}.get(
                                      spec.name, "3")) as prep, \
                     patch("sys.stdout", new=io.StringIO()), patch("sys.stderr", new=io.StringIO()):
                    loader.ensure()
                self.prepared = [call.args[0].name for call in prep.call_args_list]
                return loader.load_state(), inject, prep

    def test_patched_instance_is_left_alone(self):
        _, inject, prepare = self.run_ensure({"menubar": "10@a"})
        inject.assert_not_called()
        prepare.assert_not_called()

    def test_restarted_menu_bar_agent_is_patched_without_reattaching_patched_providers(self):
        state, inject, _ = self.run_ensure({"menubar": "9@old"})
        inject.assert_called_once_with(state, skip_providers=True)
        self.assertEqual(len(state["menubar_attempts"]), 1)

    def test_menu_bar_restart_respects_provider_pause(self):
        attempts = [loader.time.time() - 2] * 3
        state, inject, prepare = self.run_ensure(
            {"menubar": "9@old", "music_attempts": attempts, "music_paused": True},
            music="2@new", music_library=True)
        inject.assert_called_once_with(state, skip_providers=True)
        prepare.assert_not_called()
        self.assertTrue(state["music_paused"])
        self.assertEqual(state["music_attempts"], attempts)

    def test_heavy_load_patches_the_island_but_defers_providers(self):
        state, inject, _ = self.run_ensure({"menubar": "9@old"}, overloaded=True)
        inject.assert_called_once_with(state, skip_providers=True)
        self.assertTrue(state["load_deferred"])

    def test_heavy_load_spends_no_provider_attempts_and_resumes_when_quiet(self):
        state, inject, prepare = self.run_ensure({"menubar": "10@a", "music": "1@old"},
                                                 music="2@b", music_library=True, overloaded=True)
        prepare.assert_not_called()
        self.assertNotIn("music_attempts", state)
        state, _, _ = self.run_ensure(state, music="2@b", music_library=True)
        self.assertEqual(self.prepared, ["music"])
        self.assertNotIn("load_deferred", state)

    def test_fresh_airdrop_prompt_is_not_attached_until_it_settles(self):
        young = loader.ON_DEMAND_SETTLE_SECONDS - 1
        state, _, prepare = self.run_ensure({"menubar": "10@a", "music": "2@b"}, music="2@b",
                                            music_library=True, airdrop="4@c", airdrop_age=young)
        prepare.assert_not_called()
        self.assertNotIn("airdrop_attempts", state)
        self.assertEqual(state["airdrop_settling"], "4@c")
        state, _, _ = self.run_ensure(state, music="2@b", music_library=True,
                                      airdrop="4@c", airdrop_age=loader.ON_DEMAND_SETTLE_SECONDS)
        self.assertEqual(self.prepared, ["airdrop"])
        self.assertEqual(state["airdrop"], "4@c")
        self.assertNotIn("airdrop_settling", state)

    def test_on_demand_provider_with_unreadable_age_is_left_alone(self):
        state, _, prepare = self.run_ensure({"menubar": "10@a", "music": "2@b"}, music="2@b",
                                            music_library=True, airdrop="4@c", airdrop_age=None)
        prepare.assert_not_called()
        self.assertNotIn("airdrop_attempts", state)

    def test_restart_loop_is_paused(self):
        now = loader.time.time()
        state, inject, _ = self.run_ensure({"menubar": "9@old", "menubar_attempts": [now - 1] * 3})
        inject.assert_not_called()
        self.assertTrue(state["menubar_paused"])

    def test_old_attempts_and_idle_provider_pause_flags_expire(self):
        old = loader.time.time() - loader.REAPPLY_WINDOW - 1
        state, inject, _ = self.run_ensure({
            "menubar": "9@old",
            "menubar_attempts": [old] * 3,
            "music_attempts": [old] * 3,
            "music_paused": True,
        })
        inject.assert_called_once()
        self.assertNotIn("music_paused", state)
        self.assertNotIn("music_attempts", state)

    def test_restarted_music_provider_is_patched_without_menu_bar_restart(self):
        state, inject, prepare = self.run_ensure({"menubar": "10@a", "music": "1@old"},
                                                 music="2@b", music_library=True)
        inject.assert_not_called()
        self.assertEqual(self.prepared, ["music"])
        self.assertEqual(prepare.call_args.kwargs, {"launch": False, "expected_identity": "2@b"})

    def test_new_spotlight_process_is_patched_once_without_restarting_the_menu_bar(self):
        state, inject, _ = self.run_ensure(
            {"menubar": "10@a", "spotlight": "3@old"}, spotlight="3@new", music_library=True)
        self.assertEqual(state["spotlight"], "3@new")
        self.assertEqual(self.prepared, ["spotlight"])
        inject.assert_not_called()
        self.run_ensure(state, spotlight="3@new", music_library=True)
        self.assertEqual(self.prepared, [])

    def test_unsupported_build_pauses_quietly(self):
        with patch.dict(os.environ, {loader.ALLOW_UNVERIFIED_ENV: ""}, clear=False):
            state, inject, _ = self.run_ensure({"menubar": "9@old"}, build="99A999")
        inject.assert_not_called()
        self.assertEqual(state["unsupported_build"], "99A999")

    def test_unverified_build_allowed_by_env_continues_and_clears_when_verified(self):
        with patch.dict(os.environ, {loader.ALLOW_UNVERIFIED_ENV: "1"}, clear=False):
            state, inject, _ = self.run_ensure(
                {"menubar": "9@old", "unsupported_build": "99A999"}, build="99A999"
            )
            inject.assert_called_once()
            self.assertNotIn("unsupported_build", state)
            self.assertEqual(state["unverified_build"], "99A999")

            state, inject2, _ = self.run_ensure(
                {**state, "menubar": "10@a"}, build=loader.SUPPORTED_BUILDS[-1]
            )
            inject2.assert_not_called()
            self.assertNotIn("unverified_build", state)

    def test_unverified_build_log_names_the_setting_that_allowed_it(self):
        for source, expected in (("env", loader.ALLOW_UNVERIFIED_ENV), ("persisted", "persisted")):
            with self.subTest(source=source), \
                 patch.object(loader, "current_build", return_value="99A999"), \
                 patch.object(loader, "unverified_build_source", return_value=source), \
                 patch("sys.stderr", new=io.StringIO()) as err:
                self.assertTrue(loader.automatic_patching_allowed({}))
                self.assertIn(f"continuing because {expected}", err.getvalue())

    def test_print_status_and_build_cli_flags(self):
        for build in loader.SUPPORTED_BUILDS:
            with patch.object(loader, "current_build", return_value=build), \
                 patch.object(loader, "amfi_globally_disabled", return_value=False), \
                 patch.object(loader, "find_lldb", return_value="/test/lldb"), \
                 patch.object(loader, "menu_bar_agent_pid", return_value=None), \
                 patch.object(loader, "music_pid", return_value=None), \
                 patch.object(loader, "clock_pid", return_value=None), \
                 patch.object(loader, "spotlight_pid", return_value=None), \
                 patch.object(loader, "banner_pid", return_value=None), \
                 patch.object(loader, "airdrop_pid", return_value=None), \
                 patch.object(loader, "facetime_pid", return_value=None), \
                 patch("sys.stdout", new=io.StringIO()) as out:
                loader.print_status(False)
            self.assertIn(f"OS build: {build} (supported)", out.getvalue())

        with patch.dict(os.environ, {loader.ALLOW_UNVERIFIED_ENV: "yes"}, clear=False), \
             patch.object(loader, "current_build", return_value="99A999"), \
             patch.object(loader, "amfi_globally_disabled", return_value=False), \
             patch.object(loader, "find_lldb", return_value="/test/lldb"), \
             patch.object(loader, "menu_bar_agent_pid", return_value=None), \
             patch.object(loader, "music_pid", return_value=None), \
             patch.object(loader, "clock_pid", return_value=None), \
             patch.object(loader, "spotlight_pid", return_value=None), \
             patch.object(loader, "banner_pid", return_value=None), \
             patch.object(loader, "airdrop_pid", return_value=None), \
             patch.object(loader, "facetime_pid", return_value=None), \
             patch("sys.stdout", new=io.StringIO()) as out:
            loader.print_status(False)
        self.assertIn("OS build: 99A999 (unverified; allowed by MACISLAND_ALLOW_UNVERIFIED_BUILD)", out.getvalue())

        with patch("sys.argv", ["loader.py", "--emit-builds-header"]), \
             patch("sys.stdout", new=io.StringIO()) as out:
            loader.main()
        for build in loader.SUPPORTED_BUILDS:
            self.assertIn(f'"{build}"', out.getvalue())

        with patch.dict(os.environ, {loader.ALLOW_UNVERIFIED_ENV: ""}, clear=False), \
             patch("sys.argv", ["loader.py", "--check-build"]), \
             patch.object(loader, "current_build", return_value="99A999"), \
             patch("sys.stderr", new=io.StringIO()) as err:
            with self.assertRaises(SystemExit) as ctx:
                loader.main()
            self.assertEqual(ctx.exception.code, 1)
            self.assertIn("MACISLAND_ALLOW_UNVERIFIED_BUILD=1", err.getvalue())

        with patch.dict(os.environ, {loader.ALLOW_UNVERIFIED_ENV: "1"}, clear=False), \
             patch("sys.argv", ["loader.py", "--check-build"]), \
             patch.object(loader, "current_build", return_value="99A999"), \
             patch("sys.stderr", new=io.StringIO()) as err:
            loader.main()
            self.assertIn("unverified", err.getvalue())

    def test_busy_lock_skips_the_check(self):
        with tempfile.TemporaryDirectory() as scratch:
            library = Path(scratch) / "island.dylib"
            library.touch()
            with patch.object(loader, "LIBRARY", str(library)), \
                 (library.parent / "loader.lock").open("a") as held:
                loader.fcntl.flock(held, loader.fcntl.LOCK_EX)
                with patch.object(loader, "ensure_locked") as locked:
                    loader.ensure()
                locked.assert_not_called()


class ManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name) / "home"
        self.source = Path(self.tmp.name) / "source"
        self.source.mkdir()
        for name in ("island.dylib", "loader.py", "notch-music.dylib", "notch-call.dylib"):
            (self.source / name).write_text("new", encoding="utf-8")
        with patch.dict(os.environ, {"HOME": str(self.home)}), \
             patch("sys.argv", ["manager", "install", str(self.source)]):
            self.manager = types.ModuleType("embedded_manager")
            exec(compile(MODULAR_MANAGER, str(ROOT / "src/installer/manager.py"), "exec"),
                 self.manager.__dict__)
        for name in self.manager.LOADER_MODULES:
            (self.source / name).write_text("module", encoding="utf-8")
        self.calls = []
        self.spotlight_pid = None

        def run(*args, required=True):
            self.calls.append(args)
            if args[:2] == ("/bin/launchctl", "print"):
                output = f"\tpid = {self.spotlight_pid}\n".encode() if self.spotlight_pid else b""
                return subprocess.CompletedProcess(args, int(self.spotlight_pid is None), output, b"")
            return subprocess.CompletedProcess(args, 0, b"", b"")

        self.manager.run = run
        self.saved_preferences = {
            (domain, key): {"present": False} for domain, key, _ in self.manager.PREFERENCES
        }
        self.manager.preference = lambda domain, key: self.saved_preferences[domain, key]

        def write_preference(domain, key, saved):
            self.saved_preferences[domain, key] = saved

        self.manager.write_preference = write_preference

    def tearDown(self):
        self.tmp.cleanup()

    def existing_install(self):
        m = self.manager
        m.ROOT.mkdir(parents=True)
        m.AGENT.parent.mkdir(parents=True)
        for path in (m.ROOT / "island.dylib", m.ROOT / "loader.py", m.MUSIC, m.AGENT):
            path.write_text("old", encoding="utf-8")
        state = {"version": 2, "preferences": [], "auxiliary_existed": {}, "files": list(m.FILES)}
        m.STATE.write_bytes(plistlib.dumps(state))

    def test_legacy_receipt_retires_only_after_a_successful_install(self):
        m = self.manager
        m.LEGACY_STATE.parent.mkdir(parents=True)
        old = {"version": 1, "preferences": [], "auxiliary_existed": {},
               "files": {name: {"existed": False} for name in m.FILES if name not in m.LOADER_MODULES}}
        m.LEGACY_STATE.write_bytes(plistlib.dumps(old))
        with patch.object(m.subprocess, "run", side_effect=RuntimeError("failed")), \
             patch("sys.stderr", new=io.StringIO()), self.assertRaisesRegex(RuntimeError, "failed"):
            m.install()
        self.assertEqual(m.installation_state(), old)
        self.assertFalse(m.STATE.exists())
        with patch.object(m.subprocess, "run"), patch("sys.stdout", new=io.StringIO()):
            m.install()
        self.assertFalse(m.LEGACY_STATE.parent.exists())
        self.assertEqual(m.installation_state()["version"], 2)
        self.assertTrue(all((m.ROOT / name).is_file() for name in m.LOADER_MODULES))

    def test_removal_restores_each_preference_domain_only_once(self):
        m = self.manager
        group = m.PREFERENCES
        fallback = [("com.apple.MenuBarAgent", k, v) for _, k, v in group[:2]] + group[2:]
        for domain, key, value in fallback[:2]:
            self.saved_preferences[domain, key] = {"present": True, "value": not value}
        original = dict(self.saved_preferences)
        with patch.object(m, "active_preferences", side_effect=[group, fallback, group]), \
             patch.object(m.subprocess, "run"), patch("sys.stdout", new=io.StringIO()):
            for _ in range(3):
                m.install()
            receipt = m.installation_state()
            self.assertEqual(len(receipt["preferences"]), len(original))
            m.restore_original(receipt)
        for pair, saved in original.items():
            self.assertEqual({k: self.saved_preferences[pair][k] for k in saved}, saved)

    def test_foreign_container_files_survive_install_upgrade_and_removal(self):
        m = self.manager
        dest = m.CALL_CONTAINER_COPY
        dest.parent.mkdir(parents=True)
        dest.write_bytes(b"foreign")
        with patch.object(m.subprocess, "run"), patch("sys.stdout", new=io.StringIO()):
            m.install()
            m.install()
            self.assertEqual(m.installation_state()["call_copy_digests"], [])
            with self.assertRaises(RuntimeError):
                m.mi_state.check_call_destination(dest, m.CALL)
            m.restore_original(m.installation_state())
        self.assertEqual(dest.read_bytes(), b"foreign")

    def test_failed_upgrade_returns_to_the_working_version_and_reruns_previous_loader(self):
        self.existing_install()
        m = self.manager
        (m.ROOT / "loader-state.json").write_text('{"menubar": "new"}', encoding="utf-8")
        original_preferences = dict(self.saved_preferences)
        sub_calls = []

        def fake_subprocess_run(argv, **kwargs):
            sub_calls.append((argv, kwargs.get("check")))
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch.object(m.subprocess, "run", side_effect=fake_subprocess_run), \
             patch("sys.stderr", new=io.StringIO()), \
             self.assertRaises(subprocess.CalledProcessError):
            m.install()
        self.assertEqual((m.ROOT / "island.dylib").read_text(encoding="utf-8"), "old")
        self.assertEqual(m.AGENT.read_text(encoding="utf-8"), "old")
        self.assertFalse((m.ROOT / "loader-state.json").exists())
        self.assertEqual(sub_calls[-1], (["/usr/bin/python3", str(m.ROOT / "loader.py")], False))
        self.assertEqual(self.saved_preferences, original_preferences)
        self.assertTrue(m.STATE.is_file(), "the installation receipt must survive a failed upgrade")
        self.assertIn(("/bin/launchctl", "bootstrap", m.DOMAIN, str(m.AGENT)), self.calls)
        self.assertFalse(any(args[-1].endswith("/com.apple.campo") for args in self.calls))

    def test_successful_install_enables_the_periodic_check(self):
        self.existing_install()
        m = self.manager
        with patch.object(m.subprocess, "run") as run, patch("sys.stdout", new=io.StringIO()):
            m.install()
        run.assert_called_once()
        agent = plistlib.loads(m.AGENT.read_bytes())
        self.assertEqual(agent["ProgramArguments"][-1], "--watch")
        self.assertTrue(agent["RunAtLoad"])
        self.assertTrue(agent["KeepAlive"])
        self.assertEqual(agent["ThrottleInterval"], m.WATCHER_THROTTLE_INTERVAL)
        self.assertNotIn("StartInterval", agent)
        self.assertEqual((m.ROOT / "island.dylib").read_text(encoding="utf-8"), "new")
        # The watcher job is loaded only after the synchronous patch succeeded.
        self.assertEqual(self.calls[-2], ("/bin/launchctl", "bootstrap", m.DOMAIN, str(m.AGENT)))
        self.assertEqual(self.calls[-1], ("/bin/launchctl", "print", f"{m.DOMAIN}/com.apple.campo"))

    def test_successful_install_reloads_running_spotlight_after_menu_bar_setup(self):
        self.existing_install()
        self.spotlight_pid = 4321
        m = self.manager
        with patch.object(m.subprocess, "run"), patch("sys.stdout", new=io.StringIO()):
            m.install()
        service = f"{m.DOMAIN}/com.apple.campo"
        self.assertEqual(self.calls[-5:], [
            ("/bin/launchctl", "bootstrap", m.DOMAIN, str(m.AGENT)),
            ("/bin/launchctl", "print", service),
            ("/bin/launchctl", "kickstart", "-k", service),
            ("/bin/launchctl", "print", service),
            ("/usr/bin/python3", str(m.ROOT / "loader.py"), "--ensure", "--wait"),
        ])

    def test_loaded_but_stopped_spotlight_is_not_started(self):
        m = self.manager
        state = subprocess.CompletedProcess([], 0, b"state = not running\n", b"")
        with patch.object(m, "run", return_value=state) as run:
            m.reload_running_spotlight()
        run.assert_called_once_with("/bin/launchctl", "print",
                                    f"{m.DOMAIN}/com.apple.campo", required=False)

    def test_failed_agent_setup_does_not_reload_spotlight(self):
        self.existing_install()
        self.spotlight_pid = 4321
        m = self.manager
        original_run = m.run

        def fail_bootstrap(*args, **kwargs):
            result = original_run(*args, **kwargs)
            if args[:2] == ("/bin/launchctl", "bootstrap") and kwargs.get("required", True):
                raise subprocess.CalledProcessError(1, args)
            return result

        with patch.object(m, "run", side_effect=fail_bootstrap), \
             patch.object(m.subprocess, "run"), patch("sys.stderr", new=io.StringIO()), \
             self.assertRaises(subprocess.CalledProcessError):
            m.install()
        self.assertEqual((m.ROOT / "island.dylib").read_text(encoding="utf-8"), "old")
        self.assertFalse(any(args[-1].endswith("/com.apple.campo") for args in self.calls))

    def test_spotlight_reload_failure_does_not_roll_back_a_successful_install(self):
        self.existing_install()
        self.spotlight_pid = 4321
        m = self.manager
        original_run = m.run

        def fail_reload(*args, **kwargs):
            result = original_run(*args, **kwargs)
            if args[:3] == ("/bin/launchctl", "kickstart", "-k"):
                raise subprocess.CalledProcessError(1, args)
            return result

        with patch.object(m, "run", side_effect=fail_reload), \
             patch.object(m.subprocess, "run"), patch("sys.stdout", new=io.StringIO()), \
             patch("sys.stderr", new=io.StringIO()) as stderr:
            m.install()
        self.assertIn("Could not reload Spotlight", stderr.getvalue())
        self.assertEqual((m.ROOT / "island.dylib").read_text(encoding="utf-8"), "new")
        self.assertTrue(m.AGENT.is_file())
        self.assertTrue(m.STATE.is_file())

    def test_removal_stops_periodic_check_prefers_staged_loader_and_survives_stop_failure(self):
        self.existing_install()
        m = self.manager
        original_run = m.run

        def fail_stop_providers(*args, **kwargs):
            self.calls.append(args)
            if "--stop-providers" in args:
                self.assertFalse(kwargs.get("required", True))
                return subprocess.CompletedProcess(args, 1, b"", b"stop failed")
            return original_run(*args, **kwargs)

        with patch.object(m, "run", side_effect=fail_stop_providers):
            state = plistlib.loads(m.STATE.read_bytes())
            m.restore_original(state)
        self.assertEqual(self.calls[0], ("/bin/launchctl", "bootout", m.DOMAIN, str(m.AGENT)))
        self.assertIn(("/usr/bin/python3", str(self.source / "loader.py"), "--stop-providers", "--json"), self.calls)
        self.assertFalse(m.STATE.exists())

    def test_stop_installed_providers_parses_json_and_legacy_fallback(self):
        self.existing_install()
        m = self.manager
        with patch.object(
            m, "run", return_value=subprocess.CompletedProcess([], 0, b'{"stopped": ["music", "spotlight"]}\n', b"")
        ):
            self.assertTrue(m._stop_installed_providers(required=False))
        with patch.object(
            m, "run", return_value=subprocess.CompletedProcess([], 0, b'{"stopped": ["music"]}\n', b"")
        ):
            self.assertFalse(m._stop_installed_providers(required=False))
        with patch.object(
            m, "run", return_value=subprocess.CompletedProcess([], 0, b"Stopped patched Spotlight\n", b"")
        ):
            self.assertTrue(m._stop_installed_providers(required=False))

    def test_agent_definition_propagates_allow_unverified_build_only_when_enabled(self):
        m = self.manager
        with patch.dict(os.environ, {m.ALLOW_UNVERIFIED_ENV: ""}, clear=False):
            self.assertNotIn("EnvironmentVariables", m.agent_definition())
        with patch.dict(os.environ, {m.ALLOW_UNVERIFIED_ENV: "1"}, clear=False):
            self.assertEqual(
                m.agent_definition().get("EnvironmentVariables"),
                {m.ALLOW_UNVERIFIED_ENV: "1"},
            )

    def test_install_persists_clears_and_rolls_back_allow_unverified_file(self):
        self.existing_install()
        m = self.manager
        with patch.dict(os.environ, {m.ALLOW_UNVERIFIED_ENV: "1"}, clear=False), \
             patch.object(m.subprocess, "run"), patch("sys.stdout", new=io.StringIO()):
            m.install()
        self.assertTrue(m.ALLOW_UNVERIFIED_FILE.is_file())
        self.assertEqual(m.ALLOW_UNVERIFIED_FILE.stat().st_mode & 0o777, 0o600)

        # Failed upgrade without the flag must restore the prior allow-unverified marker.
        def fail_loader(argv, **kwargs):
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(1, argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        with patch.dict(os.environ, {m.ALLOW_UNVERIFIED_ENV: ""}, clear=False), \
             patch.object(m.subprocess, "run", side_effect=fail_loader), \
             patch("sys.stderr", new=io.StringIO()), \
             self.assertRaises(subprocess.CalledProcessError):
            m.install()
        self.assertTrue(m.ALLOW_UNVERIFIED_FILE.is_file())

        # Successful reinstall without the flag clears the marker cleanly.
        with patch.dict(os.environ, {m.ALLOW_UNVERIFIED_ENV: ""}, clear=False), \
             patch.object(m.subprocess, "run"), patch("sys.stdout", new=io.StringIO()):
            m.install()
        self.assertFalse(m.ALLOW_UNVERIFIED_FILE.exists())

    def test_partial_sip_falls_back_to_menu_bar_agent_preferences(self):
        m = self.manager
        partial_sip = subprocess.CompletedProcess(
            ["/usr/bin/csrutil", "status"], 0,
            b"System Integrity Protection status: unknown (Custom Configuration).\n"
            b"\tDebugging Restrictions: disabled\n"
            b"\tFilesystem Protections: enabled\n",
            b"",
        )
        with patch.object(m, "run", return_value=partial_sip), \
             patch.object(m, "group_container_accessible", return_value=False):
            prefs = m.active_preferences()
        self.assertEqual(
            prefs,
            [
                ("com.apple.MenuBarAgent", "ShowSoftwareNotch", False),
                ("com.apple.MenuBarAgent", "EmulateCenterHUD", True),
                ("com.apple.campo", "SupportsIslandMitosis", True),
            ],
        )
        full_off = subprocess.CompletedProcess(
            ["/usr/bin/csrutil", "status"], 0,
            b"System Integrity Protection status: disabled.\n",
            b"",
        )
        with patch.object(m, "run", return_value=full_off):
            self.assertEqual(m.active_preferences(), m.PREFERENCES)

    def test_unmanaged_symlinks_are_not_replaced(self):
        m = self.manager
        m.ROOT.mkdir(parents=True)
        m.AGENT.parent.mkdir(parents=True)
        external_target = Path(self.tmp.name) / "external-island.dylib"
        external_target.write_text("external", encoding="utf-8")
        external_target.chmod(0o600)
        (m.ROOT / "island.dylib").symlink_to(external_target)
        with self.assertRaisesRegex(RuntimeError, "unmanaged"):
            m.install()
        self.assertFalse(m.STATE.exists())
        self.assertTrue((m.ROOT / "island.dylib").is_symlink())
        self.assertEqual(os.readlink(m.ROOT / "island.dylib"), str(external_target))
        self.assertEqual(external_target.stat().st_mode & 0o777, 0o600)


class LoadTests(unittest.TestCase):
    def test_overload_threshold_scales_with_cpu_count(self):
        limit = loader.HIGH_LOAD_PER_CPU * 10
        self.assertFalse(loader.system_overloaded(load=limit, cpus=10))
        self.assertTrue(loader.system_overloaded(load=limit + 0.1, cpus=10))

    def test_unreadable_load_average_does_not_block_patching(self):
        with patch.object(loader.os, "getloadavg", side_effect=OSError):
            self.assertFalse(loader.system_overloaded())


class ProcessAgeTests(unittest.TestCase):
    def age(self, text, returncode=0):
        done = subprocess.CompletedProcess([], returncode, stdout=text, stderr="")
        with patch.object(loader.subprocess, "run", return_value=done):
            return loader.process_age("7")

    def test_ps_elapsed_time_formats(self):
        self.assertEqual(self.age("00:00\n"), 0)
        self.assertEqual(self.age("  17:53\n"), 17 * 60 + 53)
        self.assertEqual(self.age("06:00:55\n"), 6 * 3600 + 55)
        self.assertEqual(self.age("01-06:00:55\n"), 86400 + 6 * 3600 + 55)

    def test_unreadable_age(self):
        self.assertIsNone(self.age("", returncode=1))
        self.assertIsNone(self.age("garbage\n"))
        self.assertIsNone(loader.process_age(None))

    def test_only_on_demand_providers_wait(self):
        specs = {spec.name: spec for spec in loader.PROVIDERS}
        self.assertEqual({name for name, spec in specs.items() if spec.on_demand}, {"airdrop", "facetime"})
        with patch.object(loader, "process_age", return_value=1):
            self.assertTrue(loader.provider_settling(specs["airdrop"], "7"))
            self.assertFalse(loader.provider_settling(specs["banner"], "7"))
        with patch.object(loader, "process_age", return_value=loader.ON_DEMAND_SETTLE_SECONDS):
            self.assertFalse(loader.provider_settling(specs["airdrop"], "7"))


class DiagnosticsAndWatcherTests(unittest.TestCase):
    def test_parse_sip_status_variants(self):
        disabled = loader.parse_sip_status("System Integrity Protection status: disabled.\n")
        self.assertEqual(disabled["mode"], "disabled")
        self.assertTrue(disabled["allows_debugging"])
        self.assertFalse(disabled["filesystem_protected"])

        partial = loader.parse_sip_status(
            "System Integrity Protection status: unknown (Custom Configuration).\n"
            "\tDebugging Restrictions: disabled\n"
            "\tFilesystem Protections: enabled\n"
        )
        self.assertEqual(partial["mode"], "partial_debug")
        self.assertTrue(partial["allows_debugging"])
        self.assertTrue(partial["filesystem_protected"])

        enabled = loader.parse_sip_status("System Integrity Protection status: enabled.\n")
        self.assertEqual(enabled["mode"], "enabled")
        self.assertFalse(enabled["allows_debugging"])
        self.assertTrue(enabled["filesystem_protected"])

    def test_probe_lldb_attach_outcomes(self):
        class FakeTarget:
            pid = 4242
            def kill(self): pass
            def wait(self, timeout=None): pass

        with patch.object(loader.subprocess, "Popen", return_value=FakeTarget()), \
             patch.object(loader.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "Process 4242 detached\n", "")):
            ok, detail = loader.probe_lldb_attach("/test/lldb")
        self.assertTrue(ok)
        self.assertEqual(detail, "ok")

        with patch.object(loader.subprocess, "Popen", return_value=FakeTarget()), \
             patch.object(loader.subprocess, "run", side_effect=subprocess.TimeoutExpired(["lldb"], 15)):
            ok, detail = loader.probe_lldb_attach("/test/lldb")
        self.assertFalse(ok)
        self.assertIn("DevToolsSecurity", detail)

        with patch.object(loader.subprocess, "Popen", return_value=FakeTarget()), \
             patch.object(loader.subprocess, "run", return_value=subprocess.CompletedProcess([], -4, "", "")):
            ok, detail = loader.probe_lldb_attach("/test/lldb")
        self.assertFalse(ok)
        self.assertIn("signal 4", detail)

    def test_check_install_env_partial_sip_guidance(self):
        partial_sip = {"mode": "partial_debug", "allows_debugging": True, "filesystem_protected": True, "raw": ""}
        disabled_sip = {"mode": "disabled", "allows_debugging": True, "filesystem_protected": False, "raw": ""}
        not_ready = {"dev_tools_enabled": False, "developer_group": False, "ready": False}
        ready = {"dev_tools_enabled": True, "developer_group": True, "ready": True}

        with patch.object(loader, "parse_sip_status", return_value=partial_sip), \
             patch.object(loader, "find_lldb", return_value="/test/lldb"), \
             patch.object(loader, "check_debug_access", return_value=not_ready), \
             patch("sys.stderr", new=io.StringIO()) as err:
            with self.assertRaises(SystemExit) as ctx:
                loader.check_install_env()
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("DevToolsSecurity -enable", err.getvalue())
        self.assertIn("_developer", err.getvalue())

        with patch.object(loader, "parse_sip_status", return_value=disabled_sip), \
             patch.object(loader, "find_lldb", return_value="/test/lldb"), \
             patch.object(loader, "check_debug_access", return_value=not_ready), \
             patch.object(loader, "probe_lldb_attach", return_value=(True, "ok")):
            loader.check_install_env()

        with patch.object(loader, "parse_sip_status", return_value=disabled_sip), \
             patch.object(loader, "find_lldb", return_value="/test/lldb"), \
             patch.object(loader, "check_debug_access", return_value=not_ready), \
             patch.object(loader, "probe_lldb_attach", return_value=(False, "attach failed")), \
             patch("sys.stderr", new=io.StringIO()) as err:
            with self.assertRaises(SystemExit) as ctx:
                loader.check_install_env()
        self.assertEqual(ctx.exception.code, 1)
        self.assertIn("attach failed", err.getvalue())
        self.assertIn("DevToolsSecurity -enable", err.getvalue())
        self.assertIn("_developer", err.getvalue())

        with patch.object(loader, "parse_sip_status", return_value=partial_sip), \
             patch.object(loader, "find_lldb", return_value="/test/lldb"), \
             patch.object(loader, "check_debug_access", return_value=ready), \
             patch.object(loader, "probe_lldb_attach", return_value=(True, "ok")):
            loader.check_install_env()

    def test_doctor_json_and_text_report(self):
        fake_displays = [{"id": 1, "builtin": True, "width": 1800, "height": 1169, "scale": 2.0, "notch": [220, 38]}]
        with patch("sys.argv", ["loader.py", "--doctor", "--json"]), \
             patch.object(loader, "current_build", return_value=loader.SUPPORTED_BUILDS[-1]), \
             patch.object(loader, "parse_sip_status", return_value={"mode": "disabled", "allows_debugging": True, "filesystem_protected": False, "raw": ""}), \
             patch.object(loader, "amfi_globally_disabled", return_value=False), \
             patch.object(loader, "check_debug_access", return_value={"dev_tools_enabled": True, "developer_group": True, "ready": True}), \
             patch.object(loader, "find_lldb", return_value="/test/lldb"), \
             patch.object(loader, "probe_lldb_attach", return_value=(True, "ok")), \
             patch.object(loader, "detect_displays", return_value=fake_displays), \
             patch.object(loader, "menu_bar_agent_pid", return_value=123), \
             patch.object(loader, "music_pid", return_value=None), \
             patch.object(loader, "clock_pid", return_value=None), \
             patch.object(loader, "spotlight_pid", return_value=None), \
             patch.object(loader, "banner_pid", return_value=None), \
             patch.object(loader, "airdrop_pid", return_value=None), \
             patch.object(loader, "facetime_pid", return_value=None), \
             patch.object(loader, "process_identity", side_effect=lambda pid: pid and f"{pid}@t"), \
             patch("sys.stdout", new=io.StringIO()) as out:
            loader.main()
        payload = loader.json.loads(out.getvalue())
        self.assertEqual(payload["os_build"], loader.SUPPORTED_BUILDS[-1])
        self.assertEqual(payload["displays"], fake_displays)
        self.assertEqual(payload["lldb_probe"], {"ok": True, "detail": "ok"})
        self.assertIn("banner", payload["providers"])
        self.assertIn("airdrop", payload["providers"])
        self.assertIn("facetime", payload["providers"])
        self.assertIn("architecture", payload)
        self.assertIn("scene_audit", payload)

    def test_event_reader_consumes_all_ready_lines_and_keeps_split_events(self):
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd, "rb", buffering=0) as source, os.fdopen(write_fd, "wb", buffering=0) as writer:
            reader = loader.mi_watch.EventReader(source)
            writer.write(b"unrelated\nClockAngel\ncom.apple.In")
            self.assertTrue(reader.read(0))
            self.assertIsNone(reader.read(0))
            writer.write(b"CallService\n")
            self.assertTrue(reader.read(0))
            writer.close()
            self.assertFalse(reader.read(0))
            self.assertTrue(reader.eof)

    def test_unknown_age_is_not_reported_as_a_confirmed_grace_period(self):
        spec = next(item for item in loader.PROVIDERS if item.name == "airdrop")
        with patch.object(loader, "airdrop_pid", return_value="4"), \
             patch.object(loader, "process_identity", return_value="4@test"), \
             patch.object(loader, "process_age", return_value=None):
            report = loader.provider_report({}, spec)
            self.assertFalse(report["settling"])
            self.assertIn("error", report)

    def test_arch_detection_declines_ambiguous_or_unknown_slices(self):
        import mi_processes
        for choices in ([], ["arm64"], ["arm64e", "arm64e.x1"]):
            with patch.object(mi_processes, "macho_slices", return_value=choices), \
                 patch.object(mi_processes, "probe_best_slice", return_value=None):
                self.assertFalse(loader.detect_executable_arch(__file__)["supported"])

    def test_macho_slices_and_arm64e_x1_detection_and_mismatch(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            thin_e = root / "island.dylib"
            thin_x1 = root / "island-x1.dylib"
            fat = root / "MenuBarAgent"
            thin_e.write_bytes(struct.pack("<IIII", 0xFEEDFACF, loader.CPU_TYPE_ARM64, 0x80000002, 0))
            thin_x1.write_bytes(struct.pack("<IIII", 0xFEEDFACF, loader.CPU_TYPE_ARM64, 0x8000000C, 0))
            fat.write_bytes(
                struct.pack(">II", 0xCAFEBABE, 2)
                + struct.pack(">IIIII", loader.CPU_TYPE_ARM64, 0x80000002, 0, 0, 0)
                + struct.pack(">IIIII", loader.CPU_TYPE_ARM64, 0x8000000C, 0, 0, 0)
            )
            self.assertEqual(loader.macho_slices(thin_e), ["arm64e"])
            self.assertEqual(loader.macho_slices(thin_x1), ["arm64e.x1"])
            self.assertEqual(loader.macho_slices(fat), ["arm64e", "arm64e.x1"])

            with patch.object(loader.sys, "platform", "darwin"), \
                 patch.object(
                     loader.subprocess,
                     "run",
                     return_value=subprocess.CompletedProcess([], 0, f"{loader.CPU_TYPE_ARM64} 12\n", ""),
                 ):
                detected = loader.detect_executable_arch(str(fat))
            self.assertEqual(detected["arch"], "arm64e.x1")
            self.assertTrue(detected["supported"])
            self.assertEqual(detected["source"], "macho_best_slice")

            with patch.object(loader, "LIBRARY", str(thin_e)):
                mismatch = loader.installed_library_arches("arm64e.x1")
            self.assertTrue(mismatch["mismatch"])
            with patch.object(loader, "LIBRARY", str(thin_x1)):
                matched = loader.installed_library_arches("arm64e.x1")
            self.assertFalse(matched["mismatch"])

    def test_inject_prewarms_clock_provider_on_install_only(self):
        with tempfile.TemporaryDirectory() as scratch:
            library = Path(scratch) / "island.dylib"
            library.touch()
            with patch.object(loader, "LIBRARY", str(library)), \
                 patch.object(loader, "require_supported_build"), \
                 patch.object(loader, "amfi_globally_disabled", return_value=False), \
                 patch.object(loader, "find_lldb", return_value="/test/lldb"), \
                 patch.object(loader.subprocess, "check_output", return_value="status: disabled"), \
                 patch.object(loader, "menu_bar_agent_pid", return_value=123), \
                 patch.object(loader, "is_traced", return_value=False), \
                 patch.object(loader, "music_pid", return_value=None), \
                 patch.object(loader, "clock_pid", return_value=None), \
                 patch.object(loader, "spotlight_pid", return_value=None), \
                 patch.object(loader, "banner_pid", return_value=None), \
                 patch.object(loader, "airdrop_pid", return_value=None), \
                 patch.object(loader, "facetime_pid", return_value=None), \
                 patch.object(loader, "process_identity", side_effect=lambda pid: pid and f"{pid}@t"), \
                 patch.object(loader, "prepare_spec_safely", return_value=None) as prep, \
                 patch.object(loader, "debugger_load", return_value=456):
                loader.inject({})
            launches = {c.args[0].name: c.kwargs.get("launch") for c in prep.call_args_list}
            self.assertEqual(
                launches,
                {"music": True, "clock": True, "spotlight": False, "banner": False, "airdrop": False, "facetime": False},
            )
            libs = {c.args[0].name: c.args[1].name for c in prep.call_args_list}
            self.assertEqual(libs["facetime"], "notch-call.dylib")
            self.assertEqual(libs["airdrop"], "notch-music.dylib")

    def test_scene_audit_summary_and_doctor_report_flagged_clients(self):
        with tempfile.TemporaryDirectory() as tmp:
            audit_dir = Path(tmp)
            flag = loader.set_scene_audit_enabled(True, audit_dir=audit_dir)
            self.assertTrue(flag.is_file())
            starved = {
                "event": "scene_settings",
                "family": "elementView",
                "client": "com.apple.VoiceMemos",
                "elementKind": "voicememos",
                "layoutMode": "expanded",
                "notch": {"w": 220.0, "h": 38.0},
                "viewport": {"w": 360.0, "h": 140.0},
                "native": {"min": {"w": 260.0, "h": 80.0}, "max": {"w": 380.0, "h": 220.0}},
                "policy": {"extendsBelow": True, "intersects": True, "shortHeight": 0.0},
                "patched": {
                    "min": {"w": 360.0, "h": 114.0},
                    "max": {"w": 480.0, "h": 254.0},
                    "margins": {"top": 46.0, "leading": 12.0, "bottom": 12.0, "trailing": 12.0},
                    "canonicalObstructionRect": {"x": 69.0, "y": 0.0, "w": 222.0, "h": 40.0},
                },
            }
            (audit_dir / loader.AUDIT_LOG_NAME).write_text(
                loader.json.dumps(starved) + "\n", encoding="utf-8"
            )
            summary = loader.summarize_scene_audit(audit_dir=audit_dir)
            self.assertTrue(summary["enabled"])
            self.assertEqual(summary["clients_seen"], ["com.apple.VoiceMemos"])
            self.assertEqual(len(summary["flagged_scenes"]), 1)
            self.assertIn("MIN_WING_STARVED", summary["flagged_scenes"][0]["flags"])

            with patch.object(loader, "scene_audit_dir", return_value=audit_dir), \
                 patch.object(loader, "current_build", return_value=loader.SUPPORTED_BUILDS[-1]), \
                 patch.object(loader, "parse_sip_status", return_value={"mode": "disabled", "allows_debugging": True, "filesystem_protected": False, "raw": ""}), \
                 patch.object(loader, "amfi_globally_disabled", return_value=False), \
                 patch.object(loader, "check_debug_access", return_value={"dev_tools_enabled": True, "developer_group": True, "ready": True}), \
                 patch.object(loader, "find_lldb", return_value="/test/lldb"), \
                 patch.object(loader, "probe_lldb_attach", return_value=(True, "ok")), \
                 patch.object(loader, "detect_executable_arch", return_value={"arch": "arm64e", "supported": True, "cpu_subtype": 2, "available_slices": ["arm64e", "arm64e.x1"], "source": "macho_best_slice"}), \
                 patch.object(loader, "installed_library_arches", return_value={"island": ["arm64e"], "provider": ["arm64e"], "mismatch": False}), \
                 patch.object(loader, "detect_displays", return_value=[]), \
                 patch.object(loader, "menu_bar_agent_pid", return_value=None), \
                 patch.object(loader, "music_pid", return_value=None), \
                 patch.object(loader, "clock_pid", return_value=None), \
                 patch.object(loader, "spotlight_pid", return_value=None), \
                 patch.object(loader, "banner_pid", return_value=None), \
                 patch.object(loader, "airdrop_pid", return_value=None), \
                 patch.object(loader, "facetime_pid", return_value=None), \
                 patch("sys.stdout", new=io.StringIO()) as out:
                loader.print_doctor()
            text = out.getvalue()
            self.assertIn("Executable slice: arm64e (available: arm64e, arm64e.x1", text)
            self.assertIn("Flagged scene: com.apple.VoiceMemos [expanded_platter] -> MIN_WING_STARVED", text)

            loader.clear_scene_audit(audit_dir=audit_dir)
            loader.set_scene_audit_enabled(False, audit_dir=audit_dir)
            self.assertFalse(flag.exists())
            self.assertFalse((audit_dir / loader.AUDIT_LOG_NAME).exists())

    def test_persisted_allow_unverified_file_honored_and_overridden_by_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            library = Path(tmp) / "island.dylib"
            library.touch()
            marker = library.with_name(loader.ALLOW_UNVERIFIED_FILE_NAME)
            marker.write_text("1\n", encoding="utf-8")
            marker.chmod(0o600)
            clean_env = {k: v for k, v in os.environ.items() if k != loader.ALLOW_UNVERIFIED_ENV}
            with patch.object(loader, "LIBRARY", str(library)), \
                 patch.dict(os.environ, clean_env, clear=True):
                self.assertEqual(loader.unverified_build_source(), "persisted")
                self.assertTrue(loader.allow_unverified_build())
                self.assertIn("persisted install setting", loader.format_unverified_status())
            with patch.object(loader, "LIBRARY", str(library)), \
                 patch.dict(os.environ, {loader.ALLOW_UNVERIFIED_ENV: "0"}, clear=False):
                self.assertIsNone(loader.unverified_build_source())
                self.assertFalse(loader.allow_unverified_build())
            marker.chmod(0o666)
            with patch.object(loader, "LIBRARY", str(library)), \
                 patch.dict(os.environ, clean_env, clear=True):
                self.assertFalse(loader.allow_unverified_build())

    def test_watch_parses_frontboard_events_and_debounces(self):
        self.assertEqual(
            loader.parse_connected_provider("Client process connected: [app<application.com.apple.ClockAngel.1(502)>:99]"),
            "clock",
        )
        self.assertEqual(
            loader.parse_connected_provider("Client process connected: [osservice<com.apple.controlcenter(502)>:1298]"),
            "banner",
        )
        self.assertEqual(
            loader.parse_connected_provider("Client process connected: [osservice<com.apple.sharing.airdropui(502)>:57480]"),
            "airdrop",
        )
        self.assertEqual(
            loader.parse_connected_provider("Client process connected: [app<application.com.apple.InCallService.1(502)>:64277]"),
            "facetime",
        )
        self.assertIsNone(
            loader.parse_connected_provider("Client process connected: [app<application.com.example.App(502)>:55]")
        )

        read_fd, write_fd = os.pipe()
        read_file = os.fdopen(read_fd, "r", encoding="utf-8")
        write_file = os.fdopen(write_fd, "w", encoding="utf-8")
        write_file.write("Client process connected: [app<application.com.apple.ClockAngel(502)>:77]\n")
        write_file.write("Client process connected: [app<application.com.apple.MediaRemoteUIService(502)>:78]\n")
        write_file.close()

        class FakeStream:
            def __init__(self, stdout):
                self.stdout = stdout
                self.terminated = False
            def terminate(self):
                self.terminated = True
            def wait(self, timeout=None):
                return 0

        fake_stream = FakeStream(read_file)
        try:
            with patch.object(loader.subprocess, "Popen", return_value=fake_stream), \
                 patch.object(loader, "ensure") as ensure_mock:
                loader.watch(fallback_interval=0.05, debounce=0.05, max_cycles=1)
        finally:
            read_file.close()

        # Startup ensure(wait=True) + single debounced ensure() for both lines
        self.assertEqual(ensure_mock.call_count, 2)
        self.assertTrue(fake_stream.terminated)

    def test_stage_provider_library_mirrors_into_sandbox_container_safely(self):
        facetime_spec = next(spec for spec in loader.PROVIDERS if spec.name == "facetime")
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            container_lib = fake_home / "Library/Containers/com.apple.InCallService/Data/Library"
            container_lib.mkdir(parents=True)
            src_dir = fake_home / "Library/MacIsland"
            src_dir.mkdir(parents=True)
            src = src_dir / "notch-call.dylib"
            src.write_bytes(b"mach-o-v1")
            src.chmod(0o755)
            with patch.object(loader.Path, "home", return_value=fake_home):
                staged = loader.stage_provider_library(facetime_spec, src)
                self.assertEqual(staged, container_lib / "MacIsland/notch-call.dylib")
                self.assertEqual(staged.read_bytes(), b"mach-o-v1")
                receipt = {"version": 2, "call_copy_digests": [loader.mi_state.file_digest(staged)]}
                (src_dir / "installation.plist").write_bytes(plistlib.dumps(receipt))
                # Updating the source bytes refreshes the staged copy atomically.
                src.write_bytes(b"mach-o-v2")
                staged2 = loader.stage_provider_library(facetime_spec, src)
                self.assertEqual(staged2, staged)
                self.assertEqual(staged2.read_bytes(), b"mach-o-v2")
                staged2.write_bytes(b"unrelated file")
                with self.assertRaisesRegex(RuntimeError, "unmanaged"):
                    loader.stage_provider_library(facetime_spec, src)
                self.assertEqual(staged2.read_bytes(), b"unrelated file")
                # Non-sandboxed providers return their original path unchanged.
                music_spec = next(spec for spec in loader.PROVIDERS if spec.name == "music")
                self.assertEqual(loader.stage_provider_library(music_spec, src), src)


if __name__ == "__main__":
    unittest.main()
