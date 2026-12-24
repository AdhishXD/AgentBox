## Architecture

![AgentBox architecture showing the browser, CLI controller, Docker worker, and host-side files](docs/images/architecture.svg)

`./agentbox run` starts a Python controller on the host. It validates the
task JSON and policy YAML, prepares a trace output file, and creates a Docker
container for the run. A trusted worker seeds the starting files inside the
container. Setup installs the controller's Python dependency and builds the
worker image once. The runtime uses that local image with automatic pulls disabled.

The controller reads the task's script one turn at a time. It records text
turns and sends tool requests through the policy gate. An allowed request goes
to the worker. File requests and responses use JSON. Shell commands return
combined standard output and error with an exit code. The controller records
the decisions and the result under the same call ID. It saves
the final trace by atomically replacing the requested output file.

`./agentbox ui` serves the dashboard at `127.0.0.1:8765` by default.
`agentbox_dashboard.py` lists running containers with AgentBox's Docker label
and launches the same CLI controller through a pseudo-terminal. The browser
displays that terminal's output and sends approvals or a stop request to the
selected dashboard run. Each run saves a task snapshot, policy snapshot, and
final trace under `.agentbox/runs/<id>/`. The terminal transcript lives in
server memory. The dashboard accepts actions from its own browser origin and
is intended for the local operator.

`verify-defenses` runs three built-in regressions for per-call approval,
workspace separation, and the wall-clock deadline. `verify-report` compares
the read results in two saved traces with their respective tasks. It reports
what the traces show and cannot establish whether the runs overlapped.

Today the script advances in order regardless of the result. A future model
adapter could take the task, prior turns, and the last tool result and supply
the next text or tool request. The controller would keep the same policy checks,
sandbox, and trace format.

## Isolation

Each invocation creates a uniquely named container and a private 16 MiB
`tmpfs` workspace. It runs as an unprivileged user with a read-only root
filesystem, dropped capabilities, and limits on memory, CPU, and processes.
The controller mounts neither host directories nor the Docker socket.
`--network none` gives each container its own loopback and excludes external
networking. Temporary workspaces disappear when their containers are removed.

For file tools and workspace seeding, the worker opens each directory relative
to an already-open workspace directory and refuses to follow symlinks. Reads
are limited to regular UTF-8 files up to 1 MiB. Writes stage up to 1 MiB in a
temporary file before replacing the destination, so a failed write does not
partially overwrite an existing file. The concurrency test holds three runs
open together and checks that their files and cancellation remain independent.

## Policy enforcement

The task and its tool arguments are untrusted inputs. The operator supplies
the policy. The controller validates the allowed tool names and argument
shapes at each call. Shell requests additionally need an exact executable
match in the command allowlist. The parser accepts one executable with quoted
or escaped arguments. The worker resolves that executable in fixed image
directories and launches the argument list directly.

Every processed tool request counts, including a denial or a failed tool.
The controller stops before accepting a request beyond the call limit. A
monotonic clock measures elapsed time from the start of the run, including
Docker startup, approval waits, and execution. An approval gate displays the
request to an interactive operator. It requires an explicit yes, and declines
and noninteractive sessions block the request. A new call needs its own
approval even when its command is identical. The dashboard ties a reply to
the currently displayed prompt and rejects a stale reply. The trace
distinguishes the approval request from the operator's decision.

The controller opens a temporary output file before running tools and
rejects an output path that points at an input file. Task JSON is limited to
128 nesting levels so it can be safely copied into the trace. It attempts container
cleanup on completion, timeout, Ctrl+C, and a normal termination signal.
Shell output is capped at 64 KiB in the trace. Truncation is recorded.

## Known weaknesses

- Docker and the host kernel are trusted. Container isolation relies on that
  shared kernel. A stopped or unreachable Docker daemon can prevent cleanup,
  and a hard kill can prevent both cleanup and trace finalization.
- The allowlist covers the executable AgentBox starts. An allowed interpreter
  can run code, start subprocesses, and access files available inside the
  container. Native file-tool policy does not govern an interpreter's own file
  operations inside that container.
- Shell syntax is intentionally limited to one executable. Workflows that
  rely on pipes, redirections, or expansion need separate supported calls.
- Traces include task-supplied arguments and outputs, which can contain
  sensitive workspace data. Task parsing and trace accumulation run on the
  host and can use substantial memory with very large inputs or budgets.
- The dashboard trusts the local operator and processes on the same host.
  Its loopback address and browser-origin checks limit remote browser access.
  The dashboard retains run snapshots on disk, and completed terminal
  output can disappear when the server restarts. The saved trace persists.

## What I would do next

1. Bound host-side input and trace memory, retain useful failure evidence, and
   add recovery for containers left after the controller stops abruptly.
2. Strengthen isolation for deployments that accept arbitrary code from
   unrelated users, including a separate VM boundary where warranted.
3. Add a model adapter after deciding how to present tool results without
   giving untrusted file contents authority over policy or approvals.
