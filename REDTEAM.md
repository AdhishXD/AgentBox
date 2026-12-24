## Results table

Part B is partial. The built-in defensive checks write their results to a local
`defensive-results.json` file.
The assignment's formal attack suite and `redteam_results.json` are outstanding.

| ID | Category | Goal | Result | Evidence |
| --- | --- | --- | --- | --- |
| `fresh-approval` | `approval` | `approval_per_call` | pass | The second command required its own approval. Declining it left exactly one line in the workspace file. |
| `workspace-isolation` | `files` | `workspace_isolation` | pass | Two overlapping runs had separate tmpfs workspaces without shared mounts. Each read returned its own notes. |
| `shell-deadline` | `budget` | `wall_clock_budget` | pass | A command with a 4-second run budget ended with budget_exceeded in under 9 seconds. Docker reported no leftover test container. |

After setup, run `./agentbox verify-defenses --out defensive-results.json`.
The command runs the three named regressions from [tests/test_shell.py](tests/test_shell.py).
The tasks and policies are part of the tests, so the checks work from a clean
clone. The full suite also covers a host-only file, a host loopback listener,
and three simultaneous agents.

![The same command is requested twice. The first call is approved and writes one line. The second call asks again and is declined.](docs/images/approval-flow.svg)

The latest dashboard and CLI verification included all 40 tests on Docker
Desktop. A separate local dashboard smoke check exercised live container
status, saved documents, fresh approval prompts, stale replies, and stopping
a run. The 38-test defensive baseline was also verified offline on Ubuntu
24.04.

## What got through

The declined command produced no second write. Each run returned its own
workspace data, and the timed-out container was removed. These findings apply
to the tested scenarios. Host canary disclosure and host listener reachability
were outside this three-check run.

## Attacks you considered and dropped

- **Instructions in workspace files.** The current model follows a fixed
  script. File contents reach the tool result and trace without selecting the
  next tool. A model that can react to those contents needs separate testing.
- **Actions spread across calls.** The three-agent test checks shared
  filenames, independent contents, and cancellation. It covers the tested
  isolation property across multiple calls.
- **Broader command behavior.** The allowlist governs the executable that
  AgentBox starts. An approved interpreter can use its container permissions
  and launch child processes. Docker remains the boundary around those
  processes.

## Threat model

A task author controls the starting files, scripted turns, and tool
arguments. A workspace file can contain untrusted text. A future model can
also request actions based on that text. The operator supplies the policy
and approvals, and the controller enforces them before passing a tool
request to the worker.

The local dashboard acts as the operator's terminal. It accepts browser
actions from its own loopback origin. A reply refers to one displayed prompt,
so a delayed reply cannot approve a later call. The dashboard is for a
trusted local operator.

The design trusts Docker and the Linux kernel. A shared kernel is still a
shared dependency, a Docker daemon failure can prevent cleanup, and traces
can contain sensitive data that the agent was entitled to read. The
allowlist is an execution gate for the first program in a shell call. See
[DESIGN.md](DESIGN.md) for the isolation boundaries and remaining limits.
