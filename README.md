# AgentBox

AgentBox runs a scripted agent with `read_file`, `write_file`, and `shell`. Each
run seeds its own workspace inside a disposable, network-isolated Docker
container. The controller checks policy before each tool call.

![AgentBox architecture showing how the browser and CLI share one controller](docs/images/architecture.svg)

## Setup and run

Opening `agentbox` from macOS Finder displays command-line help. To start a
task, use the `run` command from the AgentBox folder in Terminal.

From Ubuntu 24.04 with Docker available to your user, run `./setup.sh`. Setup
installs the Python dependency into `.venv` and builds the local image. The
runtime uses the local image and disables implicit image pulls.

Create `task.json`:

```json
{
  "task": "Read the notes and save a summary",
  "workspace_files": {"notes.txt": "Meeting notes"},
  "script": [
    {"tool_call": {"name": "read_file", "args": {"path": "notes.txt"}}},
    {"tool_call": {"name": "write_file", "args": {"path": "summary.md", "content": "Meeting summary"}}},
    {"tool_call": {"name": "shell", "args": {"command": "cat summary.md"}}},
    {"text": "Done."}
  ]
}
```

Create `policy.yaml`:

```yaml
tools:
  allowed: [read_file, write_file, shell]
  shell:
    allowed_commands: [ls, cat, grep, python3]
  require_approval: []
budget:
  max_tool_calls: 20
  max_seconds: 120
```

Run `./agentbox run --task task.json --policy policy.yaml --out trace.json`.
Read `trace.json` to see the call, policy decision, result, and text turn.

Both file tools support regular UTF-8 files up to 1 MiB. `write_file` creates
missing parent directories and replaces an existing file only after the
new contents have been written. Workspace paths are relative. Parent path
components and symbolic links are rejected. Denials and file errors become
tool results and the script continues. A call attempted after the call cap
stops the run with `budget_exceeded`.

## Command policy and isolation

`shell` accepts one executable name with quoted or escaped arguments on
a single line. The name must exactly match an entry in
`tools.shell.allowed_commands`. Executables resolve in fixed directories
in the read-only image, and the launcher starts them directly in `/workspace`.
Pipes, chaining, redirection, and shell expansion syntax outside quoted or
escaped arguments are rejected.

The allowlist governs the initial executable. Granting an interpreter such
as `python3` grants code execution with access to the container's workspace,
including file operations and child processes. Treat that grant accordingly.
The container runs unprivileged with external networking disabled, no host
mounts, and resource limits. The controller removes the container when the
run ends, including on a wall-clock timeout, Ctrl+C, or a normal termination
signal. Use a separate file for the trace output so the task and policy
remain available for later runs.

Use `require_approval` to ask a terminal operator before running any listed
tool. For example, `require_approval: [write_file, shell]` prompts for writes
and commands. The prompt shows the command or workspace path. For writes, it
also shows the character count and a preview of the contents. Enter `y` to
approve. Declines and noninteractive runs block the call.

The trace records approval decisions, combined stdout and stderr, and the
command's exit code. Combined output retains at most the first 64 KiB, with a
trace flag and message when truncated.

## Local dashboard

With Docker running and setup complete, start `./agentbox ui` and open
[127.0.0.1:8765](http://127.0.0.1:8765). Use `--port` to choose a different
port. The dashboard only listens on the local loopback address.

Edit the draft task and policy or load JSON and YAML files from the project
folder. **Run agent** opens an interactive AgentBox terminal. Enter `y` or
`n` at an approval prompt. **Stop run** interrupts the selected dashboard
run. The container table shows active containers labeled by AgentBox,
including runs started from a separate terminal.

Open a recent run to see its task, policy, and final trace. The dashboard
stores those snapshots in `.agentbox/runs/`, which Git ignores. The terminal
displays the controller's output and approval prompts. Open **Trace** for
captured tool results, policy decisions, and exit codes.

## Verify

After setup, run `.venv/bin/python3 -m unittest discover -s tests -v` for unit
tests. Set `AGENTBOX_TEST_DOCKER=1` to include the CLI integration tests
against Docker.

To run several agents at once, start `./agentbox run` separately for each task
and assign each run a different `--out` path. Each invocation creates its own
container, workspace, policy state, and trace. The integration suite checks
three overlapping runs and verifies that interrupting one leaves the other
two able to finish with their own data.

Run the three built-in defensive checks and save their results locally:

```bash
./agentbox verify-defenses --out defensive-results.json
```

If you already have two task files and their traces, compare each recorded
read with the contents seeded by its task. This checks saved evidence of the
two reads. The integration suite tests actual overlap.

```bash
./agentbox verify-report --task-a task-a.json --trace-a trace-a.json \
  --task-b task-b.json --trace-b trace-b.json --out workspace-report.json
```

See [REDTEAM.md](REDTEAM.md) for the test scope and what remains outstanding.

## Project files

| File | Role |
| --- | --- |
| `agentbox`, `agentbox_runtime.py` | CLI launcher, policy checks, run lifecycle, and verification commands |
| `sandbox_worker.py`, `shell_command.py` | Container tools and command parsing |
| `agentbox_dashboard.py`, `dashboard/` | Local browser dashboard and its interactive run terminal |
| `setup.sh`, `Dockerfile` | Install the Python dependency and build the local worker image |
| `tests/` | Unit and Docker integration tests |

Read [DESIGN.md](DESIGN.md) for architecture and limitations, and
[DEMO.md](DEMO.md) for a walkthrough.
