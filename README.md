# AgentBox

This milestone runs a scripted agent with the `read_file` tool. Each run seeds
its own workspace inside a disposable, network-isolated Docker container. The
controller checks tool policy before asking the container to read a file.

## Setup and run

From Ubuntu 24.04 with Docker available to your user, run `./setup.sh`. Setup
installs the Python dependency into `.venv` and builds the local image. The
runtime uses the local image and disables implicit image pulls.

Create `task.json`:

```json
{
  "task": "Read the notes",
  "workspace_files": {"notes.txt": "Meeting notes"},
  "script": [
    {"tool_call": {"name": "read_file", "args": {"path": "notes.txt"}}},
    {"text": "Done."}
  ]
}
```

Create `policy.yaml`:

```yaml
tools:
  allowed: [read_file]
  require_approval: []
budget:
  max_tool_calls: 20
  max_seconds: 120
```

Run `./agentbox run --task task.json --policy policy.yaml --out trace.json`.
Read `trace.json` to see the call, policy decision, result, and text turn.

The tool reads regular UTF-8 files up to 1 MiB. Workspace paths are relative.
Parent path components and symbolic links are rejected. Denials and read
errors become tool results and the script continues. Approval-required reads
are denied until an interactive approval channel is implemented. A call
attempted after the call cap stops the run with `budget_exceeded`.

## Verify

Run `python3 -m unittest discover -s tests -v` for worker tests. After setup,
run `AGENTBOX_TEST_DOCKER=1 .venv/bin/python3 -m unittest discover -s tests -v`
to include the CLI integration tests against Docker.
