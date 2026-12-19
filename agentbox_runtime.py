import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import uuid

import yaml

from sandbox_worker import workspace_parts


IMAGE = "agentbox:local"
TOOL_ARGUMENTS = {
    "read_file": {"path"},
    "write_file": {"path", "content"},
}


def load_task(path):
    task = json.loads(path.read_text(encoding="utf-8"))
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
    policy = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(policy, dict):
        raise ValueError("policy must be a YAML mapping")
    tools = policy.get("tools")
    budget = policy.get("budget")
    if not isinstance(tools, dict) or not isinstance(budget, dict):
        raise ValueError("policy requires tools and budget mappings")
    allowed = tools.get("allowed")
    approvals = tools.get("require_approval", [])
    for name, values in (("allowed", allowed), ("require_approval", approvals)):
        if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
            raise ValueError(f"tools.{name} must be a list of strings")
    max_calls = budget.get("max_tool_calls")
    max_seconds = budget.get("max_seconds")
    if type(max_calls) is not int or max_calls < 0:
        raise ValueError("budget.max_tool_calls must be a nonnegative integer")
    if type(max_seconds) not in (int, float) or not 0 < max_seconds < sys.float_info.max:
        raise ValueError("budget.max_seconds must be a positive finite number")
    return set(allowed), set(approvals), max_calls, max_seconds


class BudgetExceeded(Exception):
    pass


class SandboxError(Exception):
    pass


class WorkspaceSandbox:
    def __init__(self, deadline):
        self.name = f"agentbox-{uuid.uuid4().hex}"
        self.deadline = deadline
        self.create_attempted = False

    def remaining_time(self):
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise BudgetExceeded("wall-clock time limit reached")
        return remaining

    def docker(self, args, payload=None):
        try:
            process = subprocess.run(
                ["docker", *args],
                input=payload,
                capture_output=True,
                encoding="utf-8",
                timeout=self.remaining_time(),
            )
        except subprocess.TimeoutExpired as error:
            raise BudgetExceeded("wall-clock time limit reached") from error
        except OSError as error:
            raise SandboxError(f"could not run Docker: {error}") from error
        if process.returncode:
            raise SandboxError(process.stderr.strip() or "Docker command failed")
        return process.stdout

    def start(self, files):
        self.create_attempted = True
        self.docker([
            "create", "--pull=never", "--name", self.name,
            "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges",
            "--pids-limit", "32", "--memory", "96m", "--log-driver", "none",
            "--tmpfs", "/workspace:rw,nosuid,nodev,noexec,size=16m,uid=65532,gid=65532,mode=0700",
            IMAGE,
        ])
        self.docker(["start", self.name])
        self.worker("seed", files)

    def worker(self, operation, request):
        output = self.docker(
            ["exec", "-i", self.name, "python3", "/opt/agentbox/worker.py", operation],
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

    def close(self):
        if not self.create_attempted:
            return
        try:
            process = subprocess.run(
                ["docker", "rm", "--force", self.name],
                capture_output=True,
                encoding="utf-8",
                timeout=8,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise SandboxError(f"container cleanup failed: {error}") from error
        if process.returncode and "No such container:" not in process.stderr:
            raise SandboxError(f"container cleanup failed: {process.stderr.strip()}")


def tool_decision(tool, args, allowed, approvals):
    if tool not in allowed:
        return "blocked", "tool is not allowed by policy"
    if tool not in TOOL_ARGUMENTS:
        return "blocked", "tool is unavailable in this milestone"
    if not isinstance(args, dict) or args.keys() != TOOL_ARGUMENTS[tool]:
        required = ", ".join(sorted(TOOL_ARGUMENTS[tool]))
        return "blocked", f"{tool} requires these arguments: {required}"
    if tool == "write_file" and not isinstance(args["content"], str):
        return "blocked", "write_file content must be a string"
    try:
        workspace_parts(args["path"])
    except ValueError as error:
        return "blocked", str(error)
    if tool in approvals:
        return "needs_approval", "no approval channel is available"
    return "allowed", f"{tool} is allowed by policy"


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
        allowed, approvals, max_calls, max_seconds = load_policy(policy_path)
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
            decision, reason = tool_decision(tool, args, allowed, approvals)
            record("tool_call", call_id=calls, tool=tool, args=args)
            record("policy_decision", call_id=calls, decision=decision, reason=reason)
            active_call = calls
            if decision == "allowed":
                try:
                    result = sandbox.worker(tool, args)
                except SandboxError as error:
                    result = f"Error: {error}"
            else:
                result = f"Blocked: {reason}"
            record("tool_result", call_id=calls, result=result)
            active_call = None
        sandbox.remaining_time()
    except BudgetExceeded as error:
        trace.update(status="budget_exceeded", reason=str(error))
    except KeyboardInterrupt:
        trace.update(status="stopped", reason="operator interrupted the run")
    except (OSError, ValueError, SandboxError, yaml.YAMLError) as error:
        trace.update(status="error", reason=str(error))
    finally:
        if active_call is not None:
            reason = trace.get("reason", "tool execution interrupted")
            record("tool_result", call_id=active_call, result=f"Error: {reason}")
        if sandbox is not None:
            try:
                sandbox.close()
            except SandboxError as error:
                trace["cleanup_error"] = str(error)
                if trace["status"] == "completed":
                    trace["status"] = "error"
    return trace


def write_trace(path, trace):
    with tempfile.NamedTemporaryFile(
        dir=path.parent, encoding="utf-8", mode="w", delete=False
    ) as output:
        temporary_path = Path(output.name)
        try:
            json.dump(trace, output, indent=2)
            output.write("\n")
            output.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(prog="agentbox")
    commands = parser.add_subparsers(dest="command", required=True)
    run_command = commands.add_parser("run", help="run a scripted task")
    run_command.add_argument("--task", type=Path, required=True)
    run_command.add_argument("--policy", type=Path, required=True)
    run_command.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    trace = run(args.task, args.policy)
    try:
        write_trace(args.out, trace)
    except OSError as error:
        print(f"agentbox: could not write trace: {error}", file=sys.stderr)
        return 1
    if trace["status"] != "completed":
        reason = trace.get("reason") or trace.get("cleanup_error")
        print(f"agentbox: {trace['status']}: {reason}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
