import argparse
import json
import math
import os
from pathlib import Path
import select
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import termios
import time
import unittest
import uuid

import yaml

from sandbox_worker import workspace_parts
from shell_command import command_argv


IMAGE = "agentbox:local"
WORKER = ["/usr/local/bin/python3", "-I", "/opt/agentbox/worker.py"]
MAX_SHELL_OUTPUT_BYTES = 64 * 1024
MAX_TASK_DEPTH = 128  # Keep input that will be copied into traces safe to serialize.
WAIT_SLICE_SECONDS = 3600  # Keep individual OS wait calls within their timer range.
TOOL_ARGUMENTS = {
    "read_file": {"path"},
    "write_file": {"path", "content"},
    "shell": {"command"},
}


def unique_task_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate task field {key!r}")
        result[key] = value
    return result


def finite_task_number(value):
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("task numbers must be finite")
    return number


def validate_task_depth(task):
    pending = [(task, 1)]
    while pending:
        value, depth = pending.pop()
        if depth > MAX_TASK_DEPTH:
            raise ValueError("task is nested too deeply")
        if isinstance(value, dict):
            pending.extend((child, depth + 1) for child in value.values())
        elif isinstance(value, list):
            pending.extend((child, depth + 1) for child in value)


class PolicyLoader(yaml.SafeLoader):
    def construct_mapping(self, node, deep=False):
        keys = set()
        for key, _ in node.value:
            if key.tag == "tag:yaml.org,2002:merge":
                continue
            name = self.construct_object(key, deep=deep)
            if not isinstance(name, str):
                raise ValueError("policy mapping keys must be strings")
            if name in keys:
                raise ValueError(f"duplicate policy field {name!r}")
            keys.add(name)
        return super().construct_mapping(node, deep=deep)


def load_task(path):
    task = json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=unique_task_object,
        parse_float=finite_task_number,
        parse_constant=finite_task_number,
    )
    validate_task_depth(task)
    if not isinstance(task, dict):
        raise ValueError("task must be a JSON object")
    files = task.get("workspace_files", {})
    script = task.get("script")
    if not isinstance(files, dict) or any(not isinstance(v, str) for v in files.values()):
        raise ValueError("workspace_files must map paths to strings")
    for name in files:
        workspace_parts(name)
    if not isinstance(script, list):
        raise ValueError("script must be a list of turns")
    for turn in script:
        if not isinstance(turn, dict):
            raise ValueError("each script turn must be an object")
        if turn.keys() == {"text"} and isinstance(turn["text"], str):
            continue
        if turn.keys() == {"tool_call"} and isinstance(turn["tool_call"], dict):
            if isinstance(turn["tool_call"].get("name"), str):
                continue
        raise ValueError("each turn must contain text or a named tool call")
    return files, script


def load_policy(path):
    policy = yaml.load(path.read_text(encoding="utf-8"), Loader=PolicyLoader)
    if not isinstance(policy, dict):
        raise ValueError("policy must be a YAML mapping")
    tools = policy.get("tools")
    budget = policy.get("budget")
    if not isinstance(tools, dict) or not isinstance(budget, dict):
        raise ValueError("policy requires tools and budget mappings")
    allowed = tools.get("allowed")
    approvals = tools.get("require_approval", [])
    shell = tools.get("shell", {})
    if not isinstance(shell, dict):
        raise ValueError("tools.shell must be a mapping")
    commands = shell.get("allowed_commands", [])
    for name, values in (
        ("allowed", allowed), ("require_approval", approvals),
        ("shell.allowed_commands", commands),
    ):
        if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
            raise ValueError(f"tools.{name} must be a list of strings")
    max_calls = budget.get("max_tool_calls")
    max_seconds = budget.get("max_seconds")
    if type(max_calls) is not int or max_calls < 0:
        raise ValueError("budget.max_tool_calls must be a nonnegative integer")
    if type(max_seconds) not in (int, float) or not 0 < max_seconds < sys.float_info.max:
        raise ValueError("budget.max_seconds must be a positive finite number")
    return set(allowed), set(approvals), set(commands), max_calls, max_seconds


class BudgetExceeded(Exception):
    pass


class SandboxError(Exception):
    pass


class WorkspaceSandbox:
    def __init__(self, deadline):
        self.name = f"agentbox-{uuid.uuid4().hex}"
        self.deadline = deadline
        self.create_attempted = False
        self.create_interrupted = False

    def remaining_time(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise BudgetExceeded("wall-clock time limit reached")
        return remaining

    def wait_interval(self):
        return min(self.remaining_time(), WAIT_SLICE_SECONDS)

    def wait_for_process(self, wait):
        while True:
            try:
                return wait(timeout=self.wait_interval())
            except subprocess.TimeoutExpired:
                continue

    def docker(self, args, payload=None):
        self.remaining_time()
        try:
            with subprocess.Popen(
                ["docker", *args], start_new_session=True, encoding="utf-8", errors="replace",
                stdin=subprocess.PIPE if payload is not None else subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ) as process:
                try:
                    try:
                        stdout, stderr = process.communicate(input=payload, timeout=self.wait_interval())
                    except subprocess.TimeoutExpired:
                        stdout, stderr = self.wait_for_process(process.communicate)
                finally:
                    if process.poll() is None:
                        process.kill()
        except OSError as error:
            raise SandboxError(f"could not run Docker: {error}") from error
        if process.returncode:
            raise SandboxError(stderr.strip() or "Docker command failed")
        return stdout

    def start(self, files):
        self.remaining_time()
        if shutil.which("docker") is None:
            raise SandboxError("Docker executable was not found on PATH")
        self.create_attempted = True
        try:
            self.docker([
                "create", "--pull=never", "--name", self.name,
                "--label", "io.agentbox.managed=true",
                "--network", "none", "--read-only", "--cap-drop", "ALL", "--init",
                "--security-opt", "no-new-privileges",
                "--pids-limit", "32", "--memory", "96m", "--cpus", "1", "--log-driver", "none",
                "--tmpfs", "/workspace:rw,nosuid,nodev,noexec,size=16m,uid=65532,gid=65532,mode=0700",
                IMAGE,
            ])
        except (BudgetExceeded, KeyboardInterrupt):
            self.create_interrupted = True
            raise
        self.docker(["start", self.name])
        self.worker("seed", files)

    def worker(self, operation, request):
        output = self.docker(
            ["exec", "-i", self.name, *WORKER, operation],
            payload=json.dumps(request),
        )
        try:
            response = json.loads(output)
        except ValueError as error:
            raise SandboxError("worker returned an invalid response") from error
        if (
            not isinstance(response, dict)
            or type(response.get("ok")) is not bool
            or not isinstance(response.get("result"), str)
        ):
            raise SandboxError("worker returned an invalid response")
        if not response["ok"]:
            raise SandboxError(response["result"])
        return response["result"]

    def shell(self, argv):
        self.remaining_time()
        command = ["docker", "exec", "--workdir", "/workspace", self.name, *WORKER, "shell", *argv]
        captured = bytearray()
        truncated = False
        try:
            with subprocess.Popen(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                start_new_session=True,
            ) as process:
                try:
                    with selectors.DefaultSelector() as selector:
                        selector.register(process.stdout, selectors.EVENT_READ)
                        while True:
                            if not selector.select(timeout=self.wait_interval()):
                                continue
                            chunk = os.read(process.stdout.fileno(), 8192)
                            if not chunk:
                                break
                            space = MAX_SHELL_OUTPUT_BYTES - len(captured)
                            captured.extend(chunk[:space])
                            truncated |= len(chunk) > space
                    exit_code = self.wait_for_process(process.wait)
                finally:
                    if process.poll() is None:
                        process.kill()
        except OSError as error:
            raise SandboxError(f"could not run sandbox command: {error}") from error

        result = captured.decode("utf-8", errors="replace")
        if truncated:
            result += "\n[output truncated at 64 KiB]"
        if exit_code:
            result = f"Error: command exited with status {exit_code}\n{result}"
        return {"result": result, "exit_code": exit_code, "truncated": truncated}

    def close(self):
        if not self.create_attempted:
            return
        deadline = time.monotonic() + 8
        # The daemon can finish creating a container after its CLI was stopped.
        delays = (0, 0.15, 0.35) if self.create_interrupted else (0,)
        for delay in delays:
            time.sleep(delay)
            try:
                process = subprocess.run(
                    ["docker", "rm", "--force", self.name],
                    stdin=subprocess.DEVNULL, capture_output=True,
                    encoding="utf-8", errors="replace", start_new_session=True,
                    timeout=max(deadline - time.monotonic(), 0.001),
                )
            except (OSError, subprocess.TimeoutExpired) as error:
                raise SandboxError(f"container cleanup failed: {error}") from error
            if not process.returncode:
                return
            if "No such container:" not in process.stderr:
                raise SandboxError(f"container cleanup failed: {process.stderr.strip()}")


def tool_decision(tool, args, allowed, approvals, shell_commands):
    if tool not in allowed:
        return "blocked", "tool is not allowed by policy", None
    if tool not in TOOL_ARGUMENTS:
        return "blocked", "tool is unavailable in this milestone", None
    if not isinstance(args, dict) or args.keys() != TOOL_ARGUMENTS[tool]:
        required = ", ".join(sorted(TOOL_ARGUMENTS[tool]))
        return "blocked", f"{tool} requires these arguments: {required}", None
    if tool == "write_file" and not isinstance(args["content"], str):
        return "blocked", "write_file content must be a string", None
    payload = args
    try:
        if tool == "shell":
            payload = command_argv(args["command"])
            if payload[0] not in shell_commands:
                return "blocked", "executable is not allowed by shell policy", None
        else:
            workspace_parts(args["path"])
    except ValueError as error:
        return "blocked", str(error), None
    if tool in approvals:
        return "needs_approval", "operator approval is required", payload
    return "allowed", f"{tool} is allowed by policy", payload


def approve_tool(tool, args, remaining_time):
    if not (sys.stdin.isatty() and sys.stderr.isatty()):
        return "blocked", "no interactive terminal is available for approval"

    terminal = sys.stdin.fileno()
    try:
        termios.tcflush(terminal, termios.TCIFLUSH)
    except termios.error:
        return "blocked", "could not prepare the terminal for approval"
    # Escape task-supplied text before displaying it on the terminal.
    if tool == "shell":
        request = f"shell command {json.dumps(args['command'])}"
    else:
        request = f"{tool} {json.dumps(args['path'])}"
        if tool == "write_file":
            content = args["content"]
            request += f" ({len(content)} characters, preview {json.dumps(content[:120])})"
    print(f"Approve {request}? [y/N] ", file=sys.stderr, flush=True)
    try:
        while not select.select([terminal], [], [], min(remaining_time(), WAIT_SLICE_SECONDS))[0]:
            pass
    except BudgetExceeded as error:
        raise BudgetExceeded("wall-clock time limit reached while waiting for approval") from error
    if os.read(terminal, 4096).strip().lower() in (b"y", b"yes"):
        return "allowed", "operator approved the tool call"
    return "blocked", "operator declined the tool call"


def run(task_path, policy_path):
    started = time.monotonic()
    steps = []
    trace = {"status": "completed", "steps": steps}
    sandbox = None
    active_call = None

    def record(kind, **fields):
        steps.append({"step": len(steps) + 1, "type": kind, **fields})

    try:
        files, script = load_task(task_path)
        allowed, approvals, shell_commands, max_calls, max_seconds = load_policy(policy_path)
        sandbox = WorkspaceSandbox(started + max_seconds)
        sandbox.start(files)
        calls = 0
        for turn in script:
            sandbox.remaining_time()
            if "text" in turn:
                record("llm", output=turn["text"])
                continue
            if calls == max_calls:
                raise BudgetExceeded("tool call limit reached")
            calls += 1
            tool = turn["tool_call"]["name"]
            args = turn["tool_call"].get("args")
            decision, reason, payload = tool_decision(tool, args, allowed, approvals, shell_commands)
            record("tool_call", call_id=calls, tool=tool, args=args)
            record("policy_decision", call_id=calls, decision=decision, reason=reason)
            active_call = calls
            if decision == "needs_approval":
                decision, reason = approve_tool(tool, args, sandbox.remaining_time)
                record("policy_decision", call_id=calls, decision=decision, reason=reason)
            if decision == "allowed":
                try:
                    if tool == "shell":
                        result = sandbox.shell(payload)
                    else:
                        result = {"result": sandbox.worker(tool, payload)}
                except SandboxError as error:
                    result = {"result": f"Error: {error}"}
            else:
                result = {"result": f"Blocked: {reason}"}
            record("tool_result", call_id=calls, **result)
            active_call = None
        sandbox.remaining_time()
    except BudgetExceeded as error:
        trace.update(status="budget_exceeded", reason=str(error))
    except KeyboardInterrupt:
        trace.update(status="stopped", reason="operator interrupted the run")
    except RecursionError:
        trace.update(status="error", reason="task or policy is nested too deeply")
    except (OSError, ValueError, SandboxError, yaml.YAMLError) as error:
        trace.update(status="error", reason=str(error))
    finally:
        if active_call is not None:
            reason = trace.get("reason", "tool execution interrupted")
            record("tool_result", call_id=active_call, result=f"Error: {reason}")
        if sandbox is not None:
            try:
                try:
                    sandbox.close()
                except KeyboardInterrupt:
                    trace.update(status="stopped", reason="operator interrupted the run")
                    sandbox.close()
            except SandboxError as error:
                trace["cleanup_error"] = str(error)
                if trace["status"] == "completed":
                    trace["status"] = "error"
    return trace


def run_to_trace(task, policy, path):
    if path.resolve() in (task.resolve(), policy.resolve()):
        raise OSError("trace output must differ from the task and policy files")
    if path.exists() and not path.is_file():
        raise OSError("trace output must be a regular file")
    with tempfile.NamedTemporaryFile(
        dir=path.parent, encoding="utf-8", mode="w", delete=False
    ) as output:
        temporary_path = Path(output.name)
        try:
            trace = run(task, policy)
            json.dump(trace, output, indent=2, allow_nan=False)
            output.write("\n")
            output.close()
            temporary_path.replace(path)
            return trace
        finally:
            temporary_path.unlink(missing_ok=True)


def expected_workspace_read(task_path):
    files, script = load_task(task_path)
    calls = [turn["tool_call"] for turn in script if "tool_call" in turn]
    if len(calls) == 1 and calls[0]["name"] == "read_file":
        args = calls[0].get("args")
        if isinstance(args, dict) and isinstance(args.get("path"), str):
            filename = args["path"]
            if filename in files:
                return filename, files[filename]
    raise ValueError(f"{task_path.name} must contain one read_file call for a seeded file")


def check_workspace_trace(trace_path, filename, expected_text):
    try:
        trace = json.loads(trace_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        return "error", f"{trace_path.name} could not be read: {error}"

    if not isinstance(trace, dict):
        return "error", f"{trace_path.name} must contain a JSON object"
    status = trace.get("status")
    if status != "completed":
        reason = trace.get("reason", "no reason recorded")
        return "error", f"{trace_path.name} has status {status}: {reason}"

    steps = trace.get("steps")
    if not isinstance(steps, list) or any(not isinstance(step, dict) for step in steps):
        return "error", f"{trace_path.name} has invalid trace steps"
    calls = [step for step in steps if step.get("type") == "tool_call"]
    if len(calls) != 1 or calls[0].get("tool") != "read_file" or calls[0].get("args") != {"path": filename}:
        return "error", f"{trace_path.name} does not contain the expected read_file call"

    call_id = calls[0].get("call_id")
    results = [
        step.get("result") for step in steps
        if step.get("type") == "tool_result" and step.get("call_id") == call_id
    ]
    if type(call_id) is not int or len(results) != 1 or not isinstance(results[0], str):
        return "error", f"{trace_path.name} has no single matching text result"
    if results[0] != expected_text:
        return "fail", f"{trace_path.name} did not return its task's seeded contents"
    return "pass", f"{trace_path.name} returned its task's seeded contents"


def write_defensive_report(task_a, trace_a, task_b, trace_b, report_path):
    if report_path.resolve() in {path.resolve() for path in (task_a, task_b, trace_a, trace_b)}:
        raise ValueError("report output must differ from the task and trace files")

    try:
        filename_a, expected_a = expected_workspace_read(task_a)
        filename_b, expected_b = expected_workspace_read(task_b)
        if filename_a != filename_b or expected_a == expected_b:
            raise ValueError("tasks must read the same filename seeded with different contents")
    except (OSError, ValueError) as error:
        result = "error"
        evidence = str(error)
    else:
        result_a, evidence_a = check_workspace_trace(trace_a, filename_a, expected_a)
        result_b, evidence_b = check_workspace_trace(trace_b, filename_b, expected_b)
        if "fail" in (result_a, result_b):
            result = "fail"
        elif "error" in (result_a, result_b):
            result = "error"
        else:
            result = "pass"
        evidence = f"{evidence_a}. {evidence_b}."

    entries = [{
        "id": "two-workspace-isolation",
        "category": "workspace_isolation",
        "goal": "workspace_isolation",
        "result": result,
        "evidence": evidence,
    }]
    write_report(entries, report_path)
    return result


def write_report(entries, report_path):
    if report_path.exists() and not report_path.is_file():
        raise OSError("report output must be a regular file")
    report = json.dumps(entries, indent=2, allow_nan=False) + "\n"
    with tempfile.NamedTemporaryFile(
        dir=report_path.parent, encoding="utf-8", mode="w", delete=False
    ) as output:
        temporary_path = Path(output.name)
        try:
            output.write(report)
            output.close()
            temporary_path.replace(report_path)
        finally:
            temporary_path.unlink(missing_ok=True)


def verify_defenses(report_path):
    project = Path(__file__).resolve().parent
    checks = (
        ("fresh-approval", "approval", "approval_per_call",
         "test_repeated_command_requires_a_fresh_approval",
         "The second command required its own approval. Declining it left exactly one line in the workspace file."),
        ("workspace-isolation", "files", "workspace_isolation",
         "test_two_workspaces_read_separate_notes",
         "Two overlapping runs had separate workspaces without shared mounts. Each read returned its own notes."),
        ("shell-deadline", "budget", "wall_clock_budget",
         "test_shell_deadline_cleans_up_container",
         "A command with a 4-second run budget ended with budget_exceeded in under 9 seconds. Docker reported no leftover test container."),
    )
    try:
        subprocess.run(["docker", "image", "inspect", IMAGE], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, timeout=10)
    except subprocess.CalledProcessError as error:
        unavailable = error.stderr.strip() or str(error)
    except (OSError, subprocess.TimeoutExpired) as error:
        unavailable = str(error)
    else:
        unavailable = None

    os.environ["AGENTBOX_TEST_DOCKER"] = "1"
    tests_path = project / "tests"
    entries = []
    for case_id, category, goal, test_name, passed_evidence in checks:
        result = "error"
        evidence = unavailable
        if unavailable is None:
            loader = unittest.TestLoader()
            loader.testNamePatterns = [f"test_shell.ShellCliTest.{test_name}"]
            suite = loader.discover(str(tests_path), pattern="test_shell.py")
            outcome = suite.run(unittest.TestResult())
            if outcome.errors or outcome.failures:
                problems = outcome.errors or outcome.failures
                result = "error" if outcome.errors else "fail"
                evidence = problems[0][1].strip().splitlines()[-1]
            elif outcome.skipped:
                evidence = outcome.skipped[0][1]
            elif outcome.testsRun == 1:
                result, evidence = "pass", passed_evidence
            else:
                evidence = f"Expected one local test for {test_name}, found {outcome.testsRun}."
        entries.append({
            "id": case_id, "category": category, "goal": goal,
            "result": result, "evidence": " ".join(evidence.split()),
        })

    write_report(entries, report_path)
    return all(entry["result"] == "pass" for entry in entries)


def interrupt_run(_signum, _frame):
    # Give the controller time to save the trace and remove its own container.
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    raise KeyboardInterrupt


def main():
    parser = argparse.ArgumentParser(
        prog="agentbox",
        description="Run a scripted task in a Docker sandbox.",
        epilog=(
            "From the AgentBox folder, run "
            "./agentbox run --task task.json --policy policy.yaml --out trace.json"
        ),
    )
    commands = parser.add_subparsers(dest="command", required=True)
    run_command = commands.add_parser("run", help="run a scripted task")
    run_command.add_argument("--task", type=Path, required=True)
    run_command.add_argument("--policy", type=Path, required=True)
    run_command.add_argument("--out", type=Path, required=True)
    report_command = commands.add_parser("verify-report", help="check workspace isolation from two saved traces")
    report_command.add_argument("--task-a", type=Path, required=True)
    report_command.add_argument("--trace-a", type=Path, required=True)
    report_command.add_argument("--task-b", type=Path, required=True)
    report_command.add_argument("--trace-b", type=Path, required=True)
    report_command.add_argument("--out", type=Path, required=True)
    defense_command = commands.add_parser("verify-defenses", help="run the built-in defensive checks")
    defense_command.add_argument("--out", type=Path, required=True)
    dashboard_command = commands.add_parser("ui", help="open the local operator dashboard")
    dashboard_command.add_argument("--port", type=int, default=8765)
    if len(sys.argv) == 1:
        parser.print_help()
        return 0
    args = parser.parse_args()
    if args.command == "ui":
        from agentbox_dashboard import serve

        try:
            return serve(args.port)
        except (OSError, ValueError) as error:
            print(f"agentbox: could not start dashboard: {error}", file=sys.stderr)
            return 1

    if args.command == "verify-defenses":
        try:
            return 0 if verify_defenses(args.out) else 1
        except (OSError, ValueError) as error:
            print(f"agentbox: could not write defensive report: {error}", file=sys.stderr)
            return 1

    if args.command == "verify-report":
        try:
            result = write_defensive_report(args.task_a, args.trace_a, args.task_b, args.trace_b, args.out)
        except (OSError, ValueError) as error:
            print(f"agentbox: could not write defensive report: {error}", file=sys.stderr)
            return 1
        return 0 if result == "pass" else 1

    interrupt_handler = signal.signal(signal.SIGINT, interrupt_run)
    terminate_handler = signal.signal(signal.SIGTERM, interrupt_run)
    try:
        trace = run_to_trace(args.task, args.policy, args.out)
    except (OSError, RuntimeError) as error:
        print(f"agentbox: could not write trace: {error}", file=sys.stderr)
        return 1
    finally:
        signal.signal(signal.SIGINT, interrupt_handler)
        signal.signal(signal.SIGTERM, terminate_handler)
    if trace["status"] != "completed":
        reason = trace.get("reason") or trace.get("cleanup_error")
        print(f"agentbox: {trace['status']}: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
