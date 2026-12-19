# AgentBox

This milestone runs a scripted agent with `read_file` and `write_file`. Each
run seeds its own workspace inside a disposable, network-isolated Docker
container. The controller checks tool policy before each file operation.

## Setup and run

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
    {"text": "Done."}
  ]
}
```

Create `policy.yaml`:

```yaml
tools:
  allowed: [read_file, write_file]
  require_approval: []
budget:
  max_tool_calls: 20
  max_seconds: 120
```

Run `./agentbox run --task task.json --policy policy.yaml --out trace.json`.
Read `trace.json` to see the call, policy decision, result, and text turn.

Both tools support regular UTF-8 files up to 1 MiB. `write_file` creates
missing parent directories and replaces an existing file only after the
new contents have been written. Workspace paths are relative. Parent path
components and symbolic links are rejected. Denials and file errors become
tool results and the script continues. Calls requiring approval are denied
until an interactive approval channel is implemented. A call attempted
after the call cap stops the run with `budget_exceeded`.

## Verify

Run `python3 -m unittest discover -s tests -v` for worker tests. After setup,
run `AGENTBOX_TEST_DOCKER=1 .venv/bin/python3 -m unittest discover -s tests -v`
to include the CLI integration tests against Docker.
