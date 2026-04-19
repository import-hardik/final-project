const { useCallback, useEffect, useMemo, useRef, useState } = React;

const API_BASE = "/api";
const STORAGE_KEY = "project-dashboard-state-react-v1";

function makeId(prefix = "id") {
  if (window.crypto && typeof window.crypto.randomUUID === "function") {
    return `${prefix}-${window.crypto.randomUUID()}`;
  }
  return `${prefix}-${Date.now()}-${Math.random().toString(16).slice(2, 10)}`;
}

function mergeOutput(existing, chunk) {
  const current = typeof existing === "string" ? existing : "";
  const base = current === "No output yet." || current.startsWith("Executing...") ? "" : current;
  return `${base}${chunk}`;
}

function toNumber(value, fallback = 0) {
  const parsed = Number(value);
  return Number.isFinite(parsed) ? parsed : fallback;
}

function escapeHtml(text) {
  return String(text || "").replace(/[&<>"']/g, (char) => {
    if (char === "&") return "&amp;";
    if (char === "<") return "&lt;";
    if (char === ">") return "&gt;";
    if (char === '"') return "&quot;";
    return "&#39;";
  });
}

function looksLikeShellCommand(text) {
  const value = String(text || "").trim();
  if (!value) {
    return false;
  }

  const startsWithKnownCommand = /^(python|py|node|npm|npx|echo|curl|wget|ls|dir|cat|type|touch|mkdir|rm|del|git|pip|powershell|pwsh|cmd|whoami|ipconfig|ifconfig|ping|tracert|nslookup|findstr|grep)\b/i.test(value);
  const hasShellOperators = /[|;&><]/.test(value);
  const hasExecutableHint = /\.py\b|\.js\b|\.bat\b|\.cmd\b|\s-\w+/.test(value);

  return startsWithKnownCommand || hasShellOperators || hasExecutableHint;
}

function parseWeatherCommand(text) {
  const value = String(text || "").trim();
  if (!/^weather\b/i.test(value)) {
    return null;
  }

  let remainder = value.replace(/^weather\b/i, "").trim();
  remainder = remainder.replace(/^[:,-]\s*/, "");
  remainder = remainder.replace(/^(for|in)\s+/i, "").trim();

  if (!remainder) {
    return "";
  }

  if (/^(api|json|raw)\b/i.test(remainder)) {
    const token = remainder.match(/^(api|json|raw)\b/i);
    return token ? token[1].toLowerCase() : "api";
  }

  if (/\b(show|response|command|executing|error|issue|problem|not found)\b/i.test(remainder)) {
    return null;
  }

  const cleaned = remainder
    .replace(/[^a-zA-Z,\s-]/g, " ")
    .replace(/\s+/g, " ")
    .trim();

  if (!cleaned) {
    return "";
  }

  const wordCount = cleaned.split(/\s+/).filter(Boolean).length;
  if (wordCount > 5) {
    return null;
  }

  return cleaned;
}

function buildDefaultJob(counter, initial = {}) {
  return {
    id: initial.id || makeId("job"),
    title: typeof initial.title === "string" && initial.title ? initial.title : `Job ${counter}`,
    input: typeof initial.input === "string" ? initial.input : "",
    extra: typeof initial.extra === "string" ? initial.extra : "",
    key: typeof initial.key === "string" ? initial.key : "",
    intervalSec: Math.max(0, toNumber(initial.intervalSec, 0)),
    status: ["idle", "running", "complete", "failed"].includes(initial.status) ? initial.status : "idle",
    output: typeof initial.output === "string" && initial.output ? initial.output : "No output yet.",
    llmSummary: typeof initial.llmSummary === "string" && initial.llmSummary ? initial.llmSummary : "No LLM summary yet.",
    llmHtml: typeof initial.llmHtml === "string" && initial.llmHtml ? initial.llmHtml : "<div><p>No LLM HTML yet.</p></div>",
    running: false
  };
}

function normaliseState(raw) {
  const jobsRaw = Array.isArray(raw?.jobs) ? raw.jobs : [];
  const chatRaw = Array.isArray(raw?.chat) ? raw.chat : [];

  let maxCounter = 0;
  const jobs = jobsRaw.map((job, idx) => {
    maxCounter = Math.max(maxCounter, idx + 1);
    return buildDefaultJob(idx + 1, job || {});
  });

  const chat = chatRaw
    .filter((entry) => entry && typeof entry.text === "string")
    .map((entry) => ({
      role: entry.role === "user" ? "user" : "bot",
      text: entry.text,
      ts: typeof entry.ts === "number" ? entry.ts : Date.now()
    }));

  const updatedAt = typeof raw?.updatedAt === "number" ? raw.updatedAt : 0;
  return { jobs, chat, updatedAt, maxCounter };
}

function App() {
  const [jobs, setJobs] = useState([]);
  const [chat, setChat] = useState([]);
  const [chatInput, setChatInput] = useState("");

  const jobsRef = useRef([]);
  const chatRef = useRef([]);
  const autoTimersRef = useRef(new Map());
  const streamsRef = useRef(new Map());
  const runLocksRef = useRef(new Set());
  const persistTimerRef = useRef(null);
  const hydratingRef = useRef(true);
  const jobCounterRef = useRef(0);

  useEffect(() => {
    jobsRef.current = jobs;
  }, [jobs]);

  useEffect(() => {
    chatRef.current = chat;
  }, [chat]);

  const updateJob = useCallback((jobId, patchOrFn) => {
    setJobs((prev) => prev.map((job) => {
      if (job.id !== jobId) {
        return job;
      }
      const patch = typeof patchOrFn === "function" ? patchOrFn(job) : patchOrFn;
      return { ...job, ...patch };
    }));
  }, []);

  const addChatMessage = useCallback((role, text, options = {}) => {
    const entry = {
      role: role === "user" ? "user" : "bot",
      text,
      ts: options.ts || Date.now()
    };
    setChat((prev) => [...prev, entry]);
  }, []);

  const stopStream = useCallback((jobId) => {
    const stream = streamsRef.current.get(jobId);
    if (stream) {
      stream.close();
      streamsRef.current.delete(jobId);
    }
  }, []);

  const stopAuto = useCallback((jobId, silent = false) => {
    const timerId = autoTimersRef.current.get(jobId);
    if (timerId) {
      window.clearInterval(timerId);
      autoTimersRef.current.delete(jobId);
      if (!silent) {
        const job = jobsRef.current.find((item) => item.id === jobId);
        if (job) {
          addChatMessage("bot", `${job.title} auto refresh stopped.`);
        }
      }
    }
  }, [addChatMessage]);

  const processWithLLM = useCallback(async (jobId, rawOutput) => {
    const job = jobsRef.current.find((item) => item.id === jobId);
    if (!job) {
      return;
    }

    const text = (rawOutput || "").trim();
    if (!text) {
      updateJob(jobId, {
        llmSummary: "No output to summarise yet.",
        llmHtml: "<div><p>No output to summarise yet.</p></div>"
      });
      return;
    }

    try {
      const response = await fetch(`${API_BASE}/llm/process`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          text,
          jobTitle: job.title,
          key: job.key || ""
        })
      });

      let payload = null;
      try {
        payload = await response.json();
      } catch {
        payload = null;
      }

      if (!response.ok) {
        throw new Error(payload?.error || `LLM processing failed (${response.status})`);
      }

      const summary = typeof payload?.summary === "string" && payload.summary
        ? payload.summary
        : "No summary returned by LLM.";

      const html = typeof payload?.html === "string" && payload.html.trim()
        ? payload.html
        : `<div><pre>${escapeHtml(text.slice(0, 2200))}</pre></div>`;

      updateJob(jobId, { llmSummary: summary, llmHtml: html });
    } catch (error) {
      updateJob(jobId, {
        llmSummary: `LLM processing unavailable: ${error.message}`,
        llmHtml: `<div><p>LLM processing unavailable.</p><pre>${escapeHtml(text.slice(0, 1800))}</pre></div>`
      });
    }
  }, [updateJob]);

  const runJob = useCallback(async (jobId, options = {}) => {
    const silent = Boolean(options.silent);
    const job = jobsRef.current.find((item) => item.id === jobId);

    if (!job) {
      return false;
    }

    if (runLocksRef.current.has(jobId)) {
      if (!silent) {
        addChatMessage("bot", `${job.title} is already running.`);
      }
      return false;
    }

    const commandBase = (job.input || "").trim();
    const extra = (job.extra || "").trim();
    const command = [commandBase, extra].filter(Boolean).join(" ").trim();

    if (!command) {
      updateJob(jobId, {
        status: "failed",
        output: "Execution failed: command is empty. Add a command and try again."
      });
      if (!silent) {
        addChatMessage("bot", `${job.title} could not run because no command was provided.`);
      }
      return false;
    }

    runLocksRef.current.add(jobId);
    stopStream(jobId);

    updateJob(jobId, {
      status: "running",
      running: true,
      output: "Executing...\n"
    });

    if (!silent) {
      addChatMessage("bot", `Running ${job.title}...`);
    }

    let aggregateOutput = "";

    try {
      const startResponse = await fetch(`${API_BASE}/jobs/start`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          jobId: job.id,
          title: job.title,
          command,
          timeout: 300
        })
      });

      let startPayload = null;
      try {
        startPayload = await startResponse.json();
      } catch {
        startPayload = null;
      }

      if (!startResponse.ok) {
        throw new Error(startPayload?.error || `Unable to start job (${startResponse.status})`);
      }

      const executionId = startPayload?.executionId;
      if (!executionId) {
        throw new Error("Missing execution id from server.");
      }

      await new Promise((resolve) => {
        const stream = new EventSource(`${API_BASE}/jobs/stream/${encodeURIComponent(executionId)}`);
        streamsRef.current.set(jobId, stream);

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
            const chunk = String(data.chunk || "");
            aggregateOutput += chunk;
            updateJob(jobId, (current) => ({
              output: mergeOutput(current.output, chunk)
            }));
            return;
          }

          if (type === "error") {
            const message = String(data.message || "Unknown error");
            updateJob(jobId, (current) => ({
              status: "failed",
              running: false,
              output: `${mergeOutput(current.output, "")}\n[error] ${message}\n`
            }));
            stopStream(jobId);
            if (!silent) {
              addChatMessage("bot", `${job.title} failed: ${message}`);
            }
            resolve();
            return;
          }

          if (type === "end") {
            const exitCode = toNumber(data.exitCode, -1);
            const durationMs = toNumber(data.durationMs, -1);
            const ok = exitCode === 0;

            updateJob(jobId, (current) => ({
              status: ok ? "complete" : "failed",
              running: false,
              output: `${mergeOutput(current.output, "")}\n[exit_code=${exitCode}] [duration=${durationMs}ms]\n`
            }));

            stopStream(jobId);

            if (!silent) {
              if (ok) {
                addChatMessage("bot", `${job.title} completed successfully in ${durationMs} ms.`);
              } else {
                addChatMessage("bot", `${job.title} finished with exit code ${exitCode} in ${durationMs} ms.`);
              }
            }

            resolve();
          }
        };

        stream.onerror = () => {
          updateJob(jobId, (current) => ({
            status: "failed",
            running: false,
            output: `${mergeOutput(current.output, "")}\n[error] Lost stream connection.\n`
          }));
          stopStream(jobId);
          if (!silent) {
            addChatMessage("bot", `${job.title} lost stream connection.`);
          }
          resolve();
        };
      });

      const latest = jobsRef.current.find((item) => item.id === jobId);
      const summarySource = aggregateOutput || latest?.output || "";
      await processWithLLM(jobId, summarySource);

      return true;
    } catch (error) {
      updateJob(jobId, {
        status: "failed",
        running: false,
        output: `Execution failed: ${error.message}`,
        llmSummary: "No LLM summary yet.",
        llmHtml: "<div><p>No LLM HTML yet.</p></div>"
      });
      if (!silent) {
        addChatMessage("bot", `${job.title} could not start: ${error.message}`);
      }
      return false;
    } finally {
      runLocksRef.current.delete(jobId);
      updateJob(jobId, { running: false });
    }
  }, [addChatMessage, processWithLLM, stopStream, updateJob]);

  const startAuto = useCallback((jobId, intervalInput) => {
    const job = jobsRef.current.find((item) => item.id === jobId);
    if (!job) {
      return;
    }

    let intervalSec = Math.floor(toNumber(intervalInput, job.intervalSec || 5));
    if (intervalSec <= 0) {
      intervalSec = 5;
    }
    if (intervalSec < 5) {
      intervalSec = 5;
    }

    stopAuto(jobId, true);
    updateJob(jobId, { intervalSec });

    const timerId = window.setInterval(() => {
      void runJob(jobId, { silent: true });
    }, intervalSec * 1000);

    autoTimersRef.current.set(jobId, timerId);
    addChatMessage("bot", `${job.title} auto refresh started every ${intervalSec} seconds.`);

    void runJob(jobId, { silent: true });
  }, [addChatMessage, runJob, stopAuto, updateJob]);

  const createJob = useCallback((initial = {}, options = {}) => {
    jobCounterRef.current += 1;
    const newJob = buildDefaultJob(jobCounterRef.current, initial);

    setJobs((prev) => [...prev, newJob]);

    if (options.announce !== false) {
      addChatMessage("bot", `${newJob.title} added.`);
    }

    return newJob;
  }, [addChatMessage]);

  const createCommandJob = useCallback(async (commandText, options = {}) => {
    const command = String(commandText || "").trim();
    if (!command) {
      addChatMessage("bot", "Command is empty. Please enter a valid shell command.");
      return null;
    }

    const trimmedTitle = command.length > 40 ? `${command.slice(0, 37)}...` : command;
    const created = createJob({
      title: options.title || `Cmd: ${trimmedTitle}`,
      input: command,
      key: options.key || "chat-command",
      intervalSec: options.intervalSec || 0,
      llmSummary: "No LLM summary yet.",
      llmHtml: "<div><p>No LLM HTML yet.</p></div>"
    });

    if (options.autoRun !== false) {
      await runJob(created.id, { silent: true });
      addChatMessage("bot", `${created.title} created and executed from chat command.`);
    }

    return created;
  }, [addChatMessage, createJob, runJob]);

  const removeJob = useCallback((jobId) => {
    const job = jobsRef.current.find((item) => item.id === jobId);
    if (!job) {
      return;
    }

    stopAuto(jobId, true);
    stopStream(jobId);

    setJobs((prev) => prev.filter((item) => item.id !== jobId));
    addChatMessage("bot", `${job.title} was removed.`);

    window.setTimeout(() => {
      if (jobsRef.current.length === 0) {
        createJob({}, { announce: false });
        addChatMessage("bot", "At least one job box is kept active. A new one was added.");
      }
    }, 0);
  }, [addChatMessage, createJob, stopAuto, stopStream]);

  const runAllJobs = useCallback(async () => {
    const current = [...jobsRef.current];
    if (!current.length) {
      addChatMessage("bot", "No jobs available. Add a job box first.");
      return;
    }

    addChatMessage("bot", `Running all ${current.length} jobs.`);

    for (const job of current) {
      await runJob(job.id, { silent: true });
    }

    const stats = jobsRef.current.reduce((acc, job) => {
      acc.total += 1;
      acc[job.status] = (acc[job.status] || 0) + 1;
      return acc;
    }, { total: 0, idle: 0, running: 0, complete: 0, failed: 0 });

    addChatMessage(
      "bot",
      `Run complete. total=${stats.total}, complete=${stats.complete || 0}, failed=${stats.failed || 0}, running=${stats.running || 0}, idle=${stats.idle || 0}`
    );
  }, [addChatMessage, runJob]);

  const createKeyJob = useCallback(async (key, query = "") => {
    try {
      const response = await fetch(`${API_BASE}/command/by-key`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ key, query })
      });

      let payload = null;
      try {
        payload = await response.json();
      } catch {
        payload = null;
      }

      if (!response.ok) {
        throw new Error(payload?.error || `Unable to generate key command (${response.status})`);
      }

      const created = createJob({
        title: payload.title || `Key: ${key}`,
        input: payload.command || "",
        extra: "",
        key: payload.key || key,
        intervalSec: toNumber(payload.intervalSec, 5),
        llmSummary: "No LLM summary yet."
      });

      addChatMessage("bot", payload.description || `${created.title} job created from key ${key}.`);

      if (payload.autoStart) {
        startAuto(created.id, created.intervalSec || 5);
      }

      return created;
    } catch (error) {
      addChatMessage("bot", `Could not create key job: ${error.message}`);
      return null;
    }
  }, [addChatMessage, createJob, startAuto]);

  const findJobByNumber = useCallback((n) => {
    const idx = Number(n) - 1;
    if (!Number.isInteger(idx) || idx < 0) {
      return null;
    }
    return jobsRef.current[idx] || null;
  }, []);

  const handleChatCommand = useCallback(async (rawText) => {
    const text = rawText.trim();
    const lower = text.toLowerCase();

    if (!text) {
      return;
    }

    if (lower === "help") {
      addChatMessage(
        "bot",
        "Commands: help, status, run all, run <job-number>, remove <job-number>, clear <job-number>, start auto <job-number> [sec], stop auto <job-number>, set interval <job-number> <sec>, key <weather|time|disk|network> [query], weather <city>, weather api, cmd <shell-command>. Any shell command message can auto-create a job."
      );
      return;
    }

    if (lower === "status") {
      const stats = jobsRef.current.reduce((acc, job) => {
        acc.total += 1;
        acc[job.status] = (acc[job.status] || 0) + 1;
        return acc;
      }, { total: 0, idle: 0, running: 0, complete: 0, failed: 0 });

      addChatMessage(
        "bot",
        `Status: total=${stats.total}, complete=${stats.complete || 0}, failed=${stats.failed || 0}, running=${stats.running || 0}, idle=${stats.idle || 0}`
      );
      return;
    }

    if (lower === "run all") {
      await runAllJobs();
      return;
    }

    const runMatch = text.match(/^run(?:\s+job)?\s+(\d+)$/i);
    if (runMatch) {
      const job = findJobByNumber(runMatch[1]);
      if (!job) {
        addChatMessage("bot", `Job ${runMatch[1]} does not exist.`);
        return;
      }
      await runJob(job.id);
      return;
    }

    const removeMatch = text.match(/^remove(?:\s+job)?\s+(\d+)$/i);
    if (removeMatch) {
      const job = findJobByNumber(removeMatch[1]);
      if (!job) {
        addChatMessage("bot", `Job ${removeMatch[1]} does not exist.`);
        return;
      }
      removeJob(job.id);
      return;
    }

    const clearMatch = text.match(/^clear(?:\s+job)?\s+(\d+)$/i);
    if (clearMatch) {
      const job = findJobByNumber(clearMatch[1]);
      if (!job) {
        addChatMessage("bot", `Job ${clearMatch[1]} does not exist.`);
        return;
      }
      updateJob(job.id, {
        output: "No output yet.",
        llmSummary: "No LLM summary yet.",
        llmHtml: "<div><p>No LLM HTML yet.</p></div>",
        status: "idle"
      });
      addChatMessage("bot", `${job.title} output and LLM result cleared.`);
      return;
    }

    const startAutoMatch = text.match(/^start\s+auto(?:\s+job)?\s+(\d+)(?:\s+(\d+))?$/i);
    if (startAutoMatch) {
      const job = findJobByNumber(startAutoMatch[1]);
      if (!job) {
        addChatMessage("bot", `Job ${startAutoMatch[1]} does not exist.`);
        return;
      }
      const intervalSec = startAutoMatch[2] ? toNumber(startAutoMatch[2], job.intervalSec || 5) : (job.intervalSec || 5);
      startAuto(job.id, intervalSec);
      return;
    }

    const stopAutoMatch = text.match(/^stop\s+auto(?:\s+job)?\s+(\d+)$/i);
    if (stopAutoMatch) {
      const job = findJobByNumber(stopAutoMatch[1]);
      if (!job) {
        addChatMessage("bot", `Job ${stopAutoMatch[1]} does not exist.`);
        return;
      }
      stopAuto(job.id);
      return;
    }

    const intervalMatch = text.match(/^set\s+interval(?:\s+job)?\s+(\d+)\s+(\d+)$/i);
    if (intervalMatch) {
      const job = findJobByNumber(intervalMatch[1]);
      if (!job) {
        addChatMessage("bot", `Job ${intervalMatch[1]} does not exist.`);
        return;
      }
      const intervalSec = Math.max(0, Math.floor(toNumber(intervalMatch[2], job.intervalSec || 0)));
      updateJob(job.id, { intervalSec });
      addChatMessage("bot", `${job.title} interval set to ${intervalSec} seconds.`);
      return;
    }

    const keyMatch = text.match(/^key\s+([a-zA-Z0-9_-]+)(?:\s+(.+))?$/i);
    if (keyMatch) {
      const key = keyMatch[1];
      const query = keyMatch[2] || "";
      await createKeyJob(key, query);
      return;
    }

    const commandPrefixMatch = text.match(/^(?:cmd|command)\s*[:\s]\s*(.+)$/i);
    if (commandPrefixMatch) {
      await createCommandJob(commandPrefixMatch[1]);
      return;
    }

    const weatherQuery = parseWeatherCommand(text);
    if (weatherQuery !== null) {
      await createKeyJob("weather", weatherQuery);
      return;
    }

    const createFileMatch = text.match(/create\s+(?:a\s+)?file(?:\s+name)?\s+([a-zA-Z0-9._-]+)/i);
    if (createFileMatch) {
      const fileName = createFileMatch[1];
      const safeFileName = fileName.replace(/[^a-zA-Z0-9._-]/g, "");
      const command = `python -c "from pathlib import Path; Path('${safeFileName}').touch(); print('created ${safeFileName}')"`;
      const created = createJob({
        title: `Create file: ${safeFileName}`,
        input: command,
        key: "file",
        intervalSec: 0,
        llmSummary: "No LLM summary yet."
      });
      await runJob(created.id, { silent: true });
      return;
    }

    if (/^echo\s+/i.test(text)) {
      await createCommandJob(text, { title: "Echo", key: "echo" });
      return;
    }

    if (looksLikeShellCommand(text)) {
      await createCommandJob(text);
      return;
    }

    addChatMessage(
      "bot",
      "To create a job from chat, send a shell command like: python hello.py, dir, curl https://example.com, use cmd <command>, or type weather <city>."
    );
  }, [
    addChatMessage,
    createCommandJob,
    createJob,
    createKeyJob,
    findJobByNumber,
    removeJob,
    runAllJobs,
    runJob,
    startAuto,
    stopAuto,
    updateJob
  ]);

  const onChatSubmit = useCallback(async (event) => {
    event.preventDefault();
    const text = chatInput.trim();
    if (!text) {
      return;
    }

    addChatMessage("user", text);
    setChatInput("");
    await handleChatCommand(text);
  }, [addChatMessage, chatInput, handleChatCommand]);

  const persistState = useCallback(async () => {
    const snapshot = {
      jobs: jobsRef.current.map((job) => ({
        id: job.id,
        title: job.title,
        input: job.input,
        extra: job.extra,
        key: job.key,
        intervalSec: job.intervalSec,
        status: job.status,
        output: job.output,
        llmSummary: job.llmSummary,
        llmHtml: job.llmHtml
      })),
      chat: [...chatRef.current],
      updatedAt: Date.now()
    };

    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(snapshot));
    } catch {
      // Ignore local storage quota errors.
    }

    try {
      await fetch(`${API_BASE}/state`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(snapshot)
      });
    } catch {
      // Local state is still available.
    }
  }, []);

  useEffect(() => {
    if (hydratingRef.current) {
      return undefined;
    }

    if (persistTimerRef.current) {
      window.clearTimeout(persistTimerRef.current);
    }

    persistTimerRef.current = window.setTimeout(() => {
      void persistState();
    }, 250);

    return undefined;
  }, [jobs, chat, persistState]);

  useEffect(() => {
    let cancelled = false;

    async function bootstrap() {
      let localState = null;
      let backendState = null;

      try {
        const raw = localStorage.getItem(STORAGE_KEY);
        localState = raw ? JSON.parse(raw) : null;
      } catch {
        localState = null;
      }

      try {
        const response = await fetch(`${API_BASE}/state`, { cache: "no-store" });
        if (response.ok) {
          backendState = await response.json();
        }
      } catch {
        backendState = null;
      }

      const safeLocal = normaliseState(localState || {});
      const safeBackend = normaliseState(backendState || {});
      const selected = safeBackend.updatedAt > safeLocal.updatedAt ? safeBackend : safeLocal;

      let hydratedJobs = selected.jobs;
      if (!hydratedJobs.length) {
        hydratedJobs = [
          buildDefaultJob(1, {}),
          buildDefaultJob(2, {})
        ];
      }

      let hydratedChat = selected.chat;
      if (!hydratedChat.length) {
        hydratedChat = [
          {
            role: "bot",
            text: "Welcome. Send any shell command in chat and I will create a new job box automatically.",
            ts: Date.now()
          },
          {
            role: "bot",
            text: "You can control jobs from chat too: run 1, start auto 1 5, stop auto 1, remove 1. Type help for all commands.",
            ts: Date.now() + 1
          }
        ];
      }

      if (cancelled) {
        return;
      }

      jobCounterRef.current = Math.max(selected.maxCounter, hydratedJobs.length, 2);
      setJobs(hydratedJobs);
      setChat(hydratedChat);
      hydratingRef.current = false;
    }

    void bootstrap();

    return () => {
      cancelled = true;

      autoTimersRef.current.forEach((timerId) => {
        window.clearInterval(timerId);
      });
      autoTimersRef.current.clear();

      streamsRef.current.forEach((stream) => {
        stream.close();
      });
      streamsRef.current.clear();

      if (persistTimerRef.current) {
        window.clearTimeout(persistTimerRef.current);
      }
    };
  }, []);

  const orderedJobs = useMemo(() => jobs, [jobs]);

  return (
    <main className="dashboard-shell">
      <section className="panel jobs-panel enter-up">
        <header className="panel-header">
          <div>
            <p className="eyebrow">React Operations Console</p>
            <h1>Live Command Dashboard</h1>
            <p className="subtext">
              Add jobs manually or by chat command, control execution from chat and job cards, and render LLM-generated HTML from CLI output.
            </p>
          </div>
          <div className="panel-actions">
            <button className="btn btn-accent" onClick={() => void runAllJobs()}>Run All Jobs</button>
            <button className="btn" onClick={() => createJob()}>Add Job Box</button>
            <button className="btn" onClick={() => void createKeyJob("time")}>Add Time Box</button>
          </div>
        </header>

        <div className="jobs-grid" aria-live="polite">
          {orderedJobs.map((job, index) => (
            <article className="job-card" key={job.id} style={{ "--card-delay": `${Math.min((index + 1) * 90, 520)}ms` }}>
              <header className="job-card-header">
                <div className="job-title-block">
                  <label className="field-label">Job Name</label>
                  <input
                    className="job-title-input"
                    type="text"
                    maxLength={40}
                    value={job.title}
                    onChange={(event) => updateJob(job.id, { title: event.target.value })}
                  />
                </div>
                <span className={`job-status status-${job.status}`}>{job.status[0].toUpperCase() + job.status.slice(1)}</span>
              </header>

              <div className="job-meta-grid">
                <div className="job-input-group">
                  <label className="field-label">Optional Info Key</label>
                  <input
                    className="job-extra-input"
                    type="text"
                    placeholder="weather, time, disk, network, custom"
                    value={job.key}
                    onChange={(event) => updateJob(job.id, { key: event.target.value })}
                  />
                </div>
                <div className="job-input-group">
                  <label className="field-label">Auto Refresh (sec)</label>
                  <input
                    className="job-extra-input"
                    type="number"
                    min="0"
                    step="1"
                    value={job.intervalSec}
                    onChange={(event) => updateJob(job.id, { intervalSec: Math.max(0, toNumber(event.target.value, 0)) })}
                  />
                </div>
              </div>

              <div className="job-input-group">
                <label className="field-label">Input Command</label>
                <textarea
                  className="job-main-input"
                  rows="4"
                  placeholder="Example: python hello.py"
                  value={job.input}
                  onChange={(event) => updateJob(job.id, { input: event.target.value })}
                />
              </div>

              <div className="job-input-group">
                <label className="field-label">Extra Arguments</label>
                <input
                  className="job-extra-input"
                  type="text"
                  placeholder="--flag value"
                  value={job.extra}
                  onChange={(event) => updateJob(job.id, { extra: event.target.value })}
                />
              </div>

              <div className="job-actions">
                <button className="btn btn-small" type="button" disabled={job.running} onClick={() => void runJob(job.id)}>Execute</button>
                <button className="btn btn-small btn-muted" type="button" onClick={() => startAuto(job.id, job.intervalSec || 5)}>Start Auto</button>
                <button className="btn btn-small btn-muted" type="button" onClick={() => stopAuto(job.id)}>Stop Auto</button>
                <button
                  className="btn btn-small btn-muted"
                  type="button"
                  onClick={() => updateJob(job.id, {
                    output: "No output yet.",
                    llmSummary: "No LLM summary yet.",
                    llmHtml: "<div><p>No LLM HTML yet.</p></div>",
                    status: "idle"
                  })}
                >
                  Clear
                </button>
                <button className="btn btn-small btn-ghost" type="button" onClick={() => removeJob(job.id)}>Remove</button>
              </div>

              <label className="field-label">Live Output</label>
              <pre className="job-output">{job.output || "No output yet."}</pre>

              <label className="field-label">LLM Insight</label>
              <pre className="job-output llm-output">{job.llmSummary || "No LLM summary yet."}</pre>

              <label className="field-label">LLM HTML Code</label>
              <pre className="job-output llm-output html-code">{job.llmHtml || "<div><p>No LLM HTML yet.</p></div>"}</pre>

              <label className="field-label">Rendered HTML</label>
              <div className="html-preview">
                <iframe
                  className="html-preview-frame"
                  title={`llm-preview-${job.id}`}
                  sandbox="allow-forms allow-popups"
                  srcDoc={job.llmHtml || "<div><p>No LLM HTML yet.</p></div>"}
                />
              </div>
            </article>
          ))}
        </div>
      </section>

      <aside className="panel chat-panel enter-right">
        <header className="chat-header">
          <div>
            <p className="eyebrow">Assistant</p>
            <h2>Interactive Chat</h2>
          </div>
          <div className="presence">
            <span className="dot"></span>
            Online
          </div>
        </header>

        <div className="chat-log" aria-live="polite">
          {chat.map((message, idx) => (
            <div key={`${message.ts}-${idx}`} className={`chat-message ${message.role}`}>
              {message.text}
            </div>
          ))}
        </div>

        <form className="chat-form" onSubmit={onChatSubmit}>
          <input
            id="chat-input"
            type="text"
            value={chatInput}
            onChange={(event) => setChatInput(event.target.value)}
            placeholder="Type a shell command to create job, or: run 1, start auto 1 5"
            autoComplete="off"
            required
          />
          <button type="submit" className="btn btn-accent">Send</button>
        </form>

        <p className="chat-help">Quick commands: help, status, run &lt;n&gt;, remove &lt;n&gt;, start auto &lt;n&gt; [sec], stop auto &lt;n&gt;, set interval &lt;n&gt; &lt;sec&gt;</p>
      </aside>
    </main>
  );
}

ReactDOM.createRoot(document.getElementById("root")).render(<App />);
