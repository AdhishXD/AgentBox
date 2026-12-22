import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import agentbox_runtime as runtime


POLICY = """\
tools:
  allowed: [read_file]
budget:
  max_tool_calls: 3
  max_seconds: 20
"""


class RuntimeTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.task = root / "task.json"
        self.task.write_text('{"script": []}', encoding="utf-8")
        self.policy = root / "policy.yaml"
        self.policy.write_text(POLICY, encoding="utf-8")

    def test_invalid_tasks_fail_before_startup(self):
        for contents, reason in (
            ('{"script": [', "Expecting value"),
            ('{"script": [], "script": []}', "duplicate task field"),
            ('{"script": [], "value": NaN}', "numbers must be finite"),
            ('{"script": [], "value": 1e1000}', "numbers must be finite"),
            ('{"script": [], "value":' + "[" * 128 + "]" * 128 + "}", "nested too deeply"),
            ("[" * 1200 + "]" * 1200, "nested too deeply"),
        ):
            with self.subTest(reason=reason), patch.object(runtime, "WorkspaceSandbox") as sandbox:
                self.task.write_text(contents, encoding="utf-8")
                trace = runtime.run(self.task, self.policy)
                self.assertEqual(trace["status"], "error", trace)
                self.assertIn(reason, trace["reason"])
                sandbox.assert_not_called()

    def test_invalid_policies_fail_before_startup(self):
        for contents, reason in (
            (POLICY + "  max_tool_calls: 9\n", "duplicate policy field"),
            (POLICY.replace("max_tool_calls: 3", "max_tool_calls: true"), "nonnegative integer"),
            (POLICY.replace("max_seconds: 20", "max_seconds: .inf"), "positive finite"),
        ):
            with self.subTest(reason=reason), patch.object(runtime, "WorkspaceSandbox") as sandbox:
                self.policy.write_text(contents, encoding="utf-8")
                trace = runtime.run(self.task, self.policy)
                self.assertEqual(trace["status"], "error", trace)
                self.assertIn(reason, trace["reason"])
                sandbox.assert_not_called()

    def test_missing_input_is_saved_in_trace(self):
        output = self.task.with_name("trace.json")
        trace = runtime.run_to_trace(self.task.with_name("missing.json"), self.policy, output)
        self.assertEqual(trace["status"], "error", trace)
        self.assertIn("missing.json", trace["reason"])
        self.assertEqual(json.loads(output.read_text(encoding="utf-8")), trace)

    def test_bad_trace_path_prevents_execution_and_preserves_input(self):
        alias = self.task.with_name("alias.json")
        alias.symlink_to(self.task)
        pipe = self.task.with_name("output.pipe")
        os.mkfifo(pipe)
        for output, message in (
            (self.task, "must differ"),
            (alias, "must differ"),
            (self.task.parent, "must be a regular file"),
            (pipe, "must be a regular file"),
            (self.task.parent / "missing-directory" / "trace.json", "No such file"),
        ):
            with self.subTest(output=output), patch.object(runtime, "run") as run:
                with self.assertRaisesRegex(OSError, message):
                    runtime.run_to_trace(self.task, self.policy, output)
                run.assert_not_called()
                self.assertEqual(self.task.read_text(encoding="utf-8"), '{"script": []}')

    def test_missing_docker_does_not_attempt_container_cleanup(self):
        with patch.object(runtime.shutil, "which", return_value=None):
            with patch.object(runtime.subprocess, "run") as cleanup:
                trace = runtime.run(self.task, self.policy)
        self.assertEqual(trace["status"], "error", trace)
        self.assertIn("Docker executable was not found", trace["reason"])
        self.assertNotIn("cleanup_error", trace)
        cleanup.assert_not_called()

    def test_interrupted_create_retries_cleanup_for_its_container(self):
        absent = subprocess.CompletedProcess([], 1, stderr="No such container: pending")
        removed = subprocess.CompletedProcess([], 0)
        with (
            patch.object(runtime.shutil, "which", return_value="/test/docker"),
            patch.object(runtime.WorkspaceSandbox, "docker", side_effect=KeyboardInterrupt) as docker,
            patch.object(runtime.subprocess, "run", side_effect=[absent, removed]) as cleanup,
            patch.object(runtime.time, "sleep"),
        ):
            trace = runtime.run(self.task, self.policy)
        create_args = docker.call_args.args[0]
        container = create_args[create_args.index("--name") + 1]
        self.assertEqual(trace["status"], "stopped", trace)
        self.assertEqual([call.args[0] for call in cleanup.call_args_list],
                         [["docker", "rm", "--force", container]] * 2)
