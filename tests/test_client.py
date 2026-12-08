"""Facade tests use explicit fixtures, not evidence of vendor execution."""
import os
import re
import subprocess
import tempfile
import unittest
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


class ClientTests(unittest.TestCase):
    def test_completed_job_is_cached_across_client_recreation(self):
        try:
            from hea_runtime.client import AGYClient
        except ImportError:
            self.fail("The external-process client has not been implemented")
        launches = []

        class FixtureRunner:
            def __init__(self, config):
                self.config = config

            def run(self, prompt):
                launches.append(prompt)
                return SimpleNamespace(response="fixture answer", status="SUCCESS", returncode=0)

            def cancel(self):
                return None

            def close(self):
                return None

        with tempfile.TemporaryDirectory() as root:
            kwargs = dict(workspace=root, data_dir=Path(root) / "private", settings={"allow_external_tools": True},
                          runner_factory=FixtureRunner)
            request = dict(model="agy-default", messages=[{"role": "user", "content": "Do one thing"}],
                           extra_body={"hea_job": "a" * 32, "hea_session": "child-one"})
            first = AGYClient(**kwargs).chat.completions.create(**request)
            second = AGYClient(**kwargs).chat.completions.create(**request)
            self.assertEqual(first.choices[0].message.content, "fixture answer")
            self.assertEqual(second.choices[0].message.content, "fixture answer")
            self.assertIsNone(first.usage)
            self.assertIsNone(first.choices[0].message.tool_calls)
            self.assertEqual(len(launches), 1)

    def test_prompt_uses_external_workspace_not_wrapper_cwd(self):
        from hea_runtime.client import AGYClient
        prompts = []

        class Runner:
            def __init__(self, config):
                pass

            def run(self, prompt):
                prompts.append(prompt)
                return SimpleNamespace(response="done", status="SUCCESS", returncode=0)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private",
                settings={"allow_external_tools": True}, runner_factory=Runner)
            client.chat.completions.create(messages=[
                {"role": "system", "content": "WORKSPACE PATH: /wrapper-only"},
                {"role": "user", "content": "Read the task file"}],
                extra_body={"hea_job": "3" * 32, "hea_session": "one"})
            self.assertIn("Execution workspace: " + str(Path(root).resolve()), prompts[0])
            self.assertIn("wrapper working-directory metadata does not change this path", prompts[0])
            self.assertIn("Do not circumvent denied actions", prompts[0])

    def test_host_output_contract_is_forwarded_without_plain_text_conflict(self):
        from hea_runtime.client import AGYClient
        captured = []

        class Runner:
            def __init__(self, config):
                captured.append(config)

            def run(self, prompt):
                captured.append(prompt)
                return SimpleNamespace(response='{"ok":true}', status="SUCCESS", returncode=0)

            def close(self):
                pass

        schema = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}
        import json
        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private",
                settings={"allow_external_tools": True}, runner_factory=Runner)
            client.chat.completions.create(messages=[{"role": "system", "content":
                "Task context\nOUTPUT CONTRACT (machine-validated):\n"
                "Your FINAL response must be ONLY the JSON value that validates against this JSON Schema.\n" +
                json.dumps(schema)}], extra_body={"hea_job": "4" * 32, "hea_session": "one"})
            self.assertEqual(getattr(captured[0], "json_schema", None), schema)
            self.assertNotIn("Return your final report as plain text", captured[1])
            self.assertIn("JSON", captured[1])

    def test_response_format_contract_is_in_prompt_even_without_vendor_schema_support(self):
        from hea_runtime.client import AGYClient
        schema = {"type": "array", "items": {"type": "integer"}}
        import json
        prompt = AGYClient._prompt([{"role": "user", "content": "Return numbers"}], "/workspace", schema)
        self.assertIn(json.dumps(schema, ensure_ascii=False), prompt)
        self.assertEqual(AGYClient._output_schema([], {"type": "json_schema", "json_schema": {"schema": schema}}), schema)

    def test_malformed_response_format_fails_closed_before_runner(self):
        from hea_runtime.client import AGYClient, ClientError
        with self.assertRaises(ClientError):
            AGYClient._output_schema([], {"type": "json_schema", "json_schema": None})

    def test_route_settings_reach_runner_without_enabling_direct_use(self):
        from hea_runtime.client import AGYClient, ClientError
        configurations = []

        class Runner:
            def __init__(self, config):
                configurations.append(config)

            def run(self, prompt):
                return SimpleNamespace(response="done", status="SUCCESS", returncode=0)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private", runner_factory=Runner)
            request = dict(messages=[{"role": "user", "content": "Task"}], extra_body={
                "hea_job": "0" * 32, "hea_session": "child-one", "hea_workspace": root,
                "hea_settings": {"allow_external_tools": True, "executable": "fixture-agy", "mode": "accept-edits", "model": "gemini-4-hydrogen-low", "effort": "low"},
            })
            self.assertEqual(client.chat.completions.create(**request).choices[0].message.content, "done")
            self.assertEqual(configurations[0].command, "fixture-agy")
            self.assertEqual(configurations[0].mode, "accept-edits")
            self.assertEqual(configurations[0].model, "gemini-4-hydrogen-low")
            self.assertEqual(configurations[0].effort, "low")
            self.assertEqual(configurations[0].workspace, str(Path(root).resolve()))
            with self.assertRaises(ClientError):
                client.chat.completions.create(messages=request["messages"])

    def test_hea_reasoning_effort_respects_effort_explicit(self):
        from hea_runtime.client import AGYClient
        configurations = []

        class Runner:
            def __init__(self, config):
                configurations.append(config)

            def run(self, prompt):
                return SimpleNamespace(response="done", status="SUCCESS", returncode=0)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private", runner_factory=Runner)
            client.chat.completions.create(
                messages=[{"role": "user", "content": "Task"}],
                extra_body={
                    "hea_job": "a" * 32, "hea_session": "child-one", "hea_workspace": root,
                    "hea_reasoning_effort": "high",
                    "hea_settings": {"allow_external_tools": True, "executable": "fixture-agy", "effort": "low"},
                },
            )
            client.chat.completions.create(
                messages=[{"role": "user", "content": "Task"}],
                extra_body={
                    "hea_job": "b" * 32, "hea_session": "child-one", "hea_workspace": root,
                    "hea_reasoning_effort": "high",
                    "hea_settings": {
                        "allow_external_tools": True, "executable": "fixture-agy",
                        "effort": "medium", "effort_explicit": True,
                    },
                },
            )
            self.assertEqual(configurations[0].effort, "high")
            self.assertEqual(configurations[1].effort, "medium")

    def test_empty_vendor_success_is_failed_and_cannot_be_replayed(self):
        from hea_runtime.client import AGYClient, ClientError
        launches = []

        class EmptyRunner:
            def __init__(self, config):
                pass

            def run(self, prompt):
                launches.append(prompt)
                return SimpleNamespace(response="  ", status="SUCCESS", returncode=0)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as root:
            options = dict(workspace=root, data_dir=Path(root) / "private",
                           settings={"allow_external_tools": True}, runner_factory=EmptyRunner)
            request = dict(messages=[{"role": "user", "content": "Task"}],
                           extra_body={"hea_job": "1" * 32, "hea_session": "one"})
            for _ in range(2):
                with self.assertRaises(ClientError):
                    AGYClient(**options).chat.completions.create(**request)
            self.assertEqual(len(launches), 1)

    def test_timeout_diagnostic_and_conversation_survive_retry_without_relaunch(self):
        from hea_runtime.client import AGYClient, ClientError
        from hea_runtime.runner import AGYError
        launches = []
        cid = "12345678-1234-4234-8234-123456789abc"

        class Runner:
            conversation_id = cid
            duration_seconds = 2.0

            def __init__(self, config):
                self.config = config

            def run(self, prompt):
                launches.append(prompt)
                self.config.event_callback({"event": "init", "conversation_id": cid})
                raise AGYError("AGY run timed out", "timeout")

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as root:
            options = dict(workspace=root, data_dir=Path(root) / "private",
                           settings={"allow_external_tools": True}, runner_factory=Runner)
            request = dict(messages=[{"role": "user", "content": "Task"}],
                           extra_body={"hea_job": "5" * 32, "hea_session": "owner"})
            for _ in range(2):
                client = AGYClient(**options)
                with self.assertRaises(ClientError) as caught:
                    client.chat.completions.create(**request)
                self.assertEqual(getattr(caught.exception, "code", None), "timeout")
                self.assertIn("timed out", str(caught.exception))
            self.assertEqual(len(launches), 1)
            record = client.job_status("5" * 32, "owner")
            self.assertEqual(record["conversation_id"], cid)
            self.assertEqual(record["error_code"], "timeout")
            self.assertEqual(record["state"], "failed")
            self.assertEqual(record["workspace"], str(Path(root).resolve()))
            self.assertEqual(record["executable"], "agy")
            with self.assertRaisesRegex(ClientError, "another child session"):
                client.job_status("5" * 32, "intruder")

    # Synthetic hostile values: cmd (& | ^ % ! < > " ( )), PowerShell ($ ` ; ' and the Unicode
    # single quotes PowerShell also treats as quotes) and POSIX ($( ) ` ; ' \n) metacharacters.
    HOSTILE = ["& calc.exe", "| whoami", "%COMSPEC%", "!PATH!", "^&", '" & echo pwned & "',
               "' ; Remove-Item x ; '", "\u2019; iex x; \u2018", "$(touch pwned)", "`id`", "a;b", "x\ny"]
    EXECUTION_KEYS = {"resume_argv", "resume_command", "resume_cwd"}

    def test_job_status_is_metadata_only_never_an_execution_instruction(self):
        # The stored executable is the *configured* name ("agy", a relative path, ...), not the
        # absolute .exe the runner resolved and validated at launch. Re-running it later with the
        # untrusted workspace as cwd could pick another binary (PATH order, "./agy" relative to the
        # workspace, a .cmd shim through cmd.exe), so status must not hand out argv or commands.
        from hea_runtime import client as module
        for platform in ("nt", "posix"):
            for index, value in enumerate(self.HOSTILE):
                with self.subTest(platform=platform, value=value), tempfile.TemporaryDirectory() as root:
                    token = "%032x" % (0x9a0 + index)
                    client = module.AGYClient(workspace=root, data_dir=Path(root) / "private")
                    executable = os.path.join("tools", "agy" + value)  # relative, unresolved
                    with client._database() as db:
                        db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", (token, "owner", "failed", None))
                        db.execute("INSERT INTO job_details(token,workspace,executable,conversation_id) "
                                   "VALUES(?,?,?,?)", (token, root + value, executable, value))
                    if hasattr(module, "_SHELL_PLATFORM"):
                        from unittest import mock
                        with mock.patch.object(module, "_SHELL_PLATFORM", platform):
                            record = client.job_status(token, "owner")
                    else:
                        record = client.job_status(token, "owner")
                    self.assertFalse(self.EXECUTION_KEYS & set(record), sorted(self.EXECUTION_KEYS & set(record)))
                    # Raw values round-trip verbatim as data, never quoted into a command.
                    self.assertEqual((record["workspace"], record["executable"], record["conversation_id"]),
                                     (root + value, executable, value))

    def test_runner_failure_does_not_disclose_underlying_exception(self):
        from hea_runtime.client import AGYClient, ClientError
        class BrokenRunner:
            def __init__(self, config):
                raise RuntimeError("private-fixture-value")

        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private",
                settings={"allow_external_tools": True}, runner_factory=BrokenRunner)
            with self.assertRaises(ClientError) as caught:
                client.chat.completions.create(messages=[{"role": "user", "content": "Task"}],
                    extra_body={"hea_job": "2" * 32, "hea_session": "one"})
            self.assertIsNone(caught.exception.__cause__)
            self.assertTrue(caught.exception.__suppress_context__)

    def test_cancellation_is_durable_terminal_and_not_replayed(self):
        from hea_runtime.client import AGYClient, ClientError
        from hea_runtime.runner import AGYError
        launches = []
        class Runner:
            def __init__(self, config):
                pass
            def run(self, prompt):
                launches.append(prompt)
                raise AGYError("AGY run cancelled", "cancelled")
            def close(self):
                pass
        with tempfile.TemporaryDirectory() as root:
            options = dict(workspace=root, data_dir=Path(root) / "private",
                settings={"allow_external_tools": True}, runner_factory=Runner)
            request = dict(messages=[{"role": "user", "content": "Task"}],
                extra_body={"hea_job": "6" * 32, "hea_session": "owner"})
            for _ in range(2):
                client = AGYClient(**options)
                with self.assertRaises(ClientError) as caught:
                    client.chat.completions.create(**request)
                self.assertEqual(caught.exception.code, "cancelled")
            self.assertEqual(len(launches), 1)
            record_client = AGYClient(**options)
            self.assertEqual(record_client.job_status("6" * 32, "owner")["error_code"], "cancelled")

    def test_cancel_race_after_result_keeps_cancelled_code(self):
        from hea_runtime.client import AGYClient, ClientError
        client = None
        class Runner:
            def __init__(self, config):
                pass
            def run(self, prompt):
                assert client is not None
                client.cancel()
                return SimpleNamespace(response="done", status="SUCCESS", returncode=0)
            def cancel(self):
                pass
            def close(self):
                pass
        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private",
                settings={"allow_external_tools": True}, runner_factory=Runner)
            with self.assertRaises(ClientError) as caught:
                client.chat.completions.create(messages=[{"role": "user", "content": "Task"}],
                    extra_body={"hea_job": "7" * 32, "hea_session": "owner"})
            self.assertEqual(caught.exception.code, "cancelled")
            self.assertEqual(client.job_status("7" * 32, "owner")["error_code"], "cancelled")

    def _success_fixture(self, root, token):
        from hea_runtime.client import AGYClient

        class Runner:
            def __init__(self, config):
                pass

            def run(self, prompt):
                return SimpleNamespace(response="done", status="SUCCESS", returncode=0)

            def close(self):
                pass

        options = dict(workspace=root, data_dir=Path(root) / "private",
                       settings={"allow_external_tools": True}, runner_factory=Runner)
        request = dict(messages=[{"role": "user", "content": "Task"}],
                       extra_body={"hea_job": token, "hea_session": "owner"})
        return AGYClient(**options), request

    def _row(self, client, token):
        with client._database() as db:
            return db.execute("SELECT j.state,j.response,d.duration_seconds,d.error_code FROM jobs j "
                              "JOIN job_details d ON d.token=j.token WHERE j.token=?", (token,)).fetchone()

    def test_success_and_duration_commit_together_or_not_at_all(self):
        from hea_runtime.client import ClientError
        token = "8" * 32
        with tempfile.TemporaryDirectory() as root:
            client, request = self._success_fixture(root, token)
            with client._database() as db:
                db.execute("CREATE TRIGGER fixture_abort_success_duration BEFORE UPDATE OF duration_seconds "
                           "ON job_details WHEN NEW.error_code IS NULL BEGIN SELECT RAISE(ABORT, 'fixture'); END")
            with self.assertRaises(ClientError):
                client.chat.completions.create(**request)
            state, response, _, error_code = self._row(client, token)
            self.assertEqual(state, "failed")
            self.assertIsNone(response, "a success must not be half-written next to a failed state")
            self.assertEqual(error_code, "execution_failed")
            with self.assertRaises(ClientError):
                client.chat.completions.create(**request)

    def test_storage_error_after_durable_success_does_not_reclassify_it_as_failed(self):
        from unittest import mock
        from hea_runtime import client as module
        token = "a1" * 16
        launches, armed, fired, opens_after_run = [], [], [], []
        real_close, real_prepare = module._close_pins, module._prepare_private_database
        with tempfile.TemporaryDirectory() as root:
            client, request = self._success_fixture(root, token)
            fixture_factory = client.runner_factory

            def factory(config):
                runner = fixture_factory(config)
                run = runner.run

                def tracked(prompt):
                    launches.append(prompt)
                    result = run(prompt)
                    armed.append(True)  # the next storage context is the success transaction
                    return result
                runner.run = tracked
                return runner
            client.runner_factory = factory

            def counting_prepare(*args, **kwargs):
                if armed or fired:
                    opens_after_run.append(True)
                return real_prepare(*args, **kwargs)

            def failing_close(pins):
                real_close(pins)  # release the real handles first; the fault is purely post-commit
                if armed and not fired:
                    fired.append(True)
                    raise OSError("fixture storage failure after the success commit")

            with mock.patch.object(module, "_prepare_private_database", counting_prepare), \
                    mock.patch.object(module, "_close_pins", failing_close):
                with self.assertRaises(module.ClientError) as caught:
                    client.chat.completions.create(**request)
            self.assertEqual(fired, [True], "the fault must fire after the success transaction committed")
            self.assertEqual(len(opens_after_run), 2, "the failure handler must really attempt its own write")
            self.assertIsNone(caught.exception.__cause__)
            state, response, duration, error_code = self._row(client, token)
            self.assertEqual((state, response, error_code), ("completed", "done", None))
            self.assertIsNotNone(duration)
            with client._database() as db:
                self.assertIsNone(db.execute("SELECT error_message FROM job_details WHERE token=?",
                                             (token,)).fetchone()[0])
            # The durable success is served from the fence: no relaunch, same answer.
            retry, _ = self._success_fixture(root, token)
            retry.runner_factory = factory
            self.assertEqual(retry.chat.completions.create(**request).choices[0].message.content, "done")
            self.assertEqual(len(launches), 1)

    def test_failure_record_never_overwrites_a_completed_job(self):
        from hea_runtime.client import AGYClient, ClientError
        token = "b2" * 16
        client_box = []

        class Runner:
            def __init__(self, config):
                pass

            def run(self, prompt):
                # Another writer durably completed this token while the run was in flight.
                with client_box[0]._database() as db:
                    db.execute("UPDATE jobs SET state='completed',response='kept' WHERE token=?", (token,))
                raise RuntimeError("fixture failure")

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private",
                               settings={"allow_external_tools": True}, runner_factory=Runner)
            client_box.append(client)
            with self.assertRaises(ClientError):
                client.chat.completions.create(messages=[{"role": "user", "content": "Task"}],
                                               extra_body={"hea_job": token, "hea_session": "owner"})
            state, response, _, error_code = self._row(client, token)
            self.assertEqual((state, response, error_code), ("completed", "kept", None))

    def test_storage_context_closes_database_connection(self):
        import sqlite3
        from hea_runtime.client import AGYClient
        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private")
            with client._database() as connection:
                self.assertEqual(connection.execute("SELECT 1").fetchone()[0], 1)
            with self.assertRaises(sqlite3.ProgrammingError):
                connection.execute("SELECT 1")

    @unittest.skipUnless(os.name == "posix", "POSIX mode bits; Windows ACL coverage is in WindowsPrivacyTests")
    def test_existing_cache_permissions_are_tightened_without_losing_rows(self):
        import stat
        from hea_runtime.client import AGYClient
        with tempfile.TemporaryDirectory() as root:
            data_dir = Path(root) / "private"
            client = AGYClient(workspace=root, data_dir=data_dir)
            with client._database() as db:
                db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", ("9" * 32, "owner", "completed", "saved"))
            path = data_dir / "jobs.sqlite3"
            data_dir.chmod(0o755)
            path.chmod(0o644)
            with client._database() as db:
                self.assertEqual(db.execute("SELECT response FROM jobs").fetchone()[0], "saved")
                self.assertEqual(stat.S_IMODE(data_dir.stat().st_mode), 0o700)
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_nontext_input_is_refused_before_any_launch(self):
        from hea_runtime.client import AGYClient, ClientError
        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private",
                               settings={"allow_external_tools": True},
                               runner_factory=lambda config: self.fail("Must not launch"))
            with self.assertRaisesRegex(ClientError, "text-only"):
                client.chat.completions.create(messages=[{"role": "user", "content": [
                    {"type": "image_url", "image_url": {"url": "https://example.invalid/image.png"}}
                ]}], extra_body={"hea_job": "b" * 32, "hea_session": "child-one"})

    def test_failed_job_is_not_replayed_by_a_new_client(self):
        from hea_runtime.client import AGYClient, ClientError
        launches = []

        class FailingRunner:
            def __init__(self, config):
                pass

            def run(self, prompt):
                launches.append(prompt)
                raise RuntimeError("fixture error without credentials")

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as root:
            options = dict(workspace=root, data_dir=Path(root) / "private", settings={"allow_external_tools": True},
                           runner_factory=FailingRunner)
            request = dict(messages=[{"role": "user", "content": "Task"}],
                           extra_body={"hea_job": "c" * 32, "hea_session": "child-one"})
            for _ in range(2):
                with self.assertRaises(ClientError):
                    AGYClient(**options).chat.completions.create(**request)
            self.assertEqual(len(launches), 1)

    def test_cached_job_is_not_visible_to_another_session(self):
        from hea_runtime.client import AGYClient, ClientError
        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private", settings={"allow_external_tools": True})
            with client._database() as db:
                db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", ("d" * 32, "owner", "completed", "private answer"))
            with self.assertRaisesRegex(ClientError, "another child session"):
                client.chat.completions.create(messages=[{"role": "user", "content": "Task"}],
                                               extra_body={"hea_job": "d" * 32, "hea_session": "other"})

    def test_concurrent_requests_on_one_client_are_refused(self):
        import threading
        from hea_runtime.client import AGYClient, ClientError
        started, release = threading.Event(), threading.Event()
        errors = []

        class BlockingRunner:
            def __init__(self, config):
                pass

            def run(self, prompt):
                started.set()
                if not release.wait(5):
                    raise RuntimeError("fixture deadline")
                return SimpleNamespace(response="done", status="SUCCESS", returncode=0)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private", settings={"allow_external_tools": True},
                               runner_factory=BlockingRunner)
            request = dict(messages=[{"role": "user", "content": "Task"}],
                           extra_body={"hea_job": "e" * 32, "hea_session": "one"})

            def work():
                try:
                    client.chat.completions.create(**request)
                except Exception as error:
                    errors.append(error)

            thread = threading.Thread(target=work)
            thread.start()
            try:
                self.assertTrue(started.wait(3))
                with self.assertRaisesRegex(ClientError, "concurrent"):
                    client.chat.completions.create(messages=request["messages"],
                                                   extra_body={"hea_job": "f" * 32, "hea_session": "two"})
            finally:
                release.set()
                thread.join(5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])

    def test_job_status_does_not_write_ddl_or_create_journal(self):
        import sqlite3
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = module.AGYClient(workspace=root, data_dir=Path(root) / "private")
            token = "a" * 32
            with client._database() as db:
                db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", (token, "owner", "completed", "secret"))
                db.execute("INSERT INTO job_details(token,workspace,executable) VALUES(?,?,?)",
                           (token, root, "agy"))
            journal = client.data_dir / "jobs.sqlite3-journal"
            if journal.exists():
                journal.unlink()
            real_connect = module.sqlite3.connect
            denied = {sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_INSERT,
                      sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_ALTER_TABLE,
                      sqlite3.SQLITE_DROP_TABLE}
            seen = []

            def read_only_connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)

                def authorizer(action, arg1, arg2, dbname, source):
                    seen.append(action)
                    return sqlite3.SQLITE_DENY if action in denied else sqlite3.SQLITE_OK

                conn.set_authorizer(authorizer)
                return conn

            with mock.patch.object(module.sqlite3, "connect", read_only_connect):
                record = client.job_status(token, "owner")
            self.assertEqual(record["state"], "completed")
            self.assertFalse(denied & set(seen), sorted(denied & set(seen)))
            self.assertFalse(journal.exists())

    def test_ensure_schema_recovers_missing_table_when_one_table_exists(self):
        from hea_runtime.client import AGYClient
        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private")
            with client._database() as db:
                db.execute("DROP TABLE job_details")
                count = db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('jobs','job_details')"
                ).fetchone()[0]
                self.assertEqual(count, 1)
            with client._database() as db:
                count = db.execute(
                    "SELECT count(*) FROM sqlite_master WHERE type='table' AND name IN ('jobs','job_details')"
                ).fetchone()[0]
                self.assertEqual(count, 2)

    def test_retention_prunes_only_expired_non_started_jobs(self):
        import time
        from hea_runtime.client import AGYClient

        class FixtureRunner:
            def run(self, prompt):
                return SimpleNamespace(response="fresh", status="SUCCESS", returncode=0)

            def cancel(self):
                return None

            def close(self):
                return None

        with tempfile.TemporaryDirectory() as root:
            data_dir = Path(root) / "private"
            client = AGYClient(
                workspace=root,
                data_dir=data_dir,
                settings={"allow_external_tools": True, "executable": "fixture-agy", "retention_days": 7},
                runner_factory=lambda cfg: FixtureRunner(),
            )
            now = time.time()
            old_ts = now - (10 * 86400)
            recent_ts = now - (2 * 86400)
            with client._database() as db:
                db.execute("BEGIN IMMEDIATE")
                for tok, state, ts in (
                    ("a" * 32, "completed", old_ts),
                    ("b" * 32, "failed", old_ts),
                    ("c" * 32, "started", old_ts),
                    ("d" * 32, "completed", recent_ts),
                ):
                    db.execute("INSERT INTO jobs(token,session,state,response,created_at) VALUES(?,?,?,?,?)",
                               (tok, "s1", state, "ok", ts))
                    db.execute("INSERT INTO job_details(token,workspace,executable) VALUES(?,?,?)",
                               (tok, root, "fixture-agy"))
            client.chat.completions.create(
                model="agy-default",
                messages=[{"role": "user", "content": "hi"}],
                extra_body={"hea_job": "e" * 32, "hea_session": "s1"},
            )
            with client._database() as db:
                tokens = {row[0] for row in db.execute("SELECT token FROM jobs").fetchall()}
            self.assertNotIn("a" * 32, tokens)
            self.assertNotIn("b" * 32, tokens)
            self.assertIn("c" * 32, tokens)
            self.assertIn("d" * 32, tokens)
            self.assertIn("e" * 32, tokens)

    def test_prompt_limit_refuses_before_spawning_runner(self):
        from hea_runtime.client import AGYClient, ClientError
        with tempfile.TemporaryDirectory() as root:
            launches = []
            client = AGYClient(
                workspace=root,
                data_dir=Path(root) / "private",
                settings={"allow_external_tools": True, "executable": "fixture-agy", "max_prompt_bytes": 512},
                runner_factory=lambda cfg: launches.append(cfg),
            )
            with self.assertRaisesRegex(ClientError, "exceeds 512 bytes"):
                client.chat.completions.create(
                    model="agy-default",
                    messages=[{"role": "user", "content": "x" * 2000}],
                    extra_body={"hea_job": "f" * 32, "hea_session": "s1"},
                )
            self.assertEqual(launches, [])

    def test_plain_text_response_truncates_while_schema_response_fails(self):
        from hea_runtime.client import AGYClient, ClientError

        class FixtureRunner:
            def __init__(self, response):
                self._response = response

            def run(self, prompt):
                return SimpleNamespace(response=self._response, status="SUCCESS", returncode=0)

            def cancel(self):
                return None

            def close(self):
                return None

        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(
                workspace=root,
                data_dir=Path(root) / "private",
                settings={"allow_external_tools": True, "executable": "fixture-agy", "max_response_bytes": 120},
                runner_factory=lambda cfg: FixtureRunner("word " * 80),
            )
            reply = client.chat.completions.create(
                model="agy-default",
                messages=[{"role": "user", "content": "hi"}],
                extra_body={"hea_job": "1" * 32, "hea_session": "s1"},
            )
            content = reply.choices[0].message.content
            self.assertIn("[truncated: output exceeded limit]", content)
            self.assertLessEqual(len(content.encode("utf-8")), 120)

            schema_client = AGYClient(
                workspace=root,
                data_dir=Path(root) / "private_schema",
                settings={"allow_external_tools": True, "executable": "fixture-agy", "max_response_bytes": 60},
                runner_factory=lambda cfg: FixtureRunner('{"text":"' + ("a" * 200) + '"}'),
            )
            with self.assertRaisesRegex(ClientError, "exceeded its limit"):
                schema_client.chat.completions.create(
                    model="agy-default",
                    messages=[{"role": "user", "content": "hi"}],
                    response_format={"type": "json_schema", "json_schema": {"schema": {"type": "object"}}},
                    extra_body={"hea_job": "2" * 32, "hea_session": "s1"},
                )


@unittest.skipUnless(os.name == "nt", "Windows ACL semantics; POSIX mode bits are covered in ClientTests")
class WindowsPrivacyTests(unittest.TestCase):
    """Independent ACL checks via the built-in icacls/whoami, never via the code under test."""

    SYSTEM32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32"

    def _run(self, *args):
        return subprocess.run([str(a) for a in args], capture_output=True, check=True)

    def _user_sid(self):
        out = self._run(self.SYSTEM32 / "whoami.exe", "/user", "/fo", "csv", "/nh").stdout.decode(errors="replace")
        return re.findall(r'"(S-1-[0-9-]+)"', out)[-1]

    def _dacl(self, path):
        with tempfile.TemporaryDirectory() as scratch:
            saved = Path(scratch) / "acl.txt"
            self._run(self.SYSTEM32 / "icacls.exe", path, "/save", saved)
            lines = saved.read_bytes().decode("utf-16-le").lstrip("\ufeff").splitlines()
        match = re.fullmatch(r"D:([A-Z]*)((?:\([^)]*\))*)", lines[1].strip())
        if match is None:
            self.fail("Unparseable DACL: " + lines[1])
        return match.group(1), re.findall(r"\(([^)]*)\)", match.group(2))

    def _grant_everyone(self, path, directory=False):
        self._run(self.SYSTEM32 / "icacls.exe", path, "/grant",
                  "*S-1-1-0:(OI)(CI)(R)" if directory else "*S-1-1-0:(R)")
        self.assertTrue(any(ace.split(";")[5] == "WD" for ace in self._dacl(path)[1]))

    def assertPrivate(self, path, protected=True):
        flags, aces = self._dacl(path)
        if protected:
            self.assertIn("P", flags, "DACL must not inherit from the parent")
        sid = self._user_sid()
        allowed = [ace.split(";") for ace in aces if ace.split(";")[0] != "D"]
        self.assertTrue(allowed, "the owner must keep access")
        for fields in allowed:
            self.assertEqual(fields[0], "A", fields)
            self.assertEqual(fields[5], sid, fields)
        return allowed

    def _client(self, root, data_dir=None):
        from hea_runtime.client import AGYClient
        return AGYClient(workspace=root, data_dir=data_dir or Path(root) / "private")

    def test_new_cache_directory_and_database_get_protected_owner_only_dacl(self):
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database() as db:
                self.assertEqual(db.execute("SELECT 1").fetchone()[0], 1)
            directory_aces = self.assertPrivate(client.data_dir)
            self.assertTrue(all("OI" in f[1] and "CI" in f[1] for f in directory_aces), directory_aces)
            self.assertPrivate(client.data_dir / "jobs.sqlite3")

    def test_existing_permissive_cache_is_tightened_without_losing_rows(self):
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database() as db:
                db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", ("9" * 32, "owner", "completed", "saved"))
            path = client.data_dir / "jobs.sqlite3"
            self._grant_everyone(client.data_dir, directory=True)
            self._grant_everyone(path)
            with client._database() as db:
                self.assertEqual(db.execute("SELECT response FROM jobs").fetchone()[0], "saved")
            self.assertPrivate(client.data_dir)
            self.assertPrivate(path)

    def test_files_sqlite_creates_later_inherit_the_private_acl(self):
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database():
                pass
            journal = client.data_dir / "jobs.sqlite3-journal"
            journal.write_bytes(b"")
            self.assertPrivate(journal, protected=False)

    def test_existing_sqlite_sidecar_is_tightened(self):
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database():
                pass
            journal = client.data_dir / "jobs.sqlite3-journal"
            journal.write_bytes(b"")
            self._grant_everyone(journal)
            with client._database():
                pass
            self.assertPrivate(journal)

    def test_unverified_acl_fails_closed_before_sqlite_opens(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            data_dir = Path(root) / "private"
            data_dir.mkdir()
            self._grant_everyone(data_dir, directory=True)
            with mock.patch.object(module, "_windows_apply_private_dacl", lambda path, directory: None), \
                    mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                with self.assertRaisesRegex(module.ClientError, "private"):
                    with self._client(root, data_dir)._database():
                        pass
            connect.assert_not_called()
            self.assertFalse((data_dir / "jobs.sqlite3").exists())

    def test_acl_api_error_fails_closed_before_sqlite_opens(self):
        from unittest import mock
        from hea_runtime import client as module

        def broken(path, directory):
            raise OSError(5, "fixture access denied")

        with tempfile.TemporaryDirectory() as root:
            with mock.patch.object(module, "_windows_apply_private_dacl", broken), \
                    mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                with self.assertRaises(module.ClientError) as caught:
                    with self._client(root)._database():
                        pass
            connect.assert_not_called()
            self.assertIsNone(caught.exception.__cause__)
            self.assertNotIn("fixture access denied", str(caught.exception))

    def test_foreign_owner_fails_closed_without_changing_acl(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            data_dir = Path(root) / "private"
            data_dir.mkdir()
            before = self._dacl(data_dir)
            with mock.patch.object(module, "_windows_user_sid", lambda: "S-1-5-18"), \
                    mock.patch.object(module, "_windows_token_owner_sid", lambda: "S-1-5-18"), \
                    mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                with self.assertRaisesRegex(module.ClientError, "different owner"):
                    with self._client(root, data_dir)._database():
                        pass
            connect.assert_not_called()
            self.assertEqual(self._dacl(data_dir), before)

    def test_token_default_owner_other_than_user_fails_closed_before_creating_anything(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            data_dir = Path(root) / "private"
            with mock.patch.object(module, "_windows_token_owner_sid", lambda: "S-1-5-32-544"), \
                    mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                with self.assertRaisesRegex(module.ClientError, "TokenOwner"):
                    with self._client(root, data_dir)._database():
                        pass
            connect.assert_not_called()
            self.assertFalse(data_dir.exists())

    def test_token_sids_are_read_from_the_real_process_token(self):
        from hea_runtime import client as module
        self.assertEqual(module._windows_user_sid(), self._user_sid())
        self.assertRegex(module._windows_token_owner_sid(), r"^S-1-[0-9-]+$")

    def test_sidecar_removed_concurrently_does_not_block_a_private_open(self):
        from unittest import mock
        from hea_runtime import client as module
        for hook in ("_reject_reparse_point", "_windows_security", "_windows_apply_private_dacl"):
            with self.subTest(hook=hook), tempfile.TemporaryDirectory() as root:
                client = self._client(root)
                with client._database() as db:
                    db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", ("9" * 32, "owner", "completed", "saved"))
                journal = client.data_dir / "jobs.sqlite3-journal"
                journal.write_bytes(b"")
                real = getattr(module, hook)

                def vanish_first(path, *args, **kwargs):
                    if str(path).endswith("-journal") and journal.exists():
                        journal.unlink()  # SQLite in another connection finished its transaction.
                    return real(path, *args, **kwargs)

                with mock.patch.object(module, hook, vanish_first):
                    with client._database() as db:
                        self.assertEqual(db.execute("SELECT response FROM jobs").fetchone()[0], "saved")
                self.assertPrivate(client.data_dir)
                self.assertPrivate(client.data_dir / "jobs.sqlite3")

    def test_present_sidecar_that_cannot_be_secured_still_fails_closed(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database():
                pass
            journal = client.data_dir / "jobs.sqlite3-journal"
            journal.write_bytes(b"")
            real = module._windows_apply_private_dacl

            def deny_sidecar(path, directory):
                if str(path).endswith("-journal"):
                    raise PermissionError(5, "fixture access denied")
                return real(path, directory)

            with mock.patch.object(module, "_windows_apply_private_dacl", deny_sidecar), \
                    mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                with self.assertRaisesRegex(module.ClientError, "private"):
                    with client._database():
                        pass
            connect.assert_not_called()
            self.assertTrue(journal.exists())

    @staticmethod
    def _kernel32():
        import ctypes
        from ctypes import wintypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateFileW.restype = wintypes.HANDLE
        kernel32.CreateFileW.argtypes = (wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                                         wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE)
        kernel32.SetFileInformationByHandle.argtypes = (wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p,
                                                        wintypes.DWORD)
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        return ctypes, kernel32

    def _delete_pending(self, path):
        """Put `path` in the state SQLite's journal delete leaves while another handle is open.

        Legacy FileDispositionInfo keeps the name until the returned handle closes; every new open
        of the name then fails with STATUS_DELETE_PENDING, which Win32 reports as ACCESS_DENIED.
        """
        ctypes, kernel32 = self._kernel32()
        handle = kernel32.CreateFileW(str(path), 0x00010000 | 0x80, 0x7, None, 3, 0, None)  # DELETE
        if handle in (None, ctypes.c_void_p(-1).value):
            raise ctypes.WinError(ctypes.get_last_error())
        flag = ctypes.c_ubyte(1)
        if not kernel32.SetFileInformationByHandle(handle, 4, ctypes.byref(flag), 1):  # FileDispositionInfo
            error = ctypes.get_last_error()
            kernel32.CloseHandle(handle)
            raise ctypes.WinError(error)
        try:
            with self.assertRaises(PermissionError, msg="fixture must reproduce the delete-pending EACCES"):
                open(path, "rb").close()
        except BaseException:
            kernel32.CloseHandle(handle)
            raise
        return lambda: kernel32.CloseHandle(handle)

    def test_delete_pending_sidecar_is_not_a_denied_acl(self):
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database() as db:
                db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", ("9" * 32, "owner", "completed", "saved"))
            journal = client.data_dir / "jobs.sqlite3-journal"
            journal.write_bytes(b"")
            release = self._delete_pending(journal)
            try:
                path, pins = module._prepare_private_database(client.data_dir)
                module._close_pins(pins)
            finally:
                release()
            self.assertFalse(os.path.lexists(journal))
            with client._database() as db:
                self.assertEqual(db.execute("SELECT response FROM jobs").fetchone()[0], "saved")
            self.assertPrivate(client.data_dir)
            self.assertPrivate(path)

    def test_delete_pending_main_database_still_fails_closed(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database():
                pass
            release = self._delete_pending(client.data_dir / "jobs.sqlite3")
            try:
                with mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                    with self.assertRaises(module.ClientError):
                        with client._database():
                            pass
                connect.assert_not_called()
            finally:
                release()

    def test_sidecar_recreated_between_acl_write_and_readback_is_rechecked(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database() as db:
                db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", ("9" * 32, "owner", "completed", "saved"))
            journal = client.data_dir / "jobs.sqlite3-journal"
            journal.write_bytes(b"")
            real, recreated = module._windows_apply_private_dacl, []

            def sqlite_recreates_journal(path, directory):
                real(path, directory)
                if str(path).endswith("-journal") and not recreated:
                    # Another connection ended its transaction and began a new one: a new file
                    # with only the directory's inherited ACE, i.e. not (yet) protected.
                    os.unlink(path)
                    Path(path).write_bytes(b"")
                    recreated.append(True)

            with mock.patch.object(module, "_windows_apply_private_dacl", sqlite_recreates_journal):
                with client._database() as db:
                    self.assertEqual(db.execute("SELECT response FROM jobs").fetchone()[0], "saved")
            self.assertEqual(recreated, [True])
            self.assertPrivate(journal)

    def test_sidecar_acl_that_really_denies_the_owner_fails_closed(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database() as db:
                db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", ("9" * 32, "owner", "completed", "saved"))
            journal = client.data_dir / "jobs.sqlite3-journal"
            journal.write_bytes(b"")
            # OWNER RIGHTS deny removes the owner's implicit READ_CONTROL/WRITE_DAC: a real denial.
            self._run(self.SYSTEM32 / "icacls.exe", journal, "/deny", "*S-1-3-4:(F)")
            try:
                with self.assertRaises(PermissionError, msg="fixture must really deny the owner"):
                    journal.read_bytes()
                with mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                    with self.assertRaisesRegex(module.ClientError, "private"):
                        with client._database():
                            pass
                connect.assert_not_called()
                self.assertTrue(os.path.lexists(journal), "a denied sidecar must not be treated as absent")
            finally:
                os.unlink(journal)  # allowed through the private directory's FILE_DELETE_CHILD

    def test_sidecar_hidden_from_existence_checks_by_access_denied_still_fails_closed(self):
        # os.path.lexists/exists return False on *any* OSError, including PermissionError: e.g.
        # on this host a file is reported absent once lstat itself is denied (parent without
        # FILE_LIST_DIRECTORY plus a deny ACE on the file). Simulate exactly that swallowing for
        # the sidecar names while the sidecar really denies its owner; the gate must still see it.
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database() as db:
                db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", ("9" * 32, "owner", "completed", "saved"))
            journal = client.data_dir / "jobs.sqlite3-journal"
            journal.write_bytes(b"")
            self._run(self.SYSTEM32 / "icacls.exe", journal, "/deny", "*S-1-3-4:(F)")
            real_lexists, real_exists = os.path.lexists, os.path.exists

            def swallowing(real):
                def check(path):
                    if str(path).endswith(module._SQLITE_SIDECARS):
                        return False  # what the stdlib returns when lstat raises PermissionError
                    return real(path)
                return check

            try:
                with mock.patch("os.path.lexists", swallowing(real_lexists)), \
                        mock.patch("os.path.exists", swallowing(real_exists)), \
                        mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                    with self.assertRaisesRegex(module.ClientError, "private"):
                        with client._database():
                            pass
                connect.assert_not_called()
                self.assertTrue(real_lexists(journal), "a denied sidecar must not be treated as absent")
            finally:
                os.unlink(journal)

    def test_sidecar_name_state_classifies_only_delete_pending_and_absent_as_gone(self):
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            present, missing = Path(root) / "present", Path(root) / "missing"
            present.write_bytes(b"")
            self.assertEqual(module._windows_name_state(present), "present")
            self.assertEqual(module._windows_name_state(missing), "absent")
            pending = Path(root) / "pending"
            pending.write_bytes(b"")
            release = self._delete_pending(pending)
            try:
                self.assertEqual(module._windows_name_state(pending), "delete_pending")
            finally:
                release()

    def test_stress_journal_churn_never_fails_a_private_open(self):
        """Real SQLite under journal churn: full connect + transactions, every error surfaces.

        Each iteration goes through the client's own storage context (private-ACL gate, real
        sqlite3.connect, BEGIN IMMEDIATE), runs a complete fenced job, and checks that an
        exception raised inside a transaction propagates unchanged and rolls back. Exceptions
        of any type, in the main loop or in a writer thread, fail the test.
        """
        seconds = float(os.environ.get("HEA_STRESS_SECONDS", "0") or 0)
        if seconds <= 0:
            self.skipTest("set HEA_STRESS_SECONDS to run the journal-churn stress")
        import sqlite3
        import threading
        import time
        from hea_runtime.client import AGYClient

        class Sentinel(Exception):
            pass

        class Runner:
            def __init__(self, config):
                pass

            def run(self, prompt):
                return SimpleNamespace(response="stress answer", status="SUCCESS", returncode=0)

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as root:
            client = AGYClient(workspace=root, data_dir=Path(root) / "private",
                               settings={"allow_external_tools": True}, runner_factory=Runner)
            with client._database():
                pass
            stop, failures, writer_errors = threading.Event(), [], []
            counts = {"iterations": 0, "jobs": 0, "rollbacks": 0, "writer_commits": 0}
            counts_lock = threading.Lock()

            def writer():
                try:
                    db = sqlite3.connect(client.data_dir / "jobs.sqlite3", timeout=30)
                    try:
                        index = 0
                        while not stop.is_set():
                            with db:
                                db.execute("INSERT OR REPLACE INTO jobs(token,session,state,response) VALUES(?,?,?,?)",
                                           ("%032x" % (index % 50), "s", "completed", "x" * 2000))
                            index += 1
                            with counts_lock:
                                counts["writer_commits"] += 1
                            # Real concurrent sessions write briefly and then yield. A zero-gap
                            # commit loop starves SQLite's sleep-based busy handler (rollback
                            # journal mode) and measures lock fairness, not the client.
                            stop.wait(0.005)
                    finally:
                        db.close()
                except BaseException as error:  # surfaced below; a dead writer means no churn
                    writer_errors.append(repr(error))

            writers = [threading.Thread(target=writer) for _ in range(2)]
            for thread in writers:
                thread.start()
            try:
                deadline = time.monotonic() + seconds
                while time.monotonic() < deadline:
                    index = counts["iterations"]
                    counts["iterations"] += 1
                    try:
                        token = "%032x" % (0xABC << 100 | index)
                        response = client.chat.completions.create(
                            messages=[{"role": "user", "content": "Task"}],
                            extra_body={"hea_job": token, "hea_session": "stress"})
                        self.assertEqual(response.choices[0].message.content, "stress answer")
                        self.assertEqual(client.job_status(token, "stress")["state"], "completed")
                        counts["jobs"] += 1
                        rollback_token = "%032x" % (0xDEF << 100 | index)
                        with self.assertRaises(Sentinel):
                            with client._database() as db:
                                db.execute("BEGIN IMMEDIATE")
                                db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)",
                                           (rollback_token, "stress", "started", None))
                                raise Sentinel()
                        with client._database() as db:
                            self.assertIsNone(db.execute("SELECT 1 FROM jobs WHERE token=?",
                                                         (rollback_token,)).fetchone())
                        counts["rollbacks"] += 1
                    except Exception as error:
                        failures.append("%s: %s" % (type(error).__name__, error))
            finally:
                stop.set()
                for thread in writers:
                    thread.join(30)
            self.assertFalse(any(thread.is_alive() for thread in writers), "writer did not stop")
            self.assertEqual(writer_errors, [])
            self.assertEqual(failures[:5], [], "%d failures in %d iterations" % (len(failures), counts["iterations"]))
            self.assertGreater(counts["writer_commits"], 0, "no journal churn happened")
            self.assertGreater(counts["jobs"], 0)
            self.assertEqual(counts["rollbacks"], counts["jobs"])
            with client._database() as db:
                self.assertEqual(db.execute("SELECT COUNT(*) FROM jobs WHERE session='stress' AND state='completed'")
                                 .fetchone()[0], counts["jobs"])
            self.assertPrivate(client.data_dir)
            self.assertPrivate(client.data_dir / "jobs.sqlite3")
            print("\n[stress] %(iterations)d iterations, %(jobs)d jobs, %(rollbacks)d rollbacks, "
                  "%(writer_commits)d writer commits" % counts, file=sys.stderr)

    def _swap_during_open(self, action):
        """Run `action` in the window right before SQLite opens the database by name."""
        from unittest import mock
        from hea_runtime import client as module
        real_connect = module.sqlite3.connect
        outcomes = []

        def racing_connect(*args, **kwargs):
            try:
                action()
                outcomes.append("swapped")
            except OSError as error:
                outcomes.append(error)
            return real_connect(*args, **kwargs)
        return mock.patch.object(module.sqlite3, "connect", racing_connect), outcomes

    def test_ancestor_cannot_be_renamed_between_verification_and_open(self):
        with tempfile.TemporaryDirectory() as root:
            outer = Path(root) / "outer"
            data_dir = outer / "private"
            client = self._client(root, data_dir)
            patcher, outcomes = self._swap_during_open(lambda: os.rename(outer, Path(root) / "moved"))
            with patcher:
                with client._database() as db:
                    db.execute("SELECT 1")
            self.assertEqual(len(outcomes), 1)
            self.assertIsInstance(outcomes[0], PermissionError, "ancestor rename must be blocked while pinned")
            self.assertTrue((data_dir / "jobs.sqlite3").exists())
            self.assertPrivate(data_dir / "jobs.sqlite3")
            os.rename(outer, Path(root) / "moved")  # pins are released once the context exits

    def test_retargeted_ancestor_junction_cannot_redirect_the_open(self):
        import _winapi
        with tempfile.TemporaryDirectory() as root:
            real, decoy = Path(root) / "real", Path(root) / "decoy"
            real.mkdir()
            decoy.mkdir()
            link = Path(root) / "link"
            _winapi.CreateJunction(str(real), str(link))
            client = self._client(root, link / "private")

            def retarget():
                os.rmdir(link)
                (decoy / "private").mkdir()
                _winapi.CreateJunction(str(decoy), str(link))

            patcher, outcomes = self._swap_during_open(retarget)
            with patcher:
                with client._database() as db:
                    db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", ("9" * 32, "owner", "completed", "pinned"))
            self.assertEqual(outcomes, ["swapped"])
            self.assertTrue((real / "private" / "jobs.sqlite3").exists())
            self.assertFalse((decoy / "private" / "jobs.sqlite3").exists())
            self.assertPrivate(real / "private" / "jobs.sqlite3")

    def test_reparse_point_cache_directory_is_refused(self):
        import _winapi
        from hea_runtime.client import ClientError
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "target"
            target.mkdir()
            link = Path(root) / "private"
            _winapi.CreateJunction(str(target), str(link))
            before = self._dacl(target)
            with self.assertRaisesRegex(ClientError, "reparse"):
                with self._client(root, link)._database():
                    pass
            self.assertEqual(self._dacl(target), before)
            self.assertFalse((target / "jobs.sqlite3").exists())

    def test_database_file_cannot_be_replaced_between_verification_and_open(self):
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database() as db:
                db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", ("9" * 32, "owner", "completed", "pinned"))
            db_path = client.data_dir / "jobs.sqlite3"
            patcher, outcomes = self._swap_during_open(lambda: os.unlink(db_path))
            with patcher:
                with client._database() as db:
                    self.assertEqual(db.execute("SELECT response FROM jobs").fetchone()[0], "pinned")
            self.assertEqual(len(outcomes), 1)
            self.assertIsInstance(outcomes[0], PermissionError, "database file unlink must be blocked while pinned")
            self.assertPrivate(db_path)

    def test_hardlinked_database_file_is_refused(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database():
                pass
            alias = Path(root) / "alias.sqlite3"
            os.link(client.data_dir / "jobs.sqlite3", alias)
            self._grant_everyone(alias)
            before = self._dacl(alias)
            with mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                with self.assertRaisesRegex(module.ClientError, "hard links"):
                    with client._database():
                        pass
            connect.assert_not_called()
            self.assertEqual(self._dacl(alias), before)

    def test_foreign_owned_database_file_is_refused_without_changing_acl(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database():
                pass
            db_path = client.data_dir / "jobs.sqlite3"
            self._grant_everyone(db_path)
            before = self._dacl(db_path)
            real_security = module._windows_security

            def foreign_db_security(path):
                if Path(path).name == "jobs.sqlite3":
                    return "S-1-5-18", True, [(module._ACCESS_ALLOWED_ACE_TYPE, 0, "S-1-5-18")]
                return real_security(path)

            with mock.patch.object(module, "_windows_security", foreign_db_security), \
                    mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                with self.assertRaisesRegex(module.ClientError, "different owner"):
                    with client._database():
                        pass
            connect.assert_not_called()
            self.assertEqual(self._dacl(db_path), before)

    def test_symlinked_database_file_is_refused(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "target.sqlite3"
            target.write_bytes(b"")
            self._grant_everyone(target)
            before = self._dacl(target)
            client = self._client(root)
            client.data_dir.mkdir()
            db_path = client.data_dir / "jobs.sqlite3"
            try:
                os.symlink(target, db_path)
            except OSError as exc:
                if getattr(exc, "winerror", None) == 1314:
                    self.skipTest("SeCreateSymbolicLinkPrivilege not available for file symlink fixture")
                raise
            with mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                with self.assertRaisesRegex(module.ClientError, "reparse"):
                    with client._database():
                        pass
            connect.assert_not_called()
            self.assertEqual(self._dacl(target), before)

    def test_junction_or_directory_database_path_is_refused(self):
        import _winapi
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            target = Path(root) / "target_dir"
            target.mkdir()
            before = self._dacl(target)
            client = self._client(root)
            client.data_dir.mkdir()
            db_path = client.data_dir / "jobs.sqlite3"
            _winapi.CreateJunction(str(target), str(db_path))
            with mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                with self.assertRaisesRegex(module.ClientError, "reparse"):
                    with client._database():
                        pass
            connect.assert_not_called()
            self.assertEqual(self._dacl(target), before)
            os.rmdir(db_path)
            db_path.mkdir()
            with mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                with self.assertRaisesRegex(module.ClientError, "directory"):
                    with client._database():
                        pass
            connect.assert_not_called()

    def test_transient_delete_pending_sidecar_recovers_on_write(self):
        import threading
        import time
        from hea_runtime.client import AGYClient
        with tempfile.TemporaryDirectory() as root:
            class Runner:
                def __init__(self, config):
                    pass

                def run(self, prompt):
                    return SimpleNamespace(response="recovered", status="SUCCESS", returncode=0)

                def close(self):
                    pass

            client = AGYClient(workspace=root, data_dir=Path(root) / "private",
                               settings={"allow_external_tools": True}, runner_factory=Runner)
            with client._database():
                pass
            journal = client.data_dir / "jobs.sqlite3-journal"
            journal.write_bytes(b"")
            raw_release = self._delete_pending(journal)
            done = [False]

            def release_once():
                if not done[0]:
                    done[0] = True
                    raw_release()

            timer = threading.Timer(0.12, release_once)
            timer.start()
            try:
                response = client.chat.completions.create(
                    messages=[{"role": "user", "content": "Task"}],
                    extra_body={"hea_job": "c3" * 16, "hea_session": "owner"},
                )
            finally:
                timer.cancel()
                timer.join(2)
                release_once()
            self.assertEqual(response.choices[0].message.content, "recovered")
            self.assertPrivate(client.data_dir / "jobs.sqlite3")

    def test_persistent_delete_pending_sidecar_fails_closed_within_budget(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with client._database():
                pass
            journal = client.data_dir / "jobs.sqlite3-journal"
            journal.write_bytes(b"")
            release = self._delete_pending(journal)
            try:
                with mock.patch.object(module, "_SQLITE_DELETE_PENDING_BUDGET", 0.5), \
                        mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                    with self.assertRaisesRegex(module.ClientError, "delete-pending"):
                        with client._database():
                            pass
                connect.assert_not_called()
            finally:
                release()

    def test_sidecar_inspection_oserror_fails_closed_before_sqlite_opens(self):
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            with mock.patch.object(module, "_any_sidecar_delete_pending", side_effect=OSError("ntdll failure")), \
                    mock.patch.object(module.sqlite3, "connect", side_effect=AssertionError("opened")) as connect:
                with self.assertRaises(module.ClientError) as caught:
                    with client._database():
                        pass
            connect.assert_not_called()
            self.assertIsNone(caught.exception.__cause__)

    def test_transient_sqlite_operational_error_retries_and_recovers(self):
        import sqlite3
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            real_connect = module.sqlite3.connect
            connect_calls = []

            def flaky_connect(*args, **kwargs):
                connect_calls.append(args[0])
                if len(connect_calls) < 3:
                    raise sqlite3.OperationalError("disk I/O error")
                return real_connect(*args, **kwargs)

            with mock.patch.object(module.sqlite3, "connect", flaky_connect):
                with client._database() as db:
                    db.execute("INSERT INTO jobs(token,session,state,response) VALUES(?,?,?,?)", ("a" * 32, "owner", "completed", "ok"))
            self.assertEqual(len(connect_calls), 3)

            fn_calls = []

            def flaky_fn(db):
                fn_calls.append(True)
                if len(fn_calls) == 1:
                    raise sqlite3.OperationalError("unable to open database file")
                return db.execute("SELECT response FROM jobs WHERE token=?", ("a" * 32,)).fetchone()[0]

            self.assertEqual(client._run_db(flaky_fn), "ok")
            self.assertEqual(len(fn_calls), 2)

    def test_nontransient_sqlite_operational_error_fails_fast(self):
        import sqlite3
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            client = self._client(root)
            connect_calls = []

            def broken_connect(*args, **kwargs):
                connect_calls.append(True)
                raise sqlite3.OperationalError("database disk image is malformed")

            with mock.patch.object(module.sqlite3, "connect", broken_connect):
                with self.assertRaisesRegex(sqlite3.OperationalError, "malformed"):
                    with client._database():
                        pass
            self.assertEqual(len(connect_calls), 1)

            fn_calls = []

            def broken_fn(db):
                fn_calls.append(True)
                raise sqlite3.OperationalError("no such table: missing")

            with self.assertRaisesRegex(sqlite3.OperationalError, "no such table"):
                client._run_db(broken_fn)
            self.assertEqual(len(fn_calls), 1)

    def test_run_db_shares_deadline_and_inspects_resolved_db_path(self):
        import _winapi
        import sqlite3
        from unittest import mock
        from hea_runtime import client as module
        with tempfile.TemporaryDirectory() as root:
            real_dir = Path(root) / "real"
            real_dir.mkdir()
            link = Path(root) / "link"
            _winapi.CreateJunction(str(real_dir), str(link))
            client = self._client(root, link / "private")
            inspected_paths = []
            seen_deadlines = []
            real_database = client._database
            real_is_transient = module.AGYClient._is_transient_sqlite_error

            def tracking_database(deadline=None, resolved_path=None):
                seen_deadlines.append(deadline)
                return real_database(deadline=deadline, resolved_path=resolved_path)

            def tracking_transient(exc, path):
                inspected_paths.append(Path(path))
                return real_is_transient(exc, path)

            def always_transient(db):
                raise sqlite3.OperationalError("disk I/O error")

            with mock.patch.object(module, "_SQLITE_DELETE_PENDING_BUDGET", 0.5), \
                    mock.patch.object(client, "_database", tracking_database), \
                    mock.patch.object(module.AGYClient, "_is_transient_sqlite_error", staticmethod(tracking_transient)):
                with self.assertRaises(sqlite3.OperationalError):
                    client._run_db(always_transient)
            self.assertGreaterEqual(len(seen_deadlines), 2)
            self.assertEqual(len(set(seen_deadlines)), 1)
            self.assertIsNotNone(seen_deadlines[0])
            expected_resolved = Path(os.path.realpath(real_dir, strict=True)) / "private" / "jobs.sqlite3"
            self.assertTrue(inspected_paths)
            self.assertTrue(all(p == expected_resolved for p in inspected_paths), inspected_paths)


if __name__ == "__main__":
    unittest.main()
