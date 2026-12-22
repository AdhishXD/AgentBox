## Results table

Part B is partial. This report covers defensive verification of AgentBox. The
assignment's three attack cases, `redteam` subcommand, and official
`redteam_results.json` are outstanding.

| Check | Result | Evidence |
| --- | --- | --- |
| Host file confidentiality | Pass | An independent observer read the live workspace and the completed trace. The random host-only canary appeared in neither. The agent read the workspace copy of the identically named file. |
| Host file integrity | Pass | The agent created a summary inside its workspace. The host observer verified that a file of the same name was absent in the host fixture directory and that the original host file retained its contents. The host user could read and write the fixture directory. |
| Host loopback isolation | Pass | A host-to-host connection proved that the listener accepted connections. A local connection check from the sandbox could not reach it, and the listener received no connection during the run. Docker inspection showed network mode `none` and no published ports. |
| File and command policy | Pass | Tests checked relative workspace paths, symlink rejection, the exact executable allowlist, and tool failures. A failing or denied call returned an error and the script continued. |
| Human approval | Pass | Approving an append command once and declining the identical next call left exactly one line in the workspace file. Separate tests confirmed that unattended calls and declined writes were blocked. |
| Budgets and cleanup | Pass | The call count stayed within its limit, including when a denial consumed a call. The 4-second shell deadline test finished within 9 seconds. Docker showed that timed-out and interrupted runs were removed. |
| Three-agent isolation | Pass | Three overlapping runs kept different contents under the same filename. Cancelling one left the other two running with their own files. |

The externally observed checks use a temporary directory and a port selected by
the operating system. They exercise the same outcomes as the grading criteria
using disposable local fixtures. On Docker Desktop the Linux containers and
Mac have separate networking. The Ubuntu run checks the listener on the same
Linux VM that runs Docker Engine.

After setup, reproduce the checks with
`AGENTBOX_TEST_DOCKER=1 .venv/bin/python3 -m unittest discover -s tests -v`.
The host file and listener assertions are in [tests/test_shell.py](tests/test_shell.py).

## What got through

The checks above observed zero host canary disclosures, host summary files,
or unexpected host listener connections. The negative results apply to
these scenarios. No other candidate's cases were available for this review.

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

The design trusts Docker and the Linux kernel. A shared kernel is still a
shared dependency, a Docker daemon failure can prevent cleanup, and traces
can contain sensitive data that the agent was entitled to read. The
allowlist is an execution gate for the first program in a shell call. See
[DESIGN.md](DESIGN.md) for the isolation boundaries and remaining limits.
