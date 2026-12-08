"""Windows supervisor fixtures: real Job Objects and real suspended launches.

No AGY binary, no network. The fixture executable is a native ``.exe`` built
from the standard distlib console-script launcher (the same mechanism pip uses
for ``console_scripts``) with an appended zip whose ``__main__.py`` holds the
fixture body. Batch/``.cmd`` shims are never used.
"""
import ctypes
import errno
import io
import json
import os
import platform
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import test_runner as contract  # module import keeps RunnerTests out of this module's namespace
from hea_runtime import runner as runner_module
from hea_runtime.runner import AGYError, AGYRunner, RunnerConfig

IS_WINDOWS = os.name == "nt"
REPO = Path(__file__).resolve().parents[1]
HEADER = "import json, os, signal, subprocess, sys, time\n"
SUCCESS = contract.SUCCESS
STEP = "print(json.dumps({'event':'step_update','step_update':{'step_index':1}}), flush=True)\n"
CREATE_SUSPENDED = 0x00000004
CREATE_NO_WINDOW = 0x08000000
SYNCHRONIZE = 0x00100000
PROCESS_TERMINATE = 0x0001
PROCESS_DUP_HANDLE = 0x0040
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DUPLICATE_SAME_ACCESS = 0x00000002
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x00000102


def _launcher_template():
    name = "t64-arm.exe" if platform.machine().lower() in {"arm64", "aarch64"} else "t64.exe"
    candidates = []
    override = os.environ.get("HEA_WINDOWS_TEST_LAUNCHER")
    if override:
        candidates.append(Path(override))
    for base in dict.fromkeys((sys.prefix, sys.base_prefix, sys.exec_prefix)):
        candidates.append(Path(base, "Lib", "site-packages", "pip", "_vendor", "distlib", name))
    for candidate in candidates:
        if candidate.is_file():
            return candidate.read_bytes()
    return None


LAUNCHER = _launcher_template() if IS_WINDOWS else None
FIXTURE_PYTHON = getattr(sys, "_base_executable", None) or sys.executable


def write_fixture_exe(path, body):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("__main__.py", HEADER + body)
    shebang = b'#!"' + FIXTURE_PYTHON.encode("utf-8") + b'"\r\n'
    Path(path).write_bytes(LAUNCHER + shebang + archive.getvalue())
    return Path(path)


def spawn_line(code, creationflags=0):
    """Fixture source line that starts a detached-from-stdio grandchild Python."""
    return (f"subprocess.Popen([sys.executable, '-c', {code!r}], stdin=subprocess.DEVNULL,"
            f" stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags={creationflags:#x})\n")


def late_writer(marker, delay):
    return f"import time; time.sleep({delay}); open({str(marker)!r}, 'w').write('escaped')"


def _kernel32():
    from ctypes import wintypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.GetCurrentProcess.restype = wintypes.HANDLE
    k.DuplicateHandle.argtypes = [wintypes.HANDLE, wintypes.HANDLE, wintypes.HANDLE,
                                  ctypes.POINTER(wintypes.HANDLE), wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.DuplicateHandle.restype = wintypes.BOOL
    k.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    k.WaitForSingleObject.restype = wintypes.DWORD
    k.CloseHandle.argtypes = [wintypes.HANDLE]
    k.CloseHandle.restype = wintypes.BOOL
    k.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    k.IsProcessInJob.restype = wintypes.BOOL
    k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k.OpenProcess.restype = wintypes.HANDLE
    k.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    k.TerminateProcess.restype = wintypes.BOOL
    k.GetHandleInformation.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    k.GetHandleInformation.restype = wintypes.BOOL
    k.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                             ctypes.POINTER(wintypes.DWORD)]
    k.QueryFullProcessImageNameW.restype = wintypes.BOOL
    return k


def _duplicate_into_self(pid, remote_handle):
    """Duplicate a handle owned by ``pid`` into this (unjobbed) test process."""
    from ctypes import wintypes
    k = _kernel32()
    source = k.OpenProcess(PROCESS_DUP_HANDLE, False, pid)
    if not source:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        out = wintypes.HANDLE()
        me = k.GetCurrentProcess()
        if not k.DuplicateHandle(source, wintypes.HANDLE(remote_handle), me, ctypes.byref(out),
                                 0, False, DUPLICATE_SAME_ACCESS):
            raise ctypes.WinError(ctypes.get_last_error())
        return out
    finally:
        k.CloseHandle(source)


def _wait_until(predicate, seconds):
    deadline = time.monotonic() + seconds
    while not predicate():
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.01)
    return True


class _RunnerOs:
    """Stand-in for the runner module's ``os`` only, so a test can perturb the
    reader threads' ``os.read`` without patching ``os`` for the whole process."""

    def __init__(self, read):
        self.read = read

    def __getattr__(self, name):
        return getattr(os, name)


def stdout_reader_read(after_first_line):
    """``os.read`` replacement: real reads everywhere, except that the stdout
    reader thread, once it has received a complete line, calls
    ``after_first_line(fd, n)`` for every later read."""
    real = os.read
    seen = bytearray()

    def read(fd, n):
        if threading.current_thread().name != "agy-stdout-reader":
            return real(fd, n)
        if b"\n" in seen:
            return after_first_line(real, fd, n)
        chunk = real(fd, n)
        seen.extend(chunk)
        return chunk
    return read


class _ProcessWitness:
    """Holds a private SYNCHRONIZE handle to a process the runner created."""

    def __init__(self):
        self.handle = None

    def capture(self, process_handle):
        from ctypes import wintypes
        k = _kernel32()
        out = wintypes.HANDLE()
        me = k.GetCurrentProcess()
        if not k.DuplicateHandle(me, wintypes.HANDLE(int(process_handle)), me, ctypes.byref(out),
                                 SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, 0):
            raise ctypes.WinError(ctypes.get_last_error())
        self.handle = out

    def has_exited(self, timeout_ms=0):
        return _kernel32().WaitForSingleObject(self.handle, timeout_ms) == WAIT_OBJECT_0

    def close(self):
        if self.handle:
            _kernel32().CloseHandle(self.handle)
            self.handle = None


class WindowsFixtureMixin:
    def require_launcher(self):
        if LAUNCHER is None:
            self.skipTest("distlib console-script launcher (t64.exe) not found; set HEA_WINDOWS_TEST_LAUNCHER")

    def make_runner(self, root, body, **config):
        self.require_launcher()
        command = write_fixture_exe(Path(root) / "agy-fixture.exe", body)
        return AGYRunner(RunnerConfig(command=str(command), workspace=str(root), **config))

    @staticmethod
    def wait_for(path, seconds):
        deadline = time.monotonic() + seconds
        while not Path(path).exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        return Path(path).exists()


@unittest.skipUnless(IS_WINDOWS, "Windows supervisor")
class WindowsRunnerTests(WindowsFixtureMixin, contract.RunnerTests):
    """Runs the full cross-platform runner contract against the Windows supervisor."""

    platform = "nt"

    def test_real_ndjson_newline_is_accepted(self):
        with tempfile.TemporaryDirectory() as temp:
            payload = json.dumps({"event": "result", "result": {
                "status": "SUCCESS", "response": "real line ending"}}).encode() + bytes([10])
            runner = self.make_runner(Path(temp), f"sys.stdout.buffer.write({payload!r})\n")
            self.assertEqual(runner.run("x").response, "real line ending")

    def test_descendant_is_stopped_when_leader_exits_after_success(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "descendant-escaped"
            spawned = root / "spawned"
            body = (spawn_line(late_writer(marker, 0.8))
                    + f"open({str(spawned)!r}, 'w').write('yes')\n" + SUCCESS)
            runner = self.make_runner(root, body)
            self.assertEqual(runner.run("x").response, "ok")
            self.assertTrue(spawned.exists())
            time.sleep(1.5)
            self.assertFalse(marker.exists(), "owned descendant survived its leader")

    def test_descendant_control_escapes_without_supervisor(self):
        # Control for the test above: the same fixture, launched without the
        # runner's Job Object, leaves the descendant running.
        self.require_launcher()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "descendant-escaped"
            exe = write_fixture_exe(root / "agy-fixture.exe", spawn_line(late_writer(marker, 0.5)))
            subprocess.run([str(exe)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, timeout=20)
            self.assertTrue(self.wait_for(marker, 5), "control descendant did not run")

    def test_descendant_requesting_job_breakaway_is_still_contained(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "breakaway-escaped"
            attempted = root / "attempted"
            body = ("try:\n"
                    "    " + spawn_line(late_writer(marker, 0.8), creationflags=0x01000000)
                    + f"    open({str(attempted)!r}, 'w').write('created')\n"
                    "except OSError:\n"
                    f"    open({str(attempted)!r}, 'w').write('denied')\n" + SUCCESS)
            runner = self.make_runner(root, body)
            self.assertEqual(runner.run("x").response, "ok")
            self.assertTrue(attempted.exists())
            time.sleep(1.5)
            self.assertFalse(marker.exists(), "CREATE_BREAKAWAY_FROM_JOB escaped the supervisor job")

    def test_timeout_kills_entire_process_tree(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "grandchild-survived"
            spawned = root / "spawned"
            body = (spawn_line(late_writer(marker, 2.0))
                    + f"open({str(spawned)!r}, 'w').write('yes')\n"
                    "time.sleep(30)\n")
            runner = self.make_runner(root, body, timeout_seconds=1.5)
            started = time.monotonic()
            with self.assertRaises(AGYError) as caught:
                runner.run("x")
            self.assertEqual(caught.exception.code, "timeout")
            self.assertLess(time.monotonic() - started, 5)
            self.assertTrue(spawned.exists(), "fixture did not reach the spawn point before timeout")
            time.sleep(2.5)
            self.assertFalse(marker.exists(), "grandchild survived timeout cleanup")

    def test_cancel_kills_entire_process_tree_promptly(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "grandchild-survived"
            spawned = root / "spawned"
            body = (spawn_line(late_writer(marker, 1.5))
                    + f"open({str(spawned)!r}, 'w').write('yes')\n"
                    "time.sleep(30)\n")
            runner = self.make_runner(root, body, timeout_seconds=20)
            errors = []
            thread = threading.Thread(target=lambda: self._run_capture(runner, errors))
            thread.start()
            self.assertTrue(self.wait_for(spawned, 10))
            started = time.monotonic()
            runner.cancel()
            thread.join(3)
            self.assertFalse(thread.is_alive(), "cancelled run did not return promptly")
            self.assertLess(time.monotonic() - started, 3)
            self.assertTrue(errors and isinstance(errors[0], AGYError))
            self.assertEqual(errors[0].code, "cancelled")
            time.sleep(2)
            self.assertFalse(marker.exists(), "grandchild survived cancellation")

    def test_stderr_flood_does_not_deadlock_stdout(self):
        with tempfile.TemporaryDirectory() as temp:
            body = "sys.stderr.write('e' * 300000)\nsys.stderr.flush()\n" + SUCCESS
            runner = self.make_runner(Path(temp), body, max_output_bytes=1_000_000, timeout_seconds=20)
            self.assertEqual(runner.run("x").response, "ok")

    def test_output_limit_counts_stderr_and_stops_writer(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "continued"
            body = ("sys.stderr.write('x' * 2000000)\nsys.stderr.flush()\n"
                    f"open({str(marker)!r}, 'w').write('yes')\n" + SUCCESS)
            runner = self.make_runner(root, body, max_output_bytes=1024)
            with self.assertRaises(AGYError) as caught:
                runner.run("x")
            self.assertEqual(caught.exception.code, "output_limit")
            self.assertFalse(marker.exists())

    def test_prompt_with_shell_metacharacters_round_trips_exactly(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            args_file = root / "args.json"
            runner = self.make_runner(root,
                f"open({str(args_file)!r}, 'w').write(json.dumps(sys.argv[1:]))\n" + SUCCESS)
            prompt = 'a "b" \\ c\\" & | ^ %PATH% !x! < > ` $(y)\n line2 \u00e9 \\\\'
            runner.run(prompt)
            self.assertEqual(json.loads(args_file.read_text())[1], prompt)

    def _fail_closed_fixture(self, root):
        started = Path(root) / "started"
        return started, self.make_runner(Path(root), f"open({str(started)!r}, 'w').write('ran')\n" + SUCCESS)

    def test_job_creation_failure_prevents_launch(self):
        with tempfile.TemporaryDirectory() as temp:
            started, runner = self._fail_closed_fixture(temp)
            with mock.patch.object(runner_module, "_WindowsJob",
                                   side_effect=AGYError("Could not create Windows job object")):
                with self.assertRaises(AGYError):
                    runner.run("x")
            self.assertEqual(runner.launch_count, 0)
            time.sleep(0.5)
            self.assertFalse(started.exists())

    def test_supervisor_startup_failure_fails_closed_before_execution(self):
        with tempfile.TemporaryDirectory() as temp:
            started, runner = self._fail_closed_fixture(temp)
            witness = _ProcessWitness()

            def failing_supervisor(*args, **kwargs):
                witness.capture(runner._process._handle)
                raise AGYError("Could not start Windows deadline supervisor")

            try:
                with mock.patch.object(AGYRunner, "_start_windows_supervisor",
                                       side_effect=failing_supervisor):
                    with self.assertRaisesRegex(AGYError, "deadline supervisor"):
                        runner.run("x")
                self.assertIsNotNone(witness.handle, "runner never reached supervisor startup")
                self.assertTrue(witness.has_exited(2000), "suspended process was not terminated")
                time.sleep(0.5)
                self.assertFalse(started.exists(), "process executed after supervisor startup failure")
            finally:
                witness.close()

    def test_bad_supervisor_script_and_handshake_timeout_fail_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            started = root / "started"
            bad_sup = root / "bad_sup.py"
            bad_sup.write_text("import sys; sys.exit(4)\n")
            runner = self.make_runner(root, f"open({str(started)!r}, 'w').write('ran')\n" + SUCCESS)
            with mock.patch.object(runner_module, "_SUPERVISOR_SCRIPT", bad_sup):
                with self.assertRaisesRegex(AGYError, "deadline supervisor"):
                    runner.run("x")
            time.sleep(0.3)
            self.assertFalse(started.exists())

    def test_resume_failure_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            started, runner = self._fail_closed_fixture(temp)
            witness = _ProcessWitness()

            def failing_resume(job, pid):
                witness.capture(runner._process._handle)
                raise AGYError("Could not resume AGY")

            try:
                with mock.patch.object(runner_module._WindowsJob, "resume", autospec=True,
                                       side_effect=failing_resume):
                    with self.assertRaisesRegex(AGYError, "resume"):
                        runner.run("x")
                self.assertTrue(witness.has_exited(2000), "suspended process was not terminated")
                time.sleep(0.5)
                self.assertFalse(started.exists())
            finally:
                witness.close()

    def test_leader_runs_inside_supervisor_job(self):
        with tempfile.TemporaryDirectory() as temp:
            runner = self.make_runner(Path(temp), SUCCESS)
            membership = []
            original_resume = runner_module._WindowsJob.resume

            def checking_resume(job, pid):
                from ctypes import wintypes
                result = wintypes.BOOL()
                process = runner._process
                ok = _kernel32().IsProcessInJob(wintypes.HANDLE(int(process._handle)),
                                                job._handle, ctypes.byref(result))
                membership.append(bool(ok) and bool(result.value))
                return original_resume(job, pid)

            with mock.patch.object(runner_module._WindowsJob, "resume", autospec=True,
                                   side_effect=checking_resume):
                self.assertEqual(runner.run("x").response, "ok")
            self.assertEqual(membership, [True])

    def _leader_exited(self, runner):
        process = runner._process
        return process is not None and process.poll() is not None

    def test_output_limit_queued_while_callback_blocks_is_enforced(self):
        # The overflow is read and queued while the event callback blocks the
        # supervisor past the post-exit pipe grace period; it must still fail.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            go, wrote = root / "go", root / "flood-written"
            flood = (f"import os, sys, time\n"
                     f"end = time.monotonic() + 20\n"
                     f"while not os.path.exists({str(go)!r}) and time.monotonic() < end: time.sleep(0.01)\n"
                     "sys.stderr.write('x' * 3000); sys.stderr.flush()\n"
                     f"open({str(wrote)!r}, 'w').write('yes')\n")
            # The grandchild inherits only stderr, so it keeps that pipe open.
            body = (f"subprocess.Popen([sys.executable, '-c', {flood!r}], stdin=subprocess.DEVNULL,"
                    " stdout=subprocess.DEVNULL)\n" + STEP + "time.sleep(0.3)\n" + SUCCESS)
            observed = {}

            def callback(update):
                if update["event"] == "step_update":
                    observed["leader_exited"] = _wait_until(lambda: self._leader_exited(runner), 10)
                elif update["event"] == "result":
                    go.write_text("go")
                    observed["flooded"] = self.wait_for(wrote, 10)
                    time.sleep(0.6)  # well past the 0.25 s grace period

            runner = self.make_runner(root, body, max_output_bytes=2048, timeout_seconds=20,
                                      event_callback=callback)
            with self.assertRaises(AGYError) as caught:
                runner.run("x")
            self.assertEqual(observed, {"leader_exited": True, "flooded": True})
            self.assertEqual(caught.exception.code, "output_limit")

    def test_stdout_read_error_is_not_treated_as_eof(self):
        def failing_read(real, fd, n):
            raise OSError(errno.EIO, "injected read failure")

        with tempfile.TemporaryDirectory() as temp:
            runner = self.make_runner(Path(temp), SUCCESS + "time.sleep(0.2)\n")
            with mock.patch.object(runner_module, "os", _RunnerOs(stdout_reader_read(failing_read))):
                with self.assertRaisesRegex(AGYError, "read AGY output") as caught:
                    runner.run("x")
            self.assertEqual(caught.exception.code, "execution_failed")

    def test_deadline_expiring_inside_event_callback_is_a_timeout(self):
        timeout = 2.0
        with tempfile.TemporaryDirectory() as temp:
            observed = {}

            def callback(update):
                if update["event"] == "step_update":
                    # Let both pipes reach EOF so the final batch ends the loop.
                    observed["leader_exited"] = _wait_until(lambda: self._leader_exited(runner), 10)
                    time.sleep(0.3)
                elif update["event"] == "result":
                    _wait_until(lambda: time.monotonic() >= started + timeout + 1.0, timeout + 5)

            runner = self.make_runner(Path(temp), STEP + "time.sleep(0.3)\n" + SUCCESS,
                                      timeout_seconds=timeout, event_callback=callback)
            started = time.monotonic()
            with self.assertRaises(AGYError) as caught:
                runner.run("x")
            self.assertTrue(observed.get("leader_exited"))
            self.assertEqual(caught.exception.code, "timeout")

    def _agy_threads(self):
        # Reader threads ("agy-*") and handshake helper threads ("hea-supervisor-*").
        return {t for t in threading.enumerate() if t.name.startswith(("agy-", "hea-supervisor-"))}

    # Deadline tests below measure against ``runner._deadline`` (armed by the
    # external supervisor process before ``resume()``). Because deadline enforcement
    # runs in an independent OS process, even a native callback holding the
    # Python GIL cannot delay termination of the job.

    def test_blocked_event_callback_does_not_delay_deadline_kill(self):
        # The callback blocks the supervisor thread well past the deadline. The
        # process tree must still be terminated at the deadline, not when the
        # callback eventually returns.
        timeout = 2.0
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "grandchild-survived"
            body = spawn_line(late_writer(marker, timeout + 1.0)) + STEP + "time.sleep(30)\n"
            witness = _ProcessWitness()
            observed = {}

            def callback(update):
                if update["event"] != "step_update":
                    return
                witness.capture(runner._process._handle)
                deadline = runner._deadline
                observed["alive_before_deadline"] = not witness.has_exited(0)
                # Blocking, GIL-releasing wait: this thread cannot stop the tree.
                budget = max(0.0, deadline + 1.0 - time.monotonic())
                observed["killed_by_deadline"] = witness.has_exited(int(budget * 1000))
                observed["killed_after"] = time.monotonic() - deadline
                time.sleep(max(0.0, deadline + 1.5 - time.monotonic()))

            before = self._agy_threads()
            runner = self.make_runner(root, body, timeout_seconds=timeout, event_callback=callback)
            try:
                with self.assertRaises(AGYError) as caught:
                    runner.run("x")
                self.assertEqual(caught.exception.code, "timeout")
                self.assertTrue(observed.get("alive_before_deadline"), observed)
                self.assertTrue(observed.get("killed_by_deadline"),
                                f"process tree outlived the deadline while the callback blocked: {observed}")
                self.assertIsNone(runner._process)
                self.assertIsNone(runner._job)
                leaked = [t for t in self._agy_threads() - before if not _wait_until(lambda: not t.is_alive(), 3)]
                self.assertEqual(leaked, [], "supervisor helper thread leaked")
                time.sleep(1.5)
                self.assertFalse(marker.exists(), "grandchild survived the deadline")
            finally:
                witness.close()

    def test_deadline_stops_dispatching_queued_events_to_slow_callback(self):
        # Many events arrive in one chunk; each callback call is slow. No queued
        # event may be dispatched once the internal deadline has passed.
        timeout, delay, count = 2.5, 0.7, 8
        with tempfile.TemporaryDirectory() as temp:
            lines = "".join(json.dumps({"event": "step_update", "step_update": {"step_index": i}}) + "\n"
                            for i in range(count))
            body = f"sys.stdout.write({lines!r}); sys.stdout.flush()\ntime.sleep(30)\n"
            witness = _ProcessWitness()
            calls = []

            def callback(update):
                if not calls:
                    witness.capture(runner._process._handle)
                calls.append(time.monotonic())
                time.sleep(delay)

            before = self._agy_threads()
            runner = self.make_runner(Path(temp), body, timeout_seconds=timeout, event_callback=callback)
            try:
                with self.assertRaises(AGYError) as caught:
                    runner.run("x")
                returned = time.monotonic()
                deadline = runner._deadline
                self.assertEqual(caught.exception.code, "timeout")
                self.assertLess(len(calls), count, "every queued event was dispatched after the deadline")
                late = [round(t - deadline, 3) for t in calls if t >= deadline]
                self.assertEqual(late, [], "callback invoked after the internal deadline")
                self.assertLess(returned - deadline, delay + 1.0, "run returned long after the deadline")
                self.assertTrue(witness.has_exited(0), "leader still running after timeout")
                leaked = [t for t in self._agy_threads() - before if not _wait_until(lambda: not t.is_alive(), 3)]
                self.assertEqual(leaked, [], "supervisor helper thread leaked")
            finally:
                witness.close()

    def test_cancel_from_callback_stops_dispatching_queued_events(self):
        count = 6
        with tempfile.TemporaryDirectory() as temp:
            lines = "".join(json.dumps({"event": "step_update", "step_update": {"step_index": i}}) + "\n"
                            for i in range(count))
            body = f"sys.stdout.write({lines!r}); sys.stdout.flush()\ntime.sleep(30)\n"
            calls = []

            def callback(update):
                calls.append(update.get("step_index"))
                runner.cancel()

            runner = self.make_runner(Path(temp), body, timeout_seconds=20, event_callback=callback)
            with self.assertRaises(AGYError) as caught:
                runner.run("x")
            self.assertEqual(caught.exception.code, "cancelled")
            self.assertEqual(calls, [0], "events were dispatched to the callback after cancel()")

    def test_reader_start_failure_fails_closed_and_cleans_up(self):
        with tempfile.TemporaryDirectory() as temp:
            runner = self.make_runner(Path(temp), "time.sleep(30)\n" + SUCCESS, timeout_seconds=20)
            witness = _ProcessWitness()
            seen = {}
            original_start = threading.Thread.start

            def start(thread):
                if thread.name == "agy-stdout-reader":
                    seen["process"] = runner._process
                    witness.capture(runner._process._handle)
                    raise RuntimeError("can't start new thread")
                return original_start(thread)

            before = self._agy_threads()
            try:
                with mock.patch.object(threading.Thread, "start", autospec=True, side_effect=start):
                    with self.assertRaises(AGYError) as caught:
                        runner.run("x")
                self.assertEqual(caught.exception.code, "execution_failed")
                self.assertTrue(witness.has_exited(3000), "leader survived a failed reader start")
                self.assertIsNone(runner._process)
                self.assertIsNone(runner._job)
                self.assertIsNone(runner._supervisor)
                self.assertTrue(seen["process"].stdout.closed and seen["process"].stderr.closed)
                leaked = [t for t in self._agy_threads() - before if not _wait_until(lambda: not t.is_alive(), 3)]
                self.assertEqual(leaked, [], "helper thread leaked")
            finally:
                job = runner._job
                if job is not None:  # RED state: never leave the fixture running
                    job.terminate()
                    job.close()
                witness.close()

    def test_gil_holding_native_callback_does_not_delay_external_deadline_kill(self):
        from ctypes import wintypes
        timeout = 1.2
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "post-deadline-escaped"
            gc_pid_file = root / "grandchild.pid"
            gc_code = (
                f"import os, time; open({str(gc_pid_file)!r}, 'w').write(str(os.getpid())); "
                f"time.sleep(2.2); open({str(marker)!r}, 'w').write('escaped')"
            )
            body = spawn_line(gc_code) + STEP + "time.sleep(30)\n"
            k = _kernel32()
            sleep_addr = ctypes.cast(k.Sleep, ctypes.c_void_p).value
            gil_holding_sleep = ctypes.PYFUNCTYPE(None, wintypes.DWORD)(sleep_addr)
            witness = _ProcessWitness()
            observed = {}

            def gil_callback(update):
                if update.get("event") != "step_update":
                    return
                self.assertTrue(self.wait_for(gc_pid_file, 3), "grandchild did not start")
                gc_pid = int(gc_pid_file.read_text())
                gc_handle = k.OpenProcess(SYNCHRONIZE, False, gc_pid)
                witness.capture(runner._process._handle)
                try:
                    gil_holding_sleep(2500)
                    observed["leader_dead_immediately"] = witness.has_exited(0)
                    observed["gc_dead_immediately"] = bool(gc_handle) and (
                        k.WaitForSingleObject(gc_handle, 0) == WAIT_OBJECT_0
                    )
                finally:
                    if gc_handle:
                        k.CloseHandle(gc_handle)

            runner = self.make_runner(root, body, timeout_seconds=timeout, event_callback=gil_callback)
            try:
                with self.assertRaises(AGYError) as caught:
                    runner.run("x")
                self.assertEqual(caught.exception.code, "timeout")
                self.assertTrue(observed.get("leader_dead_immediately"), observed)
                self.assertTrue(observed.get("gc_dead_immediately"), observed)
                time.sleep(0.5)
                self.assertFalse(marker.exists(), "grandchild escaped external deadline under GIL lock")
            finally:
                witness.close()

    def test_supervisor_killed_mid_run_fails_closed(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            marker = root / "survived"
            body = STEP + f"time.sleep(2.0); open({str(marker)!r}, 'w').write('yes')\n" + SUCCESS

            def kill_sup(update):
                if update.get("event") == "step_update":
                    runner._supervisor.kill()

            runner = self.make_runner(root, body, timeout_seconds=10, event_callback=kill_sup)
            with self.assertRaises(AGYError) as caught:
                runner.run("x")
            self.assertEqual(caught.exception.code, "execution_failed")
            time.sleep(0.5)
            self.assertFalse(marker.exists())

    def test_controller_crash_mid_run_causes_supervisor_to_kill_tree(self):
        self.require_launcher()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            target_pid_file = root / "target.pid"
            marker = root / "escaped"
            exe = write_fixture_exe(
                root / "agy-fixture.exe",
                f"open({str(target_pid_file)!r}, 'w').write(str(os.getpid()))\n"
                + STEP
                + f"time.sleep(2.0); open({str(marker)!r}, 'w').write('escaped')\n",
            )
            helper = root / "crashing_controller.py"
            helper.write_text(textwrap.dedent(f"""\
                import os, sys
                sys.path.insert(0, {str(REPO)!r})
                from hea_runtime import runner
                def cb(u):
                    if u.get("event") == "step_update":
                        os._exit(17)
                runner.AGYRunner(runner.RunnerConfig(
                    command={str(exe)!r}, workspace={str(root)!r}, timeout_seconds=30, event_callback=cb
                )).run("x")
            """))
            res = subprocess.run([sys.executable, str(helper)], stdin=subprocess.DEVNULL,
                                 capture_output=True, timeout=30)
            self.assertEqual(res.returncode, 17, res.stderr)
            t_pid = int(target_pid_file.read_text())
            k = _kernel32()
            th = k.OpenProcess(SYNCHRONIZE, False, t_pid)
            if th:
                try:
                    self.assertEqual(k.WaitForSingleObject(th, 2000), WAIT_OBJECT_0,
                                     "target survived controller crash")
                finally:
                    k.CloseHandle(th)
            time.sleep(0.5)
            self.assertFalse(marker.exists())

    def test_nested_job_object_is_killed_on_deadline(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            nested_pid = root / "nested.pid"
            marker = root / "nested_escaped"
            nested_code = (
                f"import os, time; open({str(nested_pid)!r}, 'w').write(str(os.getpid())); "
                f"time.sleep(2.0); open({str(marker)!r}, 'w').write('yes')"
            )
            body = textwrap.dedent(f"""\
                import ctypes
                from ctypes import wintypes
                k = ctypes.WinDLL('kernel32', use_last_error=True)
                k.CreateJobObjectW.restype = wintypes.HANDLE
                k.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
                k.AssignProcessToJobObject.restype = wintypes.BOOL
                nj = k.CreateJobObjectW(None, None)
                p = subprocess.Popen([sys.executable, '-S', '-c', {nested_code!r}],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                k.AssignProcessToJobObject(nj, wintypes.HANDLE(int(p._handle)))
                time.sleep(30)
            """)
            runner = self.make_runner(root, body, timeout_seconds=1.2)
            with self.assertRaises(AGYError) as caught:
                runner.run("x")
            self.assertEqual(caught.exception.code, "timeout")
            self.assertTrue(nested_pid.exists())
            k = _kernel32()
            nh = k.OpenProcess(SYNCHRONIZE, False, int(nested_pid.read_text()))
            if nh:
                try:
                    self.assertEqual(k.WaitForSingleObject(nh, 1000), WAIT_OBJECT_0)
                finally:
                    k.CloseHandle(nh)
            time.sleep(0.5)
            self.assertFalse(marker.exists())

    def _run_with_peek_drain(self, root, line1, line2, **runner_kwargs):
        go = root / "go"
        read2_started = threading.Event()
        drained_chunks = []

        def block_second_read(real, fd, n):
            read2_started.set()
            time.sleep(0.8)  # past the 0.25 s eof_deadline without reading line 2
            return b""

        def on_event(update):
            self.assertTrue(read2_started.wait(5), "stdout reader never entered read 2")
            go.write_text("go")

        body = (
            f"sys.stdout.write({line1!r}); sys.stdout.flush()\n"
            "end = time.monotonic() + 10\n"
            f"while not os.path.exists({str(go)!r}) and time.monotonic() < end: time.sleep(0.01)\n"
            f"sys.stdout.write({line2!r}); sys.stdout.flush()\n"
        )
        runner = self.make_runner(root, body, event_callback=on_event, **runner_kwargs)
        original_release = AGYRunner._release_readers

        def spy_release(*args, **kwargs):
            cb = kwargs.get("on_stdout_chunk")
            if cb is not None:
                def tracked(chunk):
                    drained_chunks.append(chunk)
                    return cb(chunk)
                kwargs["on_stdout_chunk"] = tracked
            return original_release(*args, **kwargs)

        with mock.patch.object(runner_module, "os", _RunnerOs(stdout_reader_read(block_second_read))):
            with mock.patch.object(AGYRunner, "_release_readers", staticmethod(spy_release)):
                with self.assertRaises(AGYError) as caught:
                    runner.run("x")
        self.assertTrue(read2_started.is_set())
        return caught.exception, drained_chunks, runner

    def test_buffered_second_result_on_stdout_is_drained_and_rejected(self):
        line = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}) + "\n"
        with tempfile.TemporaryDirectory() as temp:
            exc, drained, _ = self._run_with_peek_drain(Path(temp), line, line, timeout_seconds=10)
        self.assertRegex(str(exc), "duplicate terminal")
        self.assertEqual(exc.code, "protocol_error")
        self.assertTrue(drained, "line 2 was not drained via PeekNamedPipe")

    def test_buffered_conversation_id_mismatch_on_stdout_is_drained_and_rejected(self):
        cid1 = "12345678-1234-4234-8234-123456789abc"
        cid2 = "22345678-1234-4234-8234-123456789abc"
        line1 = json.dumps({"event": "init", "conversation_id": cid1}) + "\n"
        line2 = json.dumps({"event": "result", "conversation_id": cid2,
                            "result": {"status": "SUCCESS", "response": "ok"}}) + "\n"
        with tempfile.TemporaryDirectory() as temp:
            exc, _, runner = self._run_with_peek_drain(Path(temp), line1, line2, timeout_seconds=10)
        self.assertEqual(exc.code, "protocol_error")
        self.assertEqual(runner.conversation_id, cid1)

    def test_stdout_overflow_in_peek_drain_is_rejected(self):
        line1 = json.dumps({"event": "step_update", "step_update": {"step_index": 1}}) + "\n"
        line2 = json.dumps({"event": "result", "result": {"status": "SUCCESS", "response": "x" * 2000}}) + "\n"
        with tempfile.TemporaryDirectory() as temp:
            exc, _, _ = self._run_with_peek_drain(Path(temp), line1, line2, max_output_bytes=512, timeout_seconds=10)
        self.assertEqual(exc.code, "output_limit")

    def test_no_handle_leaks_across_runs(self):
        from ctypes import wintypes
        k = _kernel32()
        k.GetProcessHandleCount.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k.GetProcessHandleCount.restype = wintypes.BOOL
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bad_sup = root / "bad_sup.py"
            bad_sup.write_text("import sys; sys.exit(4)\n")
            self.assertEqual(self.make_runner(root, SUCCESS, timeout_seconds=10).run("x").response, "ok")
            baseline = wintypes.DWORD(0)
            self.assertTrue(k.GetProcessHandleCount(k.GetCurrentProcess(), ctypes.byref(baseline)))
            for _ in range(3):
                self.assertEqual(self.make_runner(root, SUCCESS, timeout_seconds=10).run("x").response, "ok")
                r_cancel = self.make_runner(
                    root, STEP + "time.sleep(30)\n", timeout_seconds=20,
                    event_callback=lambda u: r_cancel.cancel() if u.get("event") == "step_update" else None,
                )
                with self.assertRaises(AGYError) as caught:
                    r_cancel.run("x")
                self.assertEqual(caught.exception.code, "cancelled")
                r_timeout = self.make_runner(root, "time.sleep(30)\n", timeout_seconds=0.8)
                with self.assertRaises(AGYError) as caught:
                    r_timeout.run("x")
                self.assertEqual(caught.exception.code, "timeout")
                r_fail = self.make_runner(root, SUCCESS, timeout_seconds=10)
                with mock.patch.object(runner_module, "_SUPERVISOR_SCRIPT", bad_sup):
                    with self.assertRaisesRegex(AGYError, "deadline supervisor"):
                        r_fail.run("x")
            after = wintypes.DWORD(0)
            self.assertTrue(k.GetProcessHandleCount(k.GetCurrentProcess(), ctypes.byref(after)))
            self.assertLessEqual(after.value - baseline.value, 2)

    def test_stderr_overflow_still_unread_at_exit_is_not_success(self):
        # 3000 stderr bytes against a 2048 limit; the leader exits at once but
        # the stderr reader is slow, so most bytes are still in the pipe when
        # the supervisor decides. Unread bytes the tree wrote must still count.
        def slow_capped_read(real):
            def read(fd, n):
                if threading.current_thread().name == "agy-stderr-reader":
                    time.sleep(0.5)
                    return real(fd, min(n, 1000))
                return real(fd, n)
            return read

        with tempfile.TemporaryDirectory() as temp:
            body = "sys.stderr.write('x' * 3000); sys.stderr.flush()\n" + SUCCESS
            runner = self.make_runner(Path(temp), body, max_output_bytes=2048, timeout_seconds=20)
            with mock.patch.object(runner_module, "os", _RunnerOs(slow_capped_read(os.read))):
                with self.assertRaises(AGYError) as caught:
                    runner.run("x")
            self.assertEqual(caught.exception.code, "output_limit")

    def test_no_success_once_internal_deadline_passed_before_decision(self):
        # The result is complete, but the supervisor only reaches its decision
        # after the deadline (slow parse stands in for any supervisor stall).
        original = AGYRunner._result

        def slow_result(out, returncode):
            time.sleep(max(0.0, runner._deadline + 0.3 - time.monotonic()))
            return original(out, returncode)

        with tempfile.TemporaryDirectory() as temp:
            runner = self.make_runner(Path(temp), SUCCESS, timeout_seconds=2.0)
            with mock.patch.object(AGYRunner, "_result", staticmethod(slow_result)):
                with self.assertRaises(AGYError) as caught:
                    runner.run("x")
            self.assertEqual(caught.exception.code, "timeout")

    def test_process_handle_is_closed_when_run_returns(self):
        # A caller may keep the Popen alive (e.g. via an exception traceback);
        # the OS process handle must not stay open until garbage collection.
        from ctypes import wintypes
        k = _kernel32()
        k.GetProcessId.argtypes = [wintypes.HANDLE]
        k.GetProcessId.restype = wintypes.DWORD
        cases = {"success": (SUCCESS, {}, None),
                 "timeout": (STEP + "time.sleep(30)\n", {"timeout_seconds": 1.0}, "timeout")}
        for label, (body, config, code) in cases.items():
            with self.subTest(label), tempfile.TemporaryDirectory() as temp:
                kept = []

                def callback(update):
                    if not kept:
                        kept.append(runner._process)

                runner = self.make_runner(Path(temp), body, event_callback=callback, **config)
                if code is None:
                    self.assertEqual(runner.run("x").response, "ok")
                else:
                    with self.assertRaises(AGYError) as caught:
                        runner.run("x")
                    self.assertEqual(caught.exception.code, code)
                process = kept[0]
                self.assertIsNotNone(process.returncode)
                still_ours = k.GetProcessId(wintypes.HANDLE(int(process._handle))) == process.pid
                self.assertFalse(still_ours, "process handle still open after run() returned")

    def _pipe_holder_fixture(self, root):
        """Fixture whose stdout write end the test duplicates out of the job."""
        info, ack = root / "stdout-handle.json", root / "ack"
        body = ("import msvcrt\n"
                f"open({str(info)!r}, 'w').write(json.dumps([os.getpid(),"
                " msvcrt.get_osfhandle(sys.stdout.fileno())]))\n" + SUCCESS
                + "end = time.monotonic() + 10\n"
                f"while not os.path.exists({str(ack)!r}) and time.monotonic() < end: time.sleep(0.01)\n")
        return info, ack, body

    def test_reader_entering_read_after_cancel_is_still_released(self):
        # A write end held outside the job keeps ReadFile blocked. The reader is
        # delayed so it is *between* reads when the first CancelIoEx is issued
        # (the race); it must still be released and its pipe closed.
        def late_read(real, fd, n):
            time.sleep(1.5)
            return real(fd, n)

        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            info, ack, body = self._pipe_holder_fixture(root)
            before = {t for t in threading.enumerate() if t.name.startswith("agy-")}
            held, seen = [], {}

            def callback(update):
                if update["event"] == "result":
                    pid, remote = json.loads(info.read_text())
                    held.append(_duplicate_into_self(pid, remote))
                    ack.write_text("ok")
                    seen["process"] = runner._process
                    seen["readers"] = [t for t in threading.enumerate()
                                       if t.name.startswith("agy-") and t not in before]

            runner = self.make_runner(root, body, timeout_seconds=20, event_callback=callback)
            try:
                with mock.patch.object(runner_module, "os", _RunnerOs(stdout_reader_read(late_read))):
                    self.assertEqual(runner.run("x").response, "ok")
                self.assertEqual(len(seen["readers"]), 2)
                self.assertEqual([t.name for t in seen["readers"] if t.is_alive()], [],
                                 "reader thread leaked in ReadFile")
                self.assertTrue(seen["process"].stdout.closed)
            finally:
                for handle in held:
                    _kernel32().CloseHandle(handle)
                for reader in seen.get("readers", ()):
                    reader.join(5)

    def test_unreleasable_reader_is_reported(self):
        gate = threading.Event()

        def stuck_read(real, fd, n):
            gate.wait(60)  # not interruptible by CancelIoEx
            return real(fd, n)

        with tempfile.TemporaryDirectory() as temp:
            seen = {}

            def callback(update):
                if update["event"] == "result":
                    seen["process"] = runner._process
                    seen["readers"] = [t for t in threading.enumerate() if t.name == "agy-stdout-reader"]

            runner = self.make_runner(Path(temp), SUCCESS, timeout_seconds=20, event_callback=callback)
            try:
                with mock.patch.object(runner_module, "os", _RunnerOs(stdout_reader_read(stuck_read))):
                    with self.assertRaisesRegex(AGYError, "release AGY output") as caught:
                        runner.run("x")
                self.assertEqual(caught.exception.code, "execution_failed")
            finally:
                gate.set()
                for reader in seen.get("readers", ()):
                    reader.join(5)
                if "process" in seen:
                    seen["process"].stdout.close()

    def test_single_budget_release_preserves_error_when_on_readers_stopped_raises_with_busy_reader(self):
        gate = threading.Event()
        stdout_stuck = threading.Event()
        stderr_go = threading.Event()
        real_os_read = os.read
        seen_stdout = bytearray()
        release_calls = []

        def custom_read(fd, n):
            name = threading.current_thread().name
            if name == "agy-stdout-reader":
                if b"\n" in seen_stdout:
                    stdout_stuck.set()
                    gate.wait(60)  # not interruptible by CancelIoEx
                    return real_os_read(fd, n)
                chunk = real_os_read(fd, n)
                seen_stdout.extend(chunk)
                return chunk
            if name == "agy-stderr-reader":
                stderr_go.wait(10)
            return real_os_read(fd, n)

        with tempfile.TemporaryDirectory() as temp:
            seen = {}

            def callback(update):
                if update["event"] == "result":
                    seen["process"] = runner._process
                    seen["readers"] = [t for t in threading.enumerate() if t.name == "agy-stdout-reader"]
                    self.assertTrue(stdout_stuck.wait(5), "stdout reader never entered stuck read")

            body = SUCCESS + "sys.stderr.write('e' * 3000); sys.stderr.flush()\n"
            runner = self.make_runner(Path(temp), body, max_output_bytes=2048, timeout_seconds=20,
                                      event_callback=callback)
            original_release = AGYRunner._release_readers

            def spy_release(*args, **kwargs):
                release_calls.append(time.monotonic())
                stderr_go.set()
                return original_release(*args, **kwargs)

            try:
                with mock.patch.object(runner_module, "os", _RunnerOs(custom_read)):
                    with mock.patch.object(AGYRunner, "_release_readers", staticmethod(spy_release)):
                        with self.assertRaises(AGYError) as caught:
                            runner.run("x")
                self.assertEqual(caught.exception.code, "output_limit")
                self.assertEqual(len(release_calls), 1, "release budget was spent more than once")
            finally:
                gate.set()
                stderr_go.set()
                for reader in seen.get("readers", ()):
                    reader.join(5)
                if "process" in seen and seen["process"].stdout is not None and not seen["process"].stdout.closed:
                    seen["process"].stdout.close()

    def test_controller_crash_before_resume_with_atomic_job_leaves_no_orphan(self):
        """Atomic job assignment (PROC_THREAD_ATTRIBUTE_JOB_LIST) closes the pre-resume gap.

        If the controller dies after spawning the suspended leader and before
        ``resume()``, ``KILL_ON_JOB_CLOSE`` terminates the suspended process.
        """
        self.require_launcher()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            started, pid_file, log = root / "started", root / "pid", root / "helper.log"
            exe = write_fixture_exe(root / "agy-fixture.exe",
                                    f"open({str(started)!r}, 'w').write('ran')\n" + SUCCESS)
            helper = root / "crash_supervisor.py"
            helper.write_text(textwrap.dedent(f"""\
                import os, sys
                sys.path.insert(0, {str(REPO)!r})
                from hea_runtime import runner
                def crash(job, pid):
                    open({str(pid_file)!r}, "w").write(str(pid))
                    os._exit(17)
                runner._WindowsJob.resume = crash
                runner.AGYRunner(runner.RunnerConfig(command={str(exe)!r}, workspace={str(root)!r})).run("x")
                """))
            with open(log, "wb") as sink:
                result = subprocess.run([sys.executable, str(helper)], stdin=subprocess.DEVNULL,
                                        stdout=sink, stderr=sink, timeout=60)
            self.assertEqual(result.returncode, 17, log.read_text(errors="replace"))
            pid = int(pid_file.read_text())
            k = _kernel32()
            handle = k.OpenProcess(SYNCHRONIZE | PROCESS_TERMINATE | PROCESS_QUERY_LIMITED_INFORMATION,
                                   False, pid)
            if handle:
                try:
                    self.assertEqual(k.WaitForSingleObject(handle, 2000), WAIT_OBJECT_0,
                                     "suspended leader survived controller crash before resume")
                finally:
                    k.CloseHandle(handle)
            self.assertFalse(started.exists(), "orphaned suspended leader executed fixture code")

    def test_batch_and_cmd_commands_are_rejected(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            for name in ("agy.cmd", "agy.bat", "agy.ps1", "agy"):
                path = root / name
                path.write_text("@echo off\n")
                with self.subTest(name=name):
                    with self.assertRaisesRegex(AGYError, "native .exe|not found"):
                        AGYRunner(RunnerConfig(command=str(path), workspace=str(root)))

    def test_bare_command_never_resolves_from_current_directory_or_relative_path(self):
        self.require_launcher()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            write_fixture_exe(root / "agy-planted.exe", SUCCESS)
            (root / "agy-planted.cmd").write_text("@echo off\n")
            empty = root / "empty"
            empty.mkdir()
            old_cwd = os.getcwd()
            os.chdir(root)
            try:
                with mock.patch.dict(os.environ, {"PATH": os.pathsep.join([".", "", str(empty)])}):
                    with self.assertRaisesRegex(AGYError, "not found"):
                        AGYRunner(RunnerConfig(command="agy-planted", workspace=str(root)))
            finally:
                os.chdir(old_cwd)

    def test_bare_command_resolves_native_exe_from_absolute_path_entry(self):
        self.require_launcher()
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            bindir = root / "bin"
            bindir.mkdir()
            (bindir / "agy-fixture.cmd").write_text("@echo off\n")
            exe = write_fixture_exe(bindir / "agy-fixture.exe", SUCCESS)
            with mock.patch.dict(os.environ, {"PATH": str(bindir)}):
                runner = AGYRunner(RunnerConfig(command="agy-fixture", workspace=str(root)))
                self.assertEqual(os.path.normcase(runner._executable), os.path.normcase(os.path.abspath(exe)))
                self.assertEqual(runner.run("x").response, "ok")


@unittest.skipUnless(IS_WINDOWS, "Windows Job Object")
class WindowsJobTests(unittest.TestCase):
    def spawn_suspended(self, code):
        return subprocess.Popen([FIXTURE_PYTHON, "-c", code], stdin=subprocess.DEVNULL,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=CREATE_SUSPENDED | CREATE_NO_WINDOW)

    def test_limits_kill_on_close_and_forbid_breakaway(self):
        job = runner_module._WindowsJob()
        try:
            flags = job.limit_flags()
            self.assertTrue(flags & 0x2000, "JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE missing")
            self.assertFalse(flags & 0x0800, "JOB_OBJECT_LIMIT_BREAKAWAY_OK must not be set")
            self.assertFalse(flags & 0x1000, "JOB_OBJECT_LIMIT_SILENT_BREAKAWAY_OK must not be set")
        finally:
            job.close()

    def test_suspended_process_does_not_run_until_resumed(self):
        with tempfile.TemporaryDirectory() as temp:
            marker = Path(temp) / "ran"
            process = self.spawn_suspended(f"open({str(marker)!r}, 'w').write('x')")
            job = runner_module._WindowsJob()
            try:
                job.assign(process._handle)
                time.sleep(0.5)
                self.assertIsNone(process.poll())
                self.assertFalse(marker.exists(), "CREATE_SUSPENDED process executed early")
                job.resume(process.pid)
                self.assertEqual(process.wait(10), 0)
                self.assertTrue(marker.exists())
            finally:
                job.terminate()
                job.close()
                if process.poll() is None:
                    process.kill()
                    process.wait()

    def test_closing_job_kills_members(self):
        process = self.spawn_suspended("import time; time.sleep(30)")
        job = runner_module._WindowsJob()
        try:
            job.assign(process._handle)
            job.resume(process.pid)
            time.sleep(0.2)
            self.assertIsNone(process.poll())
        finally:
            job.close()
        try:
            process.wait(5)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()
                self.fail("JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE did not stop the member")

    def test_terminate_empties_job(self):
        process = self.spawn_suspended("import time; time.sleep(30)")
        job = runner_module._WindowsJob()
        try:
            job.assign(process._handle)
            job.resume(process.pid)
            self.assertEqual(job.active_processes(), 1)
            job.terminate()
            self.assertTrue(job.wait_empty(5))
            process.wait(5)
        finally:
            job.close()
            if process.poll() is None:
                process.kill()
                process.wait()

    def test_limit_query_failure_closes_job_handle(self):
        from ctypes import wintypes
        captured = []

        def failing_query(job):
            captured.append(job._handle)
            raise AGYError("Could not query Windows job object")

        with mock.patch.object(runner_module._WindowsJob, "limit_flags", autospec=True,
                               side_effect=failing_query):
            with self.assertRaisesRegex(AGYError, "query Windows job object"):
                runner_module._WindowsJob()
        self.assertEqual(len(captured), 1)
        k = _kernel32()
        handle = wintypes.HANDLE(captured[0])
        still_open = bool(k.GetHandleInformation(handle, ctypes.byref(wintypes.DWORD())))
        if still_open:
            k.CloseHandle(handle)  # do not leak it from the test process either
        self.assertFalse(still_open, "job handle leaked when QueryInformationJobObject failed")

    def test_invalid_process_handle_assignment_fails(self):
        job = runner_module._WindowsJob()
        try:
            with self.assertRaisesRegex(AGYError, "job object"):
                job.assign(0)
        finally:
            job.close()

    def test_project_forwarding_and_validation(self):
        with tempfile.TemporaryDirectory() as temp:
            with mock.patch.object(runner_module, "_resolve_windows_executable", return_value="C:\\fake\\agy.exe"):
                with self.assertRaisesRegex(AGYError, "project"):
                    AGYRunner(RunnerConfig(command="agy", workspace=temp, project="bad\nproj"))
                runner = AGYRunner(RunnerConfig(command="agy", workspace=temp, project="  my-project  "))
                captured = {}

                def fake_run_windows(argv, env, started):
                    captured["argv"] = argv
                    return runner_module.RunResult(response="ok", status="SUCCESS", returncode=0)

                with mock.patch.object(runner, "_run_windows", side_effect=fake_run_windows):
                    result = runner.run("hello")
                self.assertEqual(result.status, "SUCCESS")
                idx = captured["argv"].index("--project")
                self.assertEqual(captured["argv"][idx + 1], "my-project")


if __name__ == "__main__":
    unittest.main()
