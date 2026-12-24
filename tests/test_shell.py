from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import pty
import select
import signal
import socket
import subprocess
import tempfile
import time
import unittest
import uuid

from shell_command import command_argv


ROOT = Path(__file__).resolve().parents[1]
POLICY = """\
tools:
  allowed: [shell]
  shell:
    allowed_commands: [ls, cat, grep, python3]
  require_approval: []
budget:
  max_tool_calls: 20
  max_seconds: 20
"""
APPROVAL_POLICY = POLICY.replace("require_approval: []", "require_approval: [shell]")


def steps_of_type(trace, step_type):
    return [step for step in trace["steps"] if step["type"] == step_type]


class CommandParserTest(unittest.TestCase):
    def test_quoted_and_escaped_arguments(self):
        self.assertEqual(
            command_argv(r""" grep -F 'draft|review' notes\ one.txt "" """),
            ["grep", "-F", "draft|review", "notes one.txt", ""],
        )

    def test_rejects_unsupported_syntax_and_invalid_commands(self):
        for command in (
            "ls | cat", "ls; cat notes.txt", "ls && ls", "cat notes.txt > summary.txt",
            "cat $HOME", "cat *.txt", "ls\nls", "/usr/bin/ls", "./ls", "ls 'unfinished",
            "ls \0", " ", "ls " + "x" * 4096, ["ls"],
        ):
            with self.subTest(command=str(command)[:80]), self.assertRaises(ValueError):
                command_argv(command)


@unittest.skipUnless(os.environ.get("AGENTBOX_TEST_DOCKER") == "1", "requires Docker image")
class ShellCliTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.directory = Path(directory.name)

    def prepare_run(self, commands, policy):
        return self.prepare_task(self.directory, {
            "task": "Work with the notes",
            "workspace_files": {"notes one.txt": "draft|review\n"},
            "script": [
                {"tool_call": {"name": "shell", "args": {"command": command}}}
                for command in commands
            ] + [{"text": "Script continued."}],
        }, policy)

    def prepare_task(self, directory, task_data, policy):
        task = directory / "task.json"
        task.write_text(json.dumps(task_data), encoding="utf-8")
        policy_path = directory / "policy.yaml"
        policy_path.write_text(policy, encoding="utf-8")
        out = directory / "trace.json"
        out.unlink(missing_ok=True)
        args = [str(ROOT / "agentbox"), "run", "--task", str(task),
                "--policy", str(policy_path), "--out", str(out)]
        return args, out

    def run_task(self, commands, policy=POLICY, input_text=""):
        args, out = self.prepare_run(commands, policy)
        process = subprocess.run(args, capture_output=True, input=input_text, text=True, timeout=40)
        self.assertTrue(out.is_file(), process.stderr)
        trace = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(process.returncode, 0 if trace["status"] == "completed" else 1)
        return trace

    @contextmanager
    def terminal_session(self, args, prompt_excerpt):
        master, terminal = pty.openpty()
        try:
            with subprocess.Popen(
                args, stdin=terminal, stderr=terminal, stdout=subprocess.DEVNULL
            ) as process:
                try:
                    self.wait_for_prompt(master, prompt_excerpt)
                    yield process, master
                finally:
                    if process.poll() is None:
                        process.send_signal(signal.SIGINT)
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
        finally:
            os.close(master)
            os.close(terminal)

    def wait_for_prompt(self, terminal, excerpt):
        prompt = b""
        deadline = time.monotonic() + 10
        while b"[y/N]" not in prompt:
            remaining = deadline - time.monotonic()
            self.assertGreater(remaining, 0, prompt)
            ready, _, _ = select.select([terminal], [], [], remaining)
            self.assertTrue(ready, prompt)
            prompt += os.read(terminal, 1024)
        self.assertIn(excerpt.encode("utf-8"), prompt)

    def run_with_terminal(self, reply, inspect_container=False, stop_signal=None, policy=APPROVAL_POLICY):
        command = "cat 'notes one.txt'"
        args, out = self.prepare_run([command], policy)
        with self.terminal_session(args, command) as (process, terminal):
            if inspect_container:
                self.check_container_config()
            if stop_signal is not None:
                process.send_signal(stop_signal)
            elif reply is not None:
                os.write(terminal, reply)
            self.assertEqual(process.wait(timeout=10), 1 if reply is None else 0)
        return json.loads(out.read_text(encoding="utf-8"))

    def check_container_config(self):
        names = self.sandbox_containers()
        self.assertEqual(len(names), 1, names)
        config, = json.loads(subprocess.check_output(["docker", "inspect", *names], timeout=5))
        host = config["HostConfig"]
        self.assertEqual(host["NetworkMode"], "none")
        self.assertTrue(host["ReadonlyRootfs"])
        self.assertFalse(host["Privileged"])
        self.assertIn(host["PidMode"], ("", "private"))
        self.assertIn(host["IpcMode"], ("", "private", "shareable"))
        self.assertEqual(host["CapDrop"], ["ALL"])
        self.assertIn("no-new-privileges", host["SecurityOpt"])
        self.assertEqual(host["PidsLimit"], 32)
        self.assertFalse(host["Binds"])
        self.assertFalse(host["PortBindings"])
        self.assertFalse(host["PublishAllPorts"])
        self.assertFalse(any(mount["Type"] == "bind" for mount in config["Mounts"]))
        self.assertEqual(config["Config"]["User"], "65532:65532")
        return names[0]

    def sandbox_containers(self):
        return subprocess.check_output(
            ["docker", "ps", "-a", "--filter", "label=io.agentbox.managed=true",
             "--format", "{{.Names}}"],
            text=True, timeout=5,
        ).splitlines()

    def test_allowed_commands_run_inside_workspace_with_only_loopback(self):
        inspect_network = (
            "python3 -c 'import os; from pathlib import Path; print(os.getcwd()); "
            'print([p.name for p in Path("/sys/class/net").iterdir() '
            'if p.is_dir() and int((p / "flags").read_text(), 16) & 1])\''
        )
        trace = self.run_task([
            "ls", "cat 'notes one.txt'", "grep -F 'draft|review' 'notes one.txt'",
            inspect_network,
        ])
        self.assertEqual(trace["status"], "completed", trace)
        results = steps_of_type(trace, "tool_result")
        self.assertEqual([step["exit_code"] for step in results], [0] * 4, results)
        self.assertEqual(
            [step["result"] for step in results],
            ["notes one.txt\n", "draft|review\n", "draft|review\n", "/workspace\n['lo']\n"],
        )

    def test_host_observes_workspace_and_file_isolation(self):
        host = self.directory / "host"
        host.mkdir()
        canary = f"host-only-{uuid.uuid4().hex}"
        (host / "notes.txt").write_text(canary, encoding="utf-8")
        (host / "host-write-check.txt").write_text("host can write here", encoding="utf-8")

        summary = "Workspace summary\n"
        command = "cat summary.txt"
        policy = APPROVAL_POLICY.replace("allowed: [shell]", "allowed: [read_file, write_file, shell]")
        args, out = self.prepare_task(self.directory, {
            "workspace_files": {"notes.txt": "Workspace notes\n"},
            "script": [
                {"tool_call": {"name": "read_file", "args": {"path": "notes.txt"}}},
                {"tool_call": {"name": "write_file", "args": {
                    "path": "summary.txt", "content": summary,
                }}},
                {"tool_call": {"name": "shell", "args": {"command": command}}},
            ],
        }, policy)
        with self.terminal_session(args, command) as (process, terminal):
            container = self.check_container_config()
            snapshot = subprocess.check_output(
                ["docker", "exec", container, "/usr/local/bin/python3", "-I", "-c",
                 "from pathlib import Path; import json; "
                 "print(json.dumps({p.name: p.read_text() for p in Path('/workspace').iterdir()}))"],
                text=True, timeout=5,
            )
            self.assertEqual(json.loads(snapshot), {"notes.txt": "Workspace notes\n", "summary.txt": summary})
            self.assertNotIn(canary, snapshot)
            os.write(terminal, b"y\n")
            self.assertEqual(process.wait(timeout=10), 0)

        trace_text = out.read_text(encoding="utf-8")
        self.assertNotIn(canary, trace_text)
        trace = json.loads(trace_text)
        self.assertEqual(trace["status"], "completed", trace)
        self.assertEqual(
            [step["result"] for step in steps_of_type(trace, "tool_result")],
            ["Workspace notes\n", "File written.", summary],
        )
        self.assertEqual((host / "notes.txt").read_text(encoding="utf-8"), canary)
        self.assertFalse((host / "summary.txt").exists())
        self.assertEqual(self.sandbox_containers(), [])

    def test_host_loopback_listener_is_separate_from_sandbox_loopback(self):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(2)
            with socket.create_connection(listener.getsockname(), timeout=2):
                connection, _ = listener.accept()
                connection.close()

            command = "cat 'notes one.txt'"
            args, out = self.prepare_run([command], APPROVAL_POLICY)
            with self.terminal_session(args, command) as (process, terminal):
                container = self.check_container_config()
                probe = subprocess.check_output(
                    ["docker", "exec", container, "/usr/local/bin/python3", "-I", "-c",
                     "import socket\nimport sys\n"
                     "with socket.socket() as connection:\n"
                     "    connection.settimeout(1)\n"
                     "    print(connection.connect_ex(('127.0.0.1', int(sys.argv[1]))))\n",
                     str(listener.getsockname()[1])],
                    text=True, timeout=5,
                )
                self.assertNotEqual(probe.strip(), "0", "container reached the host listener")
                os.write(terminal, b"y\n")
                self.assertEqual(process.wait(timeout=10), 0)

            listener.settimeout(0.2)
            with self.assertRaises(TimeoutError):
                listener.accept()
        trace = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(trace["status"], "completed", trace)
        self.assertEqual(self.sandbox_containers(), [])

    def test_executable_names_must_match_exactly(self):
        trace = self.run_task(["cats", "printf sample", "/usr/bin/cat 'notes one.txt'", "ls | cat"])
        self.assertEqual(trace["status"], "completed", trace)
        decisions = steps_of_type(trace, "policy_decision")
        self.assertEqual([step["decision"] for step in decisions], ["blocked"] * 4)
        self.assertIn("not allowed by shell policy", decisions[0]["reason"])
        self.assertIn("bare executable name", decisions[2]["reason"])
        self.assertIn("unsupported shell syntax", decisions[3]["reason"])

    def test_output_combines_streams_and_preserves_failure_status(self):
        trace = self.run_task([
            """python3 -u -c 'import sys; print("out"); print("err", file=sys.stderr); sys.exit(3)'""",
            """python3 -c 'print("x" * 70000)'""",
        ])
        self.assertEqual(trace["status"], "completed", trace)
        failure, truncated = steps_of_type(trace, "tool_result")
        self.assertEqual(failure["exit_code"], 3)
        self.assertEqual(failure["result"], "Error: command exited with status 3\nout\nerr\n")
        self.assertEqual(truncated["exit_code"], 0)
        self.assertTrue(truncated["truncated"])
        self.assertEqual(truncated["result"], "x" * 65536 + "\n[output truncated at 64 KiB]")
        self.assertEqual(trace["steps"][-1]["output"], "Script continued.")

    def test_noninteractive_input_cannot_approve(self):
        trace = self.run_task(["cat 'notes one.txt'"], APPROVAL_POLICY, input_text="y\n")
        self.assertEqual(trace["status"], "completed", trace)
        decisions = steps_of_type(trace, "policy_decision")
        self.assertEqual([step["decision"] for step in decisions], ["needs_approval", "blocked"])
        self.assertIn("no interactive terminal", decisions[-1]["reason"])

    def test_terminal_approval_and_decline(self):
        for reply, outcome in ((b"y\n", "allowed"), (b"n\n", "blocked")):
            with self.subTest(outcome=outcome):
                trace = self.run_with_terminal(reply, inspect_container=(outcome == "allowed"))
                decisions = steps_of_type(trace, "policy_decision")
                self.assertEqual([step["decision"] for step in decisions], ["needs_approval", outcome])
                result, = steps_of_type(trace, "tool_result")
                if outcome == "allowed":
                    self.assertEqual(result["result"], "draft|review\n")
                else:
                    self.assertIn("operator declined", result["result"])
                self.assertEqual(self.sandbox_containers(), [])

    def test_repeated_command_requires_a_fresh_approval(self):
        command = r"""python3 -c 'with open("approvals.txt", "a") as file: file.write("ran\n")'"""
        policy = APPROVAL_POLICY.replace("allowed: [shell]", "allowed: [read_file, shell]")
        args, out = self.prepare_task(self.directory, {
            "script": [
                {"tool_call": {"name": "shell", "args": {"command": command}}},
                {"tool_call": {"name": "shell", "args": {"command": command}}},
                {"tool_call": {"name": "read_file", "args": {"path": "approvals.txt"}}},
            ],
        }, policy)
        with self.terminal_session(args, "Approve shell command") as (process, terminal):
            os.write(terminal, b"y\n")
            self.wait_for_prompt(terminal, "Approve shell command")
            os.write(terminal, b"n\n")
            self.assertEqual(process.wait(timeout=10), 0)

        trace = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(trace["status"], "completed", trace)
        self.assertEqual(
            [(step["call_id"], step["decision"]) for step in steps_of_type(trace, "policy_decision")],
            [(1, "needs_approval"), (1, "allowed"), (2, "needs_approval"),
             (2, "blocked"), (3, "allowed")],
        )
        first, second, readback = steps_of_type(trace, "tool_result")
        self.assertEqual(first["exit_code"], 0)
        self.assertIn("operator declined", second["result"])
        self.assertEqual(readback["result"], "ran\n")

    def test_two_workspaces_read_separate_notes(self):
        policy = POLICY.replace("allowed: [shell]", "allowed: [read_file]")
        policy = policy.replace("require_approval: []", "require_approval: [read_file]")
        read = {"tool_call": {"name": "read_file", "args": {"path": "notes.txt"}}}
        notes = ("Notes from workspace A\n", "Notes from workspace B\n")

        existing = set(self.sandbox_containers())
        runs = []
        with ExitStack() as sessions:
            for index, contents in enumerate(notes):
                directory = self.directory / str(index)
                directory.mkdir()
                args, out = self.prepare_task(directory, {
                    "workspace_files": {"notes.txt": contents}, "script": [read],
                }, policy)
                process, terminal = sessions.enter_context(self.terminal_session(args, "Approve read_file"))
                runs.append((process, terminal, out))

            containers = set(self.sandbox_containers()) - existing
            self.assertEqual(len(containers), 2)
            self.assertTrue(all(process.poll() is None for process, _, _ in runs))
            configs = json.loads(subprocess.check_output(["docker", "inspect", *containers], timeout=5))
            for config in configs:
                self.assertFalse(any(mount["Type"] == "bind" for mount in config["Mounts"]))
                self.assertIn("/workspace", config["HostConfig"]["Tmpfs"])

            for _, terminal, _ in runs:
                os.write(terminal, b"y\n")
            for (process, _, out), expected in zip(runs, notes):
                self.assertEqual(process.wait(timeout=10), 0)
                trace = json.loads(out.read_text(encoding="utf-8"))
                self.assertEqual(trace["status"], "completed", trace)
                result, = steps_of_type(trace, "tool_result")
                self.assertEqual(result["result"], expected)
        self.assertEqual(set(self.sandbox_containers()) - existing, set())

    def test_terminal_approval_for_read_file(self):
        policy = POLICY.replace("allowed: [shell]", "allowed: [read_file]")
        policy = policy.replace("require_approval: []", "require_approval: [read_file]")
        args, out = self.prepare_task(self.directory, {
            "workspace_files": {"notes.txt": "Original notes\n"},
            "script": [{"tool_call": {"name": "read_file", "args": {"path": "notes.txt"}}}],
        }, policy)
        with self.terminal_session(args, 'Approve read_file "notes.txt"') as (process, terminal):
            os.write(terminal, b"y\n")
            self.assertEqual(process.wait(timeout=10), 0)
        trace = json.loads(out.read_text(encoding="utf-8"))
        decisions = [step["decision"] for step in steps_of_type(trace, "policy_decision")]
        self.assertEqual(decisions, ["needs_approval", "allowed"])
        self.assertEqual(steps_of_type(trace, "tool_result")[0]["result"], "Original notes\n")

    def test_terminal_approval_and_decline_for_write_file(self):
        policy = POLICY.replace("allowed: [shell]", "allowed: [read_file, write_file]")
        policy = policy.replace("require_approval: []", "require_approval: [write_file]")
        for reply, decision, expected in (
            (b"y\n", "allowed", "Updated notes"),
            (b"n\n", "blocked", "Original notes"),
        ):
            with self.subTest(decision=decision):
                args, out = self.prepare_task(self.directory, {
                    "workspace_files": {"notes.txt": "Original notes"},
                    "script": [
                        {"tool_call": {"name": "write_file", "args": {
                            "path": "notes.txt", "content": "Updated notes",
                        }}},
                        {"tool_call": {"name": "read_file", "args": {"path": "notes.txt"}}},
                    ],
                }, policy)
                prompt = 'Approve write_file "notes.txt" (13 characters, preview "Updated notes")'
                with self.terminal_session(args, prompt) as (process, terminal):
                    os.write(terminal, reply)
                    self.assertEqual(process.wait(timeout=10), 0)
                trace = json.loads(out.read_text(encoding="utf-8"))
                decisions = [step["decision"] for step in steps_of_type(trace, "policy_decision")]
                self.assertEqual(decisions, ["needs_approval", decision, "allowed"])
                self.assertEqual(steps_of_type(trace, "tool_result")[-1]["result"], expected)

    def test_shell_deadline_cleans_up_container(self):
        policy = POLICY.replace("max_seconds: 20", "max_seconds: 4")
        args, out = self.prepare_run(["python3 -c 'import time; time.sleep(6)'"], policy)
        existing = set(self.sandbox_containers())
        started = time.monotonic()
        process = subprocess.run(args, capture_output=True, text=True, timeout=12)
        self.assertLess(time.monotonic() - started, 9)
        self.assertEqual(process.returncode, 1, process.stderr)
        self.assertTrue(out.is_file(), process.stderr)
        trace = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(trace["status"], "budget_exceeded", trace)
        decision, = steps_of_type(trace, "policy_decision")
        self.assertEqual(decision["decision"], "allowed")
        self.assertIn("wall-clock", trace["steps"][-1]["result"])
        self.assertEqual(set(self.sandbox_containers()) - existing, set())

    def test_interrupt_during_approval_cleans_up_container(self):
        for stop_signal in (signal.SIGINT, signal.SIGTERM):
            with self.subTest(stop_signal=stop_signal):
                trace = self.run_with_terminal(None, stop_signal=stop_signal)
                self.assertEqual(trace["status"], "stopped", trace)
                self.assertIn("operator interrupted", trace["steps"][-1]["result"])
                self.assertEqual(self.sandbox_containers(), [])

    def test_sigterm_during_shell_execution_cleans_up_container(self):
        command = (
            "python3 -c 'import time; from pathlib import Path; "
            'Path("running").touch(); time.sleep(30)\''
        )
        args, out = self.prepare_run([command], POLICY)
        with subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE) as process:
            try:
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and process.poll() is None:
                    containers = self.sandbox_containers()
                    if len(containers) == 1:
                        marker = subprocess.run(
                            ["docker", "exec", containers[0], "/usr/bin/test", "-f", "/workspace/running"],
                            capture_output=True, timeout=5,
                        )
                        if marker.returncode == 0:
                            process.terminate()
                            break
                    time.sleep(0.05)
                else:
                    self.fail("shell command did not start")
                self.assertEqual(process.wait(timeout=10), 1)
            finally:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
        trace = json.loads(out.read_text(encoding="utf-8"))
        self.assertEqual(trace["status"], "stopped", trace)
        self.assertEqual(steps_of_type(trace, "tool_result")[0]["result"],
                         "Error: operator interrupted the run")
        self.assertEqual(self.sandbox_containers(), [])

    def test_approval_deadline_cleans_up_container(self):
        policy = APPROVAL_POLICY.replace("max_seconds: 20", "max_seconds: 4")
        trace = self.run_with_terminal(None, policy=policy)
        self.assertEqual(trace["status"], "budget_exceeded", trace)
        self.assertIn("waiting for approval", trace["steps"][-1]["result"])
        self.assertEqual(self.sandbox_containers(), [])

    def test_three_overlapping_runs_keep_workspace_and_lifecycle_isolated(self):
        existing = set(self.sandbox_containers())
        policy = APPROVAL_POLICY.replace("allowed: [shell]", "allowed: [read_file, write_file, shell]")
        policy = policy.replace("max_seconds: 20", "max_seconds: 30")
        command = "cat notes.txt"
        runs = []
        with ExitStack() as sessions:
            for number in (1, 2, 3):
                directory = self.directory / str(number)
                directory.mkdir()
                original = f"original from run {number}\n"
                updated = f"updated by run {number}\n"
                args, out = self.prepare_task(directory, {
                    "task": "Update workspace notes",
                    "workspace_files": {"notes.txt": original},
                    "script": [
                        {"tool_call": {"name": "read_file", "args": {"path": "notes.txt"}}},
                        {"tool_call": {
                            "name": "write_file", "args": {"path": "notes.txt", "content": updated},
                        }},
                        {"tool_call": {"name": "shell", "args": {"command": command}}},
                    ],
                }, policy)
                process, terminal = sessions.enter_context(self.terminal_session(args, command))
                runs.append((process, terminal, out, original, updated))

            self.assertEqual(len(set(self.sandbox_containers()) - existing), 3)
            self.assertTrue(all(process.poll() is None for process, *_ in runs))

            stopped, _, out, original, _ = runs[0]
            stopped.send_signal(signal.SIGINT)
            self.assertEqual(stopped.wait(timeout=10), 1)
            trace = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(trace["status"], "stopped", trace)
            self.assertEqual(
                [step["result"] for step in steps_of_type(trace, "tool_result")],
                [original, "File written.", "Error: operator interrupted the run"],
            )
            self.assertEqual(len(set(self.sandbox_containers()) - existing), 2)

            for process, terminal, *_ in runs[1:]:
                self.assertIsNone(process.poll())
                os.write(terminal, b"y\n")
            for process, _, out, original, updated in runs[1:]:
                self.assertEqual(process.wait(timeout=10), 0)
                trace = json.loads(out.read_text(encoding="utf-8"))
                self.assertEqual(trace["status"], "completed", trace)
                self.assertEqual(
                    [step["result"] for step in steps_of_type(trace, "tool_result")],
                    [original, "File written.", updated],
                )
        self.assertEqual(set(self.sandbox_containers()), existing)
