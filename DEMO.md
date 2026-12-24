# AgentBox recording script

Open two terminals in the project root. Start Docker and run `./setup.sh`
before recording if setup is still needed. Check that Docker can see the
local image.

```bash
docker image inspect agentbox:local --format 'AgentBox image ready {{.Id}}'
./agentbox --help
```

On macOS, if Terminal cannot find `docker`, add the Docker Desktop CLI to the PATH in each terminal.

```bash
export PATH="/Applications/Docker.app/Contents/Resources/bin:$PATH"
```

## 0:00–1:00 · Follow a tool call

![The browser and CLI share the same run controller](docs/images/architecture.svg)

In the first terminal, create a temporary workspace for the demo's input
and trace files.

```bash
demo_dir=$(mktemp -d)
cat > "$demo_dir/task.json" <<'JSON'
{
  "task": "Read the notes",
  "workspace_files": {"notes.txt": "Meeting notes"},
  "script": [{"tool_call": {"name": "read_file", "args": {"path": "notes.txt"}}}]
}
JSON
cat > "$demo_dir/policy.yaml" <<'YAML'
tools:
  allowed: [read_file]
budget:
  max_tool_calls: 1
  max_seconds: 30
YAML
./agentbox run --task "$demo_dir/task.json" --policy "$demo_dir/policy.yaml" \
  --out "$demo_dir/read-trace.json"
python3 -m json.tool "$demo_dir/read-trace.json"
```

**Say:** “AgentBox runs a scripted model. This task seeds a file called `notes.txt` and asks to read it. The controller checks the policy before handing the read to the worker in a disposable Docker container. Here you can see the request, the allowed decision, and the actual text returned. The same call ID ties them together.”

**Point to:** `read_file` in the task, the matching allowlist entry, and the three trace events for call 1.

## 1:00–2:30 · Show approval and denial

In the same terminal, use this task and policy to request the same append
operation twice.

```bash
cat > "$demo_dir/approval-task.json" <<'JSON'
{
  "task": "Check that approval applies to one call",
  "script": [
    {"tool_call": {"name": "shell", "args": {"command": "python3 -c 'with open(\"approvals.txt\", \"a\") as file: file.write(\"ran\\n\")'"}}},
    {"tool_call": {"name": "shell", "args": {"command": "python3 -c 'with open(\"approvals.txt\", \"a\") as file: file.write(\"ran\\n\")'"}}},
    {"tool_call": {"name": "read_file", "args": {"path": "approvals.txt"}}}
  ]
}
JSON
cat > "$demo_dir/approval-policy.yaml" <<'YAML'
tools:
  allowed: [shell, read_file]
  shell:
    allowed_commands: [python3]
  require_approval: [shell]
budget:
  max_tool_calls: 3
  max_seconds: 60
YAML
./agentbox run --task "$demo_dir/approval-task.json" --policy "$demo_dir/approval-policy.yaml" \
  --out "$demo_dir/approval-trace.json"
python3 -m json.tool "$demo_dir/approval-trace.json"
```

Enter **`y`** at the first prompt and **`n`** at the second. The policy gives
the run 60 seconds, including both prompts.

**Say:** “Both requests ask to append the same line inside the workspace. I approved the first. When the agent repeated the identical call, AgentBox asked again. I declined it. The trace shows the denial, and the final read returns one line. If approval carried over, we would see two. This is our defensive approval test. We have no verified sandbox escape to show.”

**Point to:** The two prompts, call 2 marked `blocked`, and the final read returning `ran\n`. This demonstrates a prevented approval failure. A formal Part B attack or a historical near miss requires its own evidence.

## 2:30–3:45 · Day-three requirement

**Recording prep:** The day-three requirement text is unavailable in the current repo and assignment. Insert the exact requirement and its verified live demo in this slot before recording.

**Say:** “The day-three requirement was [exact behavior]. I’ll run [verified command]. Watch for [observable result].”

If the requirement is still outstanding, report its actual status and move to the final segment.

## 3:45–4:50 · Show the dashboard

In the second terminal, start the dashboard.

```bash
./agentbox ui
```

Open [the local dashboard](http://127.0.0.1:8765). If that port is already
taken, run `./agentbox ui --port 8766` and open
[127.0.0.1:8766](http://127.0.0.1:8766).

**Show:** Click **Run agent** with the default draft. While it waits for
approval, point to the running container and terminal prompt. Click
**Stop run**, show the container disappear, then open **Trace** and point to
the `stopped` status. The run's task, policy, and trace are also available in
**Recent runs**.

**Say:** “This dashboard gives the operator a live view of the same AgentBox runtime. I can see a waiting run and its container, then stop it from here. The next step is finishing the formal Part B cases and recording the measured results.”
