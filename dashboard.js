const jobsGrid = document.getElementById("jobs-grid");
const addJobBtn = document.getElementById("add-job-btn");
const runAllBtn = document.getElementById("run-all-btn");
const cardTemplate = document.getElementById("job-card-template");
const chatLog = document.getElementById("chat-log");
const chatForm = document.getElementById("chat-form");
const chatInput = document.getElementById("chat-input");

const API_BASE = "/api";
const STORAGE_KEY = "project-dashboard-state-v2";

let jobCounter = 0;
let chatHistory = [];
let hydratingState = false;
let persistTimer = null;

const activeStreams = new Map();

function makeId(prefix = "id") {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return `${prefix}-${window.crypto.randomUUID()}`;
  }
  return `${prefix}-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}

function addChatMessage(role, text, options = {}) {
  const { persist = true, ts = Date.now() } = options;
  const bubble = document.createElement("div");
  bubble.className = `chat-message ${role}`;
  bubble.textContent = text;
  bubble.dataset.ts = String(ts);
  chatLog.appendChild(bubble);
  chatLog.scrollTop = chatLog.scrollHeight;

  if (persist) {
    chatHistory.push({ role, text, ts });
    schedulePersist();
  }
}

function clearChatLog() {
  chatLog.innerHTML = "";
  chatHistory = [];
}

function setJobStatus(card, state) {
  const statusElement = card.querySelector(".job-status");
  const labels = {
    idle: "Idle",
    running: "Running",
    complete: "Complete",
    failed: "Failed"
  };

  statusElement.className = `job-status status-${state}`;
  statusElement.textContent = labels[state] || "Idle";
  card.dataset.status = state;

  if (!hydratingState) {
    schedulePersist();
  }
}

function appendOutput(card, chunk) {
  const outputEl = card.querySelector(".job-output");
  if (outputEl.textContent === "No output yet." || outputEl.textContent.startsWith("Executing...")) {
    outputEl.textContent = "";
  }
  outputEl.textContent += chunk;
  outputEl.scrollTop = outputEl.scrollHeight;
  schedulePersist();
}

function clearJob(card) {
  card.querySelector(".job-main-input").value = "";
  card.querySelector(".job-extra-input").value = "";
  card.querySelector(".job-output").textContent = "No output yet.";
  card.dataset.running = "false";
  setJobStatus(card, "idle");
}

function countStatuses() {
  const cards = [...jobsGrid.querySelectorAll(".job-card")];
  const summary = {
    total: cards.length,
    idle: 0,
    running: 0,
    complete: 0,
    failed: 0
  };

  cards.forEach((card) => {
    const state = card.dataset.status || "idle";
    if (summary[state] === undefined) {
      summary.idle += 1;
      return;
    }
    summary[state] += 1;
  });

  return summary;
}

function serialiseJobCard(card) {
  return {
    id: card.dataset.jobId,
    title: card.querySelector(".job-title-input").value,
    input: card.querySelector(".job-main-input").value,
    extra: card.querySelector(".job-extra-input").value,
    status: card.dataset.status || "idle",
    output: card.querySelector(".job-output").textContent
  };
}

function buildStateSnapshot() {
  const jobs = [...jobsGrid.querySelectorAll(".job-card")].map(serialiseJobCard);
  return {
    jobs,
    chat: [...chatHistory],
    updatedAt: Date.now()
  };
}

function loadStateFromLocalStorage() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) {
      return null;
    }
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") {
      return null;
    }
    return parsed;
  } catch {
    return null;
  }
}

function saveStateToLocalStorage(state) {
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  } catch {
    // Ignore quota/storage errors and keep backend persistence working.
  }
}

function normaliseState(state) {
  const jobs = Array.isArray(state?.jobs) ? state.jobs : [];
  const chat = Array.isArray(state?.chat) ? state.chat : [];
  const updatedAt = typeof state?.updatedAt === "number" ? state.updatedAt : 0;

  return {
    jobs: jobs.map((job) => ({
      id: job?.id || makeId("job"),
      title: typeof job?.title === "string" ? job.title : "Job",
      input: typeof job?.input === "string" ? job.input : "",
      extra: typeof job?.extra === "string" ? job.extra : "",
      status: ["idle", "running", "complete", "failed"].includes(job?.status) ? job.status : "idle",
      output: typeof job?.output === "string" ? job.output : "No output yet."
    })),
    chat: chat
      .filter((entry) => entry && typeof entry.text === "string")
      .map((entry) => ({
        role: entry.role === "user" ? "user" : "bot",
        text: entry.text,
        ts: typeof entry.ts === "number" ? entry.ts : Date.now()
      })),
    updatedAt
  };
}

async function saveStateToBackend(state) {
  try {
    await fetch(`${API_BASE}/state`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(state)
    });
  } catch {
    // Local persistence still keeps state if backend is not reachable.
  }
}

async function loadStateFromBackend() {
  try {
    const response = await fetch(`${API_BASE}/state`, { cache: "no-store" });
    if (!response.ok) {
      return null;
    }
    return await response.json();
  } catch {
    return null;
  }
}

function schedulePersist() {
  if (hydratingState) {
    return;
  }

  if (persistTimer !== null) {
    window.clearTimeout(persistTimer);
  }

  persistTimer = window.setTimeout(async () => {
    const snapshot = buildStateSnapshot();
    saveStateToLocalStorage(snapshot);
    await saveStateToBackend(snapshot);
  }, 300);
}

function stopJobStream(jobId) {
  const source = activeStreams.get(jobId);
  if (source) {
    source.close();
    activeStreams.delete(jobId);
  }
}

function setAllActionButtonsDisabled(card, disabled) {
  card.querySelector(".job-run-btn").disabled = disabled;
  card.querySelector(".job-clear-btn").disabled = disabled;
  card.querySelector(".job-remove-btn").disabled = disabled;
}

function buildCommand(card) {
  const mainInput = card.querySelector(".job-main-input").value.trim();
  const extraInput = card.querySelector(".job-extra-input").value.trim();
  if (!mainInput) {
    return "";
  }
  return `${mainInput} ${extraInput}`.trim();
}

async function startExecutionRequest(card, command) {
  const payload = {
    jobId: card.dataset.jobId,
    title: card.querySelector(".job-title-input").value.trim() || "Job",
    command,
    timeout: 300
  };

  const response = await fetch(`${API_BASE}/jobs/start`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload)
  });

  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }

  if (!response.ok) {
    const message = data?.error || `Unable to start job (${response.status})`;
    throw new Error(message);
  }

  return data;
}

async function runJob(card, options = {}) {
  const { silent = false } = options;
  const jobId = card.dataset.jobId;
  const title = card.querySelector(".job-title-input").value.trim() || "Untitled Job";

  if (card.dataset.running === "true") {
    if (!silent) {
      addChatMessage("bot", `${title} is already running.`);
    }
    return;
  }

  const command = buildCommand(card);
  if (!command) {
    setJobStatus(card, "failed");
    card.querySelector(".job-output").textContent = "Execution failed: command is empty. Add a command in the Input box and try again.";
    if (!silent) {
      addChatMessage("bot", `${title} could not run because no command was provided.`);
    }
    return;
  }

  card.dataset.running = "true";
  setJobStatus(card, "running");
  setAllActionButtonsDisabled(card, true);
  card.querySelector(".job-output").textContent = "Executing...\n";
  schedulePersist();

  if (!silent) {
    addChatMessage("bot", `Running ${title}...`);
  }

  try {
    const startData = await startExecutionRequest(card, command);
    const executionId = startData.executionId;
    if (!executionId) {
      throw new Error("Server did not return an execution id.");
    }

    await new Promise((resolve) => {
      const stream = new EventSource(`${API_BASE}/jobs/stream/${encodeURIComponent(executionId)}`);
      activeStreams.set(jobId, stream);

      stream.onmessage = (event) => {
        let payload;
        try {
          payload = JSON.parse(event.data);
        } catch {
          return;
        }

        if (!payload || typeof payload !== "object") {
          return;
        }

        const type = payload.type;
        const data = payload.data || {};

        if (type === "output") {
          appendOutput(card, String(data.chunk || ""));
          return;
        }

        if (type === "error") {
          setJobStatus(card, "failed");
          appendOutput(card, `\n[error] ${String(data.message || "Unknown error")}\n`);
          card.dataset.running = "false";
          setAllActionButtonsDisabled(card, false);
          stopJobStream(jobId);
          if (!silent) {
            addChatMessage("bot", `${title} failed: ${String(data.message || "Unknown error")}`);
          }
          resolve();
          return;
        }

        if (type === "end") {
          const exitCode = Number(data.exitCode);
          const durationMs = Number(data.durationMs);
          const ok = exitCode === 0;
          setJobStatus(card, ok ? "complete" : "failed");
          card.dataset.running = "false";
          setAllActionButtonsDisabled(card, false);
          stopJobStream(jobId);
          appendOutput(card, `\n[exit_code=${exitCode}] [duration=${durationMs}ms]\n`);
          if (!silent) {
            if (ok) {
              addChatMessage("bot", `${title} completed successfully in ${durationMs} ms.`);
            } else {
              addChatMessage("bot", `${title} finished with exit code ${exitCode} in ${durationMs} ms.`);
            }
          }
          resolve();
        }
      };

      stream.onerror = () => {
        setJobStatus(card, "failed");
        card.dataset.running = "false";
        setAllActionButtonsDisabled(card, false);
        appendOutput(card, "\n[error] Lost connection to stream endpoint.\n");
        stopJobStream(jobId);
        if (!silent) {
          addChatMessage("bot", `${title} lost stream connection.`);
        }
        resolve();
      };
    });
  } catch (error) {
    setJobStatus(card, "failed");
    card.dataset.running = "false";
    setAllActionButtonsDisabled(card, false);
    card.querySelector(".job-output").textContent = `Execution failed: ${error.message}`;
    if (!silent) {
      addChatMessage("bot", `${title} could not start: ${error.message}`);
    }
  } finally {
    schedulePersist();
  }
}

async function runAllJobs() {
  const cards = [...jobsGrid.querySelectorAll(".job-card")];
  if (!cards.length) {
    addChatMessage("bot", "No jobs available. Add a job box first.");
    return;
  }

  runAllBtn.disabled = true;
  addChatMessage("bot", `Running all ${cards.length} jobs.`);

  for (const card of cards) {
    await runJob(card, { silent: true });
  }

  runAllBtn.disabled = false;

  const summary = countStatuses();
  addChatMessage(
    "bot",
    `Run complete. total=${summary.total}, complete=${summary.complete}, failed=${summary.failed}, running=${summary.running}, idle=${summary.idle}`
  );
}

function createJobCard(initial = {}, options = {}) {
  const { announce = true } = options;

  jobCounter += 1;

  const fragment = cardTemplate.content.cloneNode(true);
  const card = fragment.querySelector(".job-card");
  const titleInput = card.querySelector(".job-title-input");
  const mainInput = card.querySelector(".job-main-input");
  const extraInput = card.querySelector(".job-extra-input");
  const outputEl = card.querySelector(".job-output");
  const runBtn = card.querySelector(".job-run-btn");
  const clearBtn = card.querySelector(".job-clear-btn");
  const removeBtn = card.querySelector(".job-remove-btn");

  card.style.setProperty("--card-delay", `${Math.min(90 * jobCounter, 520)}ms`);

  card.dataset.jobId = typeof initial.id === "string" && initial.id ? initial.id : makeId("job");
  card.dataset.running = "false";
  card.dataset.status = "idle";

  titleInput.value = initial.title || `Job ${jobCounter}`;
  mainInput.value = initial.input || "";
  extraInput.value = initial.extra || "";
  outputEl.textContent = initial.output || "No output yet.";

  const initialStatus = initial.status === "running" ? "idle" : (initial.status || "idle");
  setJobStatus(card, initialStatus);

  runBtn.addEventListener("click", () => {
    runJob(card);
  });

  clearBtn.addEventListener("click", () => {
    clearJob(card);
  });

  removeBtn.addEventListener("click", () => {
    const title = titleInput.value.trim() || "Job";
    stopJobStream(card.dataset.jobId);
    card.remove();
    addChatMessage("bot", `${title} was removed from the board.`);

    if (!jobsGrid.querySelector(".job-card")) {
      createJobCard({}, { announce: false });
      addChatMessage("bot", "At least one job box is kept active. A new one was added.");
    }

    schedulePersist();
  });

  [titleInput, mainInput, extraInput].forEach((element) => {
    element.addEventListener("input", () => {
      schedulePersist();
    });
  });

  jobsGrid.appendChild(fragment);

  if (announce) {
    addChatMessage("bot", `${titleInput.value || "New job"} added.`);
  }

  return jobsGrid.lastElementChild;
}

function findJobByNumber(n) {
  const cards = [...jobsGrid.querySelectorAll(".job-card")];
  return cards[n - 1] || null;
}

async function handleChatCommand(rawText) {
  const text = rawText.trim();
  const normalized = text.toLowerCase();

  if (!normalized) {
    return;
  }

  if (normalized === "help") {
    addChatMessage("bot", "Commands: help, status, run all, run <job-number>");
    return;
  }

  if (normalized === "status") {
    const summary = countStatuses();
    addChatMessage(
      "bot",
      `Status: total=${summary.total}, complete=${summary.complete}, failed=${summary.failed}, running=${summary.running}, idle=${summary.idle}`
    );
    return;
  }

  if (normalized === "run all") {
    await runAllJobs();
    return;
  }

  const runOneMatch = normalized.match(/^run\s+(\d+)$/);
  if (runOneMatch) {
    const jobNumber = Number(runOneMatch[1]);
    const card = findJobByNumber(jobNumber);

    if (!card) {
      addChatMessage("bot", `Job ${jobNumber} does not exist.`);
      return;
    }

    await runJob(card);
    return;
  }

  addChatMessage(
    "bot",
    "Message received. I can help with job control using: help, status, run all, run <job-number>."
  );
}

function applyState(state) {
  hydratingState = true;

  jobsGrid.innerHTML = "";
  clearChatLog();

  const safeState = normaliseState(state || {});

  safeState.jobs.forEach((job) => {
    createJobCard(job, { announce: false });
  });

  if (!safeState.jobs.length) {
    createJobCard({}, { announce: false });
    createJobCard({}, { announce: false });
  }

  safeState.chat.forEach((entry) => {
    addChatMessage(entry.role, entry.text, { persist: false, ts: entry.ts });
    chatHistory.push(entry);
  });

  if (!safeState.chat.length) {
    addChatMessage("bot", "Welcome. Enter a shell command in each job Input box and click Execute.", { persist: true });
    addChatMessage("bot", "Type help for chat commands or click Run All Jobs.", { persist: true });
  }

  hydratingState = false;
  schedulePersist();
}

function pickPreferredState(localState, backendState) {
  const safeLocal = normaliseState(localState || {});
  const safeBackend = normaliseState(backendState || {});
  return safeBackend.updatedAt > safeLocal.updatedAt ? safeBackend : safeLocal;
}

addJobBtn.addEventListener("click", () => {
  createJobCard();
});

runAllBtn.addEventListener("click", () => {
  runAllJobs();
});

chatForm.addEventListener("submit", async (event) => {
  event.preventDefault();
  const text = chatInput.value.trim();

  if (!text) {
    return;
  }

  addChatMessage("user", text);
  chatInput.value = "";
  await handleChatCommand(text);
});

(async function bootstrap() {
  const localState = loadStateFromLocalStorage();
  const backendState = await loadStateFromBackend();
  const preferred = pickPreferredState(localState, backendState);
  applyState(preferred);
})();
