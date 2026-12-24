"use strict";

const get = id => document.getElementById(id);
const draft = {
  task: JSON.stringify({
    task: "Read a note and display a summary",
    workspace_files: {"notes.txt": "Hello from AgentBox.\n"},
    script: [
      {tool_call: {name: "read_file", args: {path: "notes.txt"}}},
      {tool_call: {name: "write_file", args: {path: "summary.txt", content: "Notes received.\n"}}},
      {tool_call: {name: "shell", args: {command: "cat summary.txt"}}},
    ],
  }, null, 2),
  policy: "tools:\n  allowed: [read_file, write_file, shell]\n  shell:\n    allowed_commands: [cat]\n  require_approval: [shell]\nbudget:\n  max_tool_calls: 20\n  max_seconds: 120\n",
};
let files = [];
let tab = "task";
let selectedRun = null;
let saved = false;
let localTrace = "";
let editorVersion = 0;
let busy = false;
let replying = false;
let lastActive = false;
let currentPrompt = null;
let historyVersion = "";

async function api(path, data) {
  const response = await fetch(path, data === undefined ? {} : {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify(data),
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || "The request failed.");
  return result;
}

function runUrl(suffix = "") { return "/api/runs/" + selectedRun + suffix; }

function notify(error) {
  get("notice").hidden = !error;
  get("notice").textContent = error ? error.message : "";
}

function updateFileChoices() {
  const list = get("local-file");
  const matching = files.filter(name => {
    if (tab === "policy") return /\.ya?ml$/.test(name);
    if (tab === "trace") return /\.json$/.test(name) && /trace|results/i.test(name);
    return /\.json$/.test(name) && !/trace|results/i.test(name);
  });
  const selection = list.value;
  list.replaceChildren(new Option("Choose a file…", ""),
    ...matching.map(name => new Option(name, name)));
  if (matching.includes(selection)) list.value = selection;
  get("load").disabled = !list.value;
}

async function showEditor() {
  const version = ++editorVersion;
  const editor = get("editor");
  document.querySelectorAll("[data-file]").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.file === tab));
  });
  const usingSnapshot = saved && selectedRun;
  const showingTrace = tab === "trace" && selectedRun && !localTrace;
  editor.readOnly = Boolean(usingSnapshot) || tab === "trace";
  editor.setAttribute("aria-label", tab[0].toUpperCase() + tab.slice(1) + " contents");
  editor.placeholder = "";
  get("draft").hidden = !usingSnapshot;
  get("file-context").textContent = usingSnapshot || showingTrace ? "Run " + selectedRun.slice(0, 8) : "Draft";
  get("editor-note").textContent = tab === "trace" ? "The trace is saved when the run ends."
    : usingSnapshot ? "Saved input for this run." : "Changes are saved with the next run.";
  get("start").disabled = busy || Boolean(usingSnapshot);
  updateFileChoices();
  if (usingSnapshot || showingTrace) {
    editor.value = "";
    try {
      const result = await api(runUrl("/" + tab));
      if (version === editorVersion) editor.value = result.text;
    } catch (error) {
      if (version === editorVersion) editor.placeholder = error.message;
    }
  } else {
    editor.value = tab === "trace" ? localTrace : draft[tab];
  }
}

function renderState(state) {
  get("engine-dot").classList.toggle("online", !state.docker_error);
  get("engine-status").textContent = state.docker_error ? "Docker unavailable" : "Docker connected";
  get("container-count").textContent = state.containers.length;
  get("container-empty").hidden = Boolean(state.containers.length);
  get("container-empty").textContent = state.docker_error || "No AgentBox containers running.";
  const rows = state.containers.map(container => {
    const row = document.createElement("tr");
    for (const value of [container.Names, container.Image, container.Status]) {
      row.insertCell().textContent = value;
    }
    return row;
  });
  get("containers").replaceChildren(...rows);
  if (JSON.stringify(files) !== JSON.stringify(state.files)) {
    files = state.files;
    updateFileChoices();
  }
  const version = JSON.stringify([selectedRun, state.runs]);
  if (version === historyVersion) return;
  historyVersion = version;
  const items = state.runs.map(run => {
    const item = document.createElement("li");
    const button = document.createElement("button");
    const label = document.createElement("span");
    const timestamp = document.createElement("time");
    button.type = "button";
    if (run.id === selectedRun) button.setAttribute("aria-current", "true");
    label.textContent = run.id.slice(0, 8) + " · " + (run.active ? "Running" : run.has_trace ? "Trace saved" : "Ended");
    timestamp.textContent = new Date(run.created * 1000).toLocaleString();
    button.append(label, timestamp);
    button.addEventListener("click", () => {
      selectedRun = run.id;
      saved = true;
      localTrace = "";
      showEditor();
      refreshTerminal().catch(notify);
    });
    item.append(button);
    return item;
  });
  if (items.length) get("history").replaceChildren(...items);
}

async function refreshTerminal() {
  if (!selectedRun) return;
  const id = selectedRun;
  const run = await api(runUrl());
  if (id !== selectedRun) return;
  currentPrompt = run.approval ? {id, offset: run.approval} : null;
  const terminal = get("terminal");
  const following = terminal.scrollHeight - terminal.scrollTop - terminal.clientHeight < 24;
  const output = run.output || (run.active ? "Starting AgentBox…" : "Run ended.");
  if (terminal.textContent !== output) {
    terminal.textContent = output;
    if (following) terminal.scrollTop = terminal.scrollHeight;
  }
  get("run-status").textContent = run.approval ? "Waiting for approval" :
    run.active ? "Running" : run.exit_code === 0 ? "Completed" : "Ended";
  get("stop").disabled = !run.active;
  get("reply").disabled = get("send").disabled = !run.approval || replying;
  const refreshTrace = lastActive && !run.active && tab === "trace" && !localTrace;
  lastActive = run.active;
  if (refreshTrace) await showEditor();
}

document.querySelectorAll("[data-file]").forEach(button => {
  button.addEventListener("click", () => { tab = button.dataset.file; showEditor(); });
});
get("editor").addEventListener("input", event => { draft[tab] = event.target.value; });
get("local-file").addEventListener("change", () => { get("load").disabled = !get("local-file").value; });
get("load").addEventListener("click", async () => {
  const kind = tab;
  try {
    const file = await api("/api/file?name=" + encodeURIComponent(get("local-file").value));
    if (kind === "trace") localTrace = file.text;
    else draft[kind] = file.text;
    saved = false;
    await showEditor();
    notify(null);
  } catch (error) { notify(error); }
});
get("draft").addEventListener("click", () => { saved = false; tab = "task"; showEditor(); });
get("start").addEventListener("click", async () => {
  busy = true;
  get("start").disabled = true;
  notify(null);
  try {
    const result = await api("/api/runs", draft);
    selectedRun = result.id;
    localTrace = "";
    await refreshTerminal();
    await showEditor();
  } catch (error) { notify(error); }
  finally { busy = false; get("start").disabled = saved; }
});
get("stop").addEventListener("click", async () => {
  try { await api(runUrl("/stop"), {}); await refreshTerminal(); }
  catch (error) { notify(error); }
});
get("reply-form").addEventListener("submit", async event => {
  event.preventDefault();
  if (currentPrompt?.id !== selectedRun) return;
  const reply = get("reply").value.trim().toLowerCase();
  replying = true;
  get("send").disabled = true;
  try {
    await api(runUrl("/input"), {reply, approval: currentPrompt.offset});
    get("reply").value = "";
    notify(null);
  } catch (error) { notify(error); }
  finally { replying = false; await refreshTerminal().catch(notify); }
});

async function refresh() {
  try { await Promise.all([api("/api/state").then(renderState), refreshTerminal()]); }
  catch (error) { notify(error); }
  finally { setTimeout(refresh, 900); }
}

showEditor();
refresh();
