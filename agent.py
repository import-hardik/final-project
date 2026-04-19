import json
import os
import re
import subprocess
import time
import inquirer
from openai import OpenAI, RateLimitError
from dotenv import load_dotenv
from tools import TOOL_SCHEMAS, execute_tool, teardown, todo

load_dotenv()

_LLM_PROVIDER = os.getenv("LLM", "openai").strip().lower()

if _LLM_PROVIDER == "gemini":
    client = OpenAI(
        api_key=os.getenv("GEMINI_API_KEY"),
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
    )
    MODEL = "gemini-2.0-flash-lite"
else:
    client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))
    MODEL = "gpt-4o-mini"

MAX_CONSEC_FAILURES = 3

FLOWS_FILE   = os.path.join(os.path.dirname(__file__), "flows.txt")
SCRIPTS_INDEX = os.path.join(os.path.dirname(__file__), "scripts", "index.txt")


def _print_token_bar(tokens_in: int, tokens_out: int) -> None:
    total = tokens_in + tokens_out
    print(f"\n  \033[2m[ tokens  in:{tokens_in:,}  out:{tokens_out:,}  total:{total:,} ]\033[0m")


def _chat_create(*args, **kwargs):
    """Wraps client.chat.completions.create with exponential-backoff retry for 429s."""
    delay = 10
    for attempt in range(4):
        try:
            return client.chat.completions.create(*args, **kwargs)
        except RateLimitError as e:
            if attempt == 3:
                raise
            print(f"\n  [RATE LIMIT] Waiting {delay}s before retry ({attempt + 1}/3)...")
            time.sleep(delay)
            delay *= 2

BASE_SYSTEM_PROMPT = """You are an autonomous agent that completes tasks by reasoning step-by-step and taking actions.

You follow the ReAct pattern strictly:
  1. Write ONE short sentence of reasoning before every tool call. State what you are trying to find out and why. No more than one sentence.
  2. Call exactly ONE tool per step. Never batch multiple tool calls.
  3. After seeing the tool output, write one sentence about what it means, then call the next tool.
  4. Repeat until the task is done.
  5. Call final_answer once the task is fully complete.

Rules:
- Always write one reasoning sentence before acting. Never skip it.
- Call only ONE tool per response. If you need to run multiple commands, run them one at a time across separate steps.
- If a command fails, analyze the error and try a corrected approach.
- Do not guess. Run a command to check first.
- NEVER stop to ask the user a question. Gather missing information yourself using run_command. If the task is truly complete or impossible, call final_answer.
- Call final_answer THE MOMENT you have the answer. Do not keep running commands or marking todo items after the answer is known. The todo list tracks your plan, not a checklist you must fully exhaust.
- NEVER create files, directories, or modify anything unless the user explicitly asked you to. If a file or directory does not exist, report that — do not create it.
- Read task intent carefully. "list content of agent_test" means read or list an existing thing — not create it.
- When only the most recent output matters, use tail -n 20 instead of cat. Never dump an entire log or output file.
- For network capture always write to a .pcap file first, then run read-only analysis commands against it. Never analyse a live capture stream directly.
- Always pipe long command output through head -20 or head -30 to limit what is returned. Never let unbounded output flood the context.

Command efficiency rules (read before every run_command):
- Prefer SPEED. Use flags like -T4, --timeout, -q, --no-pager, or any option that reduces wait time. Pick the fastest tool or subcommand that still gives the needed answer.
- Before writing a command, check if the tool has a built-in subcommand or flag that already does what you need. Never use an external tool if a built-in covers it.
- Combine related lookups into a single shell one-liner using pipes, awk, or loops rather than calling run_command once per item. For example batch all hosts in one for-loop instead of one command per host.
- Only split into multiple run_command calls when the output of one genuinely determines which command to run next.
- Before installing any tool, exhaust built-in alternatives first. The order is: (1) curl — supports HTTP, HTTPS, FTP, SFTP, SMTP, LDAP and more; (2) python3 — use urllib/socket/subprocess for anything curl can't reach; (3) nc (netcat) — raw TCP/UDP; (4) ssh/scp — remote file access. Only reach for brew/apt after all four are ruled out.

Timeout rules (MANDATORY — you must always set timeout):
- You MUST always pass the timeout parameter on every run_command call. Never omit it.
- Before calling, estimate how long the command will realistically take, then set timeout to 1.5× that estimate.
- Reference estimates: echo/ls/which → 5s | host/dig/ping → 10s | curl/wget → 20s | nmap top-ports → 60s | nmap -p- single host → 300s | brew install → 180s | compilation → 300s | tshark capture (use the duration + 15s buffer).
- When in doubt, err on the side of a longer timeout rather than a shorter one — a timed-out command wastes a full step.

Script vs CLI rules:
- For quick tasks (estimated < 30s): use run_command directly.
- For long or complex tasks (estimated > 30s, multi-step parsing, or likely to be repeated): use create_script to write a Python script in scripts/, then run it with run_command.
- Before creating any script, call read_file on scripts/index.txt to check if one already exists. If a matching script is listed, run it directly — never recreate it.
- Scripts MUST: (1) use argparse for all inputs, (2) print a single JSON object to stdout, (3) handle errors by printing {"error": "..."} and exiting with code 1.
- After create_script, immediately run the script with run_command and use the JSON output for reasoning.

Network scan rules (MANDATORY):
- NEVER use nmap -p- (all 65535 ports) on a subnet (e.g. 192.168.1.0/24) or on multiple hosts at once. It takes hours and is forbidden.
- For network-wide audits always use --top-ports 100. Only use -p- on a single specific host when the user explicitly asks for a full port scan.
- Prefer nmap -sn (ping scan) to discover live hosts first, then nmap --top-ports 100 on discovered IPs.
"""

# ---------------------------------------------------------------------------
# Improvement 2: Environment snapshot
# Probes the system once at startup and caches the result.
# Injected into every system prompt so the agent knows OS, shell, tools,
# and CWD without wasting steps discovering them mid-task.
# ---------------------------------------------------------------------------

_env_snapshot: str = ""

def _build_env_snapshot() -> str:
    probe = (
        "echo OS:$(uname -s)-$(uname -r)-$(uname -m); "
        "echo CWD:$(pwd); "
        "echo SHELL:$SHELL; "
        "echo BREW:$(which brew 2>/dev/null || echo not_found); "
        "echo PYTHON:$(which python3 2>/dev/null || echo not_found); "
        "echo NODE:$(which node 2>/dev/null || echo not_found); "
        "echo GIT:$(which git 2>/dev/null || echo not_found); "
        "echo CURL:$(which curl 2>/dev/null || echo not_found); "
        "echo CMAKE:$(which cmake 2>/dev/null || echo not_found)"
    )
    try:
        out = subprocess.check_output(probe, shell=True, text=True, timeout=5).strip()
        return out
    except Exception:
        return ""


def get_env_snapshot() -> str:
    global _env_snapshot
    if not _env_snapshot:
        _env_snapshot = _build_env_snapshot()
    return _env_snapshot


# ---------------------------------------------------------------------------
# Improvement 4: Smart flow injection
# Parses flows.txt and matches the user goal against FLOW names using
# keyword overlap. Only injects the RULES block + the best-matching flow,
# not the entire file. Cuts system prompt size on average by 60%.
# ---------------------------------------------------------------------------

def _load_flows() -> str:
    if not os.path.exists(FLOWS_FILE):
        return ""
    with open(FLOWS_FILE, "r", encoding="utf-8") as f:
        return f.read().strip()


def _select_flow(goal: str, flows_text: str) -> str:
    if not flows_text:
        return ""

    lines = flows_text.splitlines()
    rules_lines = []
    flow_blocks = {}  # name -> lines
    current_flow = None

    for line in lines:
        if line.startswith("FLOW:"):
            current_flow = line[5:].strip().lower()
            flow_blocks[current_flow] = [line]
        elif current_flow:
            flow_blocks[current_flow].append(line)
        else:
            rules_lines.append(line)

    rules_block = "\n".join(rules_lines).strip()

    # Score each flow by how many words in its name appear in the goal
    goal_words = set(re.findall(r'\w+', goal.lower()))
    scores = {}
    for name, block_lines in flow_blocks.items():
        flow_words = set(re.findall(r'\w+', name))
        scores[name] = len(flow_words & goal_words)

    sorted_flows = sorted(scores.items(), key=lambda x: x[1], reverse=True)
    best_flow   = sorted_flows[0][0]  if sorted_flows and sorted_flows[0][1] > 0 else None
    second_flow = sorted_flows[1][0]  if len(sorted_flows) > 1 and sorted_flows[1][1] > 0 else None

    # Always include "anything else" as fallback if nothing matched well
    if not best_flow or scores.get(best_flow, 0) == 0:
        best_flow = next((n for n in flow_blocks if "anything" in n or "fallback" in n or "default" in n), None)
        second_flow = None

    parts = [rules_block] if rules_block else []
    if best_flow and best_flow in flow_blocks:
        parts.append("\n".join(flow_blocks[best_flow]))

    # Inject second-best flow when the task is complex (both flows scored ≥2)
    if second_flow and second_flow in flow_blocks and scores.get(second_flow, 0) >= 2 and second_flow != best_flow:
        parts.append("\n".join(flow_blocks[second_flow]))

    # Always include install flow if goal mentions install/build/compile/setup
    install_keywords = {"install", "build", "compile", "setup", "download", "source"}
    if install_keywords & goal_words:
        install_flow = next((n for n in flow_blocks if "install" in n or "package" in n), None)
        if install_flow and install_flow not in (best_flow, second_flow):
            parts.append("\n".join(flow_blocks[install_flow]))

    return "\n\n".join(parts)


def _load_script_index() -> str:
    if not os.path.exists(SCRIPTS_INDEX):
        return ""
    with open(SCRIPTS_INDEX, "r", encoding="utf-8") as f:
        return f.read().strip()


def _build_system_prompt(goal: str = "") -> str:
    flows_text = _load_flows()
    selected = _select_flow(goal, flows_text)
    env = get_env_snapshot()
    script_index = _load_script_index()

    prompt = BASE_SYSTEM_PROMPT
    if env:
        prompt += f"\n\nEnvironment (do not re-probe these):\n{env}"
    if script_index:
        prompt += f"\n\nAvailable reusable scripts (check before writing new ones):\n{script_index}"
    if selected:
        prompt += f"\n\nBehavior rules and flow for this task:\n{selected}"
    return prompt


# ---------------------------------------------------------------------------
# Improvement 6: Error classification
# Classifies a failed command by exit code and stderr pattern before
# injecting the healing prompt. Gives the LLM targeted guidance instead
# of a generic "it failed, try again" message.
# ---------------------------------------------------------------------------

def _classify_error(exit_code: int, stderr: str, stdout: str) -> tuple:
    s = (stderr + stdout).lower()

    if exit_code == 127 or "command not found" in s or "no such file or directory" in s:
        return "COMMAND_NOT_FOUND", "The binary or script does not exist at the path called. Find the correct path with `which` or install the tool first."

    if "permission denied" in s or exit_code == 126:
        return "PERMISSION_DENIED", "The file exists but the agent lacks execute or write permission. Try `chmod +x <file>` or run with sudo if appropriate."

    if "no such file or directory" in s:
        return "MISSING_FILE", "A required file or directory does not exist. Check the path or create it first."

    if "already exists" in s or "is not empty" in s:
        return "ALREADY_EXISTS", "Target already exists. Check if the operation is already complete or remove the existing item first."

    if any(x in s for x in ["network", "connection refused", "could not resolve", "timed out", "curl: (6)", "curl: (7)"]):
        return "NETWORK_ERROR", "A network operation failed. Check connectivity, verify the URL is correct, and try an alternative mirror or download method."

    if "syntax error" in s or "parse error" in s or "unexpected" in s:
        return "SYNTAX_ERROR", "The command or script has a syntax error. Read the exact line number from the error and fix it before re-running."

    if "not found" in s and ("package" in s or "formula" in s or "module" in s):
        return "PACKAGE_NOT_FOUND", "The package name is not found in the package manager. Check the exact package name or try an alternative manager."

    if exit_code == 1:
        return "GENERAL_FAILURE", "The command exited with a generic failure. Read the full stderr carefully — the cause is in the output."

    return "UNKNOWN_ERROR", f"Unexpected exit code {exit_code}. Analyze the full output before choosing the next action."


def _healing_prompt(exit_code: int, stderr: str, stdout: str) -> str:
    error_type, guidance = _classify_error(exit_code, stderr, stdout)
    stderr_snippet = stderr.strip()[:300] or stdout.strip()[:300]
    return (
        f"Command failed.\n"
        f"Error type: {error_type}\n"
        f"Guidance: {guidance}\n"
        f"Output: {stderr_snippet}\n\n"
        "Before your next tool call:\n"
        "1. State in one sentence exactly why this failed.\n"
        "2. State what you will try instead and why it addresses the root cause.\n"
        "Do NOT call final_answer unless every reasonable alternative has been tried."
    )


# ---------------------------------------------------------------------------
# Mid-command health check
# ---------------------------------------------------------------------------

def _make_health_check_fn(command: str):
    """Returns a callback passed to runner.run(). Called every 5 s with the
    last ~2 s of live output. Makes a fast non-streaming LLM call to decide
    whether to continue, kill, or extend the timeout."""
    def check(elapsed: float, timeout: float, remaining: float, recent_output: str) -> dict:
        print(
            f"\n  \033[35m[HEALTH @ {elapsed:.0f}s/{timeout:.0f}s]\033[0m "
            f"checking with LLM...",
            flush=True,
        )
        try:
            resp = _chat_create(
                model=MODEL,
                stream=False,
                messages=[
                    {
                        "role": "system",
                        "content": "You monitor a running shell command. Reply with JSON only — no other text.",
                    },
                    {
                        "role": "user",
                        "content": (
                            f"Command: {command}\n"
                            f"Running {elapsed:.0f}s of {timeout:.0f}s (remaining: {remaining:.0f}s)\n"
                            f"Last ~2 s of output:\n{recent_output}\n\n"
                            "Reply with exactly one JSON object:\n"
                            '{"action":"continue"}           — still running, keep waiting\n'
                            '{"action":"complete"}           — output shows command finished (e.g. "Nmap done", "scan complete", clean summary/exit line)\n'
                            '{"action":"kill"}               — stuck, hung, or producing wrong output\n'
                            '{"action":"extend","seconds":N} — working but needs N more seconds'
                        ),
                    },
                ],
            )
            raw = resp.choices[0].message.content.strip()
            m = re.search(r'\{[^}]+\}', raw, re.DOTALL)
            decision = json.loads(m.group()) if m else {"action": "continue"}
        except Exception:
            decision = {"action": "continue"}

        action = decision.get("action", "continue")
        if action == "kill":
            print("  \033[31m→ KILL\033[0m — LLM says stop", flush=True)
        elif action == "complete":
            print("  \033[32m→ COMPLETE\033[0m — LLM detected command finished", flush=True)
        elif action == "extend":
            extra = decision.get("seconds", 60)
            print(f"  \033[32m→ EXTEND +{extra}s\033[0m", flush=True)
        else:
            print("  \033[32m→ CONTINUE\033[0m", flush=True)
        return decision

    return check


# ---------------------------------------------------------------------------
# Helper utilities
# ---------------------------------------------------------------------------

def _print_divider(char="-", width=60):
    print(char * width)


def _truncate_tool_content(content: str, limit: int = 1000) -> str:
    if len(content) <= limit * 2:
        return content
    return content[:limit] + f"\n...[{len(content) - limit * 2} chars truncated]...\n" + content[-limit:]


def _compress_history(messages: list) -> list:
    tool_indices = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
    stale = set(tool_indices[:-2])
    compressed = []
    for i, msg in enumerate(messages):
        if i in stale:
            content = msg["content"]
            if len(content) > 300:
                msg = {**msg, "content": content[:300] + " ...[truncated]"}
        compressed.append(msg)
    return compressed


# ---------------------------------------------------------------------------
# Improvement 5: Planning phase
# Before the ReAct loop starts, a single non-streaming LLM call generates
# a structured plan with explicit decision branches. The plan is printed,
# used to pre-populate the todo list, and injected into the first message
# so the agent executes the plan rather than improvising.
# ---------------------------------------------------------------------------

def _plan_task(goal: str, system_prompt: str) -> list:
    response = _chat_create(
        model=MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": (
                    f"Task: {goal}\n\n"
                    "Produce a minimal numbered plan to complete this task. Rules:\n"
                    "- Match plan length to task complexity. Simple read/check/list tasks need 1-3 steps. Complex multi-phase tasks (e.g. network audit, multi-step installs) may need up to 10.\n"
                    "- Stop as soon as the answer is obtained. Do not add verification, cleanup, or summary steps unless the task requires them.\n"
                    "- For any step that might fail, add: 'IF FAILS: <one alternative action>'.\n"
                    "- NEVER include steps that create, modify, or delete things unless the task explicitly asks for it.\n"
                    "- Return ONLY the numbered list. No preamble. Maximum 10 steps."
                )
            }
        ]
    )
    raw = response.choices[0].message.content.strip()

    # Parse the numbered list into steps
    steps = []
    for line in raw.splitlines():
        line = line.strip()
        if re.match(r'^\d+\.', line):
            steps.append(re.sub(r'^\d+\.\s*', '', line))
        elif line.lower().startswith("if fails:") and steps:
            steps[-1] += f" | FALLBACK: {line[9:].strip()}"
    return steps, raw


# ---------------------------------------------------------------------------
# Improvement 7: Session history summarisation
# After each task, the full exchange is summarised into a compact block
# so that growing session context does not inflate token cost for future tasks.
# ---------------------------------------------------------------------------

def _summarise_session(prior: list, goal: str, task_answer: str) -> list:
    if not prior and not task_answer:
        return []
    if not prior:
        # First task — return a minimal summary as a single assistant message
        summary = f"Previously completed: {goal} | Result: {task_answer}"
        return [{"role": "assistant", "content": summary}]

    # Build full exchange for summarisation
    exchange = prior + [{"role": "assistant", "content": f"Task completed: {goal}. Answer: {task_answer}"}]
    response = _chat_create(
        model=MODEL,
        messages=[
            {"role": "system", "content": "Summarise the following agent session history into 3-5 bullet points capturing: what tasks were done, key findings, and any important state (installed tools, created files, discovered IPs, etc). Be specific. No preamble."},
            {"role": "user", "content": json.dumps([{"role": m["role"], "content": str(m.get("content", ""))[:200]} for m in exchange])}
        ]
    )
    summary_text = response.choices[0].message.content.strip()
    return [{"role": "assistant", "content": f"Session context:\n{summary_text}"}]




# ---------------------------------------------------------------------------
# Main agent loop
# ---------------------------------------------------------------------------

def run_agent(goal: str, session_history: list = None) -> list:
    prior = session_history or []
    system_prompt = _build_system_prompt(goal)

    # Improvement 5: planning phase
    plan_steps, plan_raw = _plan_task(goal, system_prompt)
    print()
    _print_divider("=")
    print(f"  TASK: {goal}")
    _print_divider("-")
    print("  PLAN:")
    for line in plan_raw.splitlines():
        print(f"    {line}")
    _print_divider("=")

    messages = [
        {"role": "system", "content": system_prompt},
        *prior,
        {
            "role": "user",
            "content": (
                f"{goal}\n\n"
                f"Agreed plan:\n{plan_raw}\n\n"
                "Execute this plan step by step. Start by calling create_todo with the plan steps, then work through each one."
            )
        }
    ]

    total_tokens_in      = 0
    total_tokens_out     = 0
    auto_approve         = False
    task_answer          = None
    user_instructions    = []
    consecutive_failures = 0
    todo.reset()

    # Pre-populate todo from plan
    if plan_steps:
        todo.create(plan_steps)

    try:
        iteration = 0
        while True:
            iteration += 1
            failure_tag = f"  [{consecutive_failures} failure(s)]" if consecutive_failures else ""
            print(f"\n  Step {iteration}{failure_tag}")
            _print_divider()

            reasoning_text   = ""
            tool_calls_accum = []
            in_reasoning     = False

            try:
                # ── LLM streaming ─────────────────────────────────────
                stream = _chat_create(
                    model=MODEL,
                    messages=_compress_history(messages),
                    tools=TOOL_SCHEMAS,
                    tool_choice="auto",
                    stream=True,
                    stream_options={"include_usage": True}
                )
                for chunk in stream:
                    if chunk.usage:
                        total_tokens_in  += chunk.usage.prompt_tokens
                        total_tokens_out += chunk.usage.completion_tokens
                    if not chunk.choices:
                        continue
                    delta = chunk.choices[0].delta
                    if delta.content:
                        if not in_reasoning:
                            print("\n  [REASONING]\n  ", end="", flush=True)
                            in_reasoning = True
                        print(delta.content.replace("\n", "\n  "), end="", flush=True)
                        reasoning_text += delta.content
                    if delta.tool_calls:
                        for tc_chunk in delta.tool_calls:
                            idx = tc_chunk.index
                            while len(tool_calls_accum) <= idx:
                                tool_calls_accum.append({"id": "", "type": "function", "function": {"name": "", "arguments": ""}})
                            if tc_chunk.id:
                                tool_calls_accum[idx]["id"] += tc_chunk.id
                            if tc_chunk.function and tc_chunk.function.name:
                                tool_calls_accum[idx]["function"]["name"] += tc_chunk.function.name
                            if tc_chunk.function and tc_chunk.function.arguments:
                                tool_calls_accum[idx]["function"]["arguments"] += tc_chunk.function.arguments
                if in_reasoning:
                    print()

                # ── Build assistant message ────────────────────────────
                if len(tool_calls_accum) > 1:
                    tool_calls_accum = tool_calls_accum[:1]
                assistant_msg = {"role": "assistant", "content": reasoning_text}
                if tool_calls_accum:
                    assistant_msg["tool_calls"] = [
                        {"id": tc["id"], "type": "function", "function": {"name": tc["function"]["name"], "arguments": tc["function"]["arguments"]}}
                        for tc in tool_calls_accum
                    ]
                messages.append(assistant_msg)

                if not tool_calls_accum:
                    _print_token_bar(total_tokens_in, total_tokens_out)
                    text = reasoning_text.strip()
                    if text and re.search(
                        r"\bI will\b|\bI'll\b|\bLet me\b|\bNext[,\s]|\bI need to\b"
                        r"|\bI should\b|\bI am going to\b|\bI can try\b|\bI'll try\b",
                        text, re.IGNORECASE
                    ):
                        # LLM described its next action in text but forgot to call the tool — nudge it
                        print("\n  [NUDGE] Plan detected with no tool call — prompting agent to act.")
                        messages.append({
                            "role": "user",
                            "content": "You described what you want to do but did not call any tool. Execute that step now by calling the appropriate tool."
                        })
                        continue
                    elif text:
                        # Genuine conversational answer (e.g. "What is X?" → "X is ...")
                        task_answer = text
                        print(f"\n  [AGENT RESPONSE]\n  {text}")
                    else:
                        print("\n  [AGENT] No tool called. Stopping.")
                    break

                # ── Execute tool ───────────────────────────────────────
                done = False
                for tc in tool_calls_accum:
                    tool_name = tc["function"]["name"]
                    try:
                        tool_args = json.loads(tc["function"]["arguments"])
                    except json.JSONDecodeError:
                        tool_args = {}

                    print(f"\n  [ACTION]  {tool_name}")
                    print(f"  [INPUT]")
                    for key, val in tool_args.items():
                        val_str = str(val)
                        if len(val_str) > 300:
                            val_str = val_str[:300] + "... (truncated)"
                        print(f"    {key}: {val_str}")

                    needs_permission = tool_name in ("run_command", "write_file", "run_interactive_command")
                    observation_override = None

                    if needs_permission and reasoning_text:
                        intent = reasoning_text.strip().splitlines()[0][:120]
                        print(f"\n  [AGENT] {intent}")

                    if needs_permission and not auto_approve:
                        print()
                        choice = inquirer.list_input(
                            "Agent wants to run this — what do you want to do?",
                            choices=["Run", "Skip", "Allow all", "Give instruction"]
                        )
                        if choice == "Allow all":
                            auto_approve = True
                            print("  All future commands will run without asking.")
                        elif choice == "Skip":
                            observation_override = "User declined to run this. Choose a different approach."
                            print("  Skipped.")
                        elif choice == "Give instruction":
                            instruction = inquirer.text("Your instruction to the agent")
                            user_instructions.append(instruction)
                            observation_override = f"User did not allow this action and gave the following instruction: {instruction}. Adjust your plan accordingly."
                            print("  Instruction recorded. Agent will re-plan.")

                    if observation_override is not None:
                        messages.append({"role": "tool", "tool_call_id": tc["id"], "content": observation_override})
                        continue

                    hc_fn = _make_health_check_fn(tool_args.get("command", "")) if tool_name == "run_command" else None
                    result = execute_tool(tool_name, tool_args, health_check_fn=hc_fn)

                    print(f"\n  [OUTPUT]")
                    result_str = json.dumps(result, indent=4)
                    if len(result_str) > 1000:
                        print(f"  {result_str[:1000]}")
                        print(f"  ... (output truncated in display, full result sent to LLM)")
                    else:
                        for line in result_str.splitlines():
                            print(f"  {line}")

                    messages.append({
                        "role": "tool",
                        "tool_call_id": tc["id"],
                        "content": _truncate_tool_content(json.dumps(result))
                    })

                    if tool_name in ("run_command", "run_interactive_command") and result.get("exit_code", 0) not in (0, -1):
                        consecutive_failures += 1
                        messages.append({
                            "role": "user",
                            "content": _healing_prompt(result["exit_code"], result.get("stderr", ""), result.get("stdout", ""))
                        })
                    elif tool_name in ("run_command", "run_interactive_command"):
                        consecutive_failures = 0
                    elif tool_name == "hand_off_to_user":
                        consecutive_failures = 0

                    if tool_name == "final_answer":
                        task_answer = result["answer"]
                        done = True
                        break

                if todo.has_items():
                    print()
                    print(todo.display())

                _print_token_bar(total_tokens_in, total_tokens_out)

                if done:
                    break

                # ── Consecutive-failure checkpoint ─────────────────────
                if consecutive_failures >= MAX_CONSEC_FAILURES:
                    print()
                    choice = inquirer.list_input(
                        f"Checkpoint ({consecutive_failures} commands failed in a row). Continue?",
                        choices=["Yes, keep going", "No, stop here", "Give instruction", "Generate response with current data"]
                    )
                    if choice == "No, stop here":
                        print("  Stopped by user.")
                        break
                    elif choice == "Give instruction":
                        instruction = inquirer.text("Your instruction")
                        user_instructions.append(instruction)
                        messages.append({"role": "user", "content": f"User instruction: {instruction}. Adjust your plan accordingly."})
                        consecutive_failures = 0
                    elif choice == "Generate response with current data":
                        messages.append({"role": "user", "content": "Based on all data collected so far, compile the findings and call final_answer now with a complete summary. Do not run any more commands."})
                        consecutive_failures = 0

            except KeyboardInterrupt:
                if in_reasoning:
                    print()
                # Pop any incomplete assistant message (tool call without a response)
                if messages and messages[-1].get("role") == "assistant" and messages[-1].get("tool_calls"):
                    messages.pop()
                print("\n  [Ctrl+C]")
                _print_token_bar(total_tokens_in, total_tokens_out)
                try:
                    choice = inquirer.list_input(
                        "Interrupted — what do you want to do?",
                        choices=["Keep going", "Stop here", "Give instruction", "Generate response with current data"]
                    )
                except KeyboardInterrupt:
                    break
                if choice == "Stop here":
                    break
                elif choice == "Give instruction":
                    try:
                        instruction = inquirer.text("Your instruction")
                    except KeyboardInterrupt:
                        break
                    user_instructions.append(instruction)
                    messages.append({"role": "user", "content": f"User instruction: {instruction}. Adjust your plan accordingly."})
                    consecutive_failures = 0
                elif choice == "Generate response with current data":
                    messages.append({"role": "user", "content": "Based on all data collected so far, compile the findings and call final_answer now with a complete summary. Do not run any more commands."})
                # "Keep going" → next iteration

    finally:
        teardown()

        if task_answer:
            print()
            _print_divider("=")
            print(f"  TASK:   {goal}")
            print()
            print("  ANSWER:")
            for line in task_answer.splitlines():
                print(f"    {line}")
            _print_divider("=")
        else:
            print("\n  [AGENT] Task ended without a final answer.")

        print()
        _print_divider()
        print(f"  Tokens in:  {total_tokens_in}")
        print(f"  Tokens out: {total_tokens_out}")
        print(f"  Total:      {total_tokens_in + total_tokens_out}")
        _print_divider()

    # Improvement 7: summarise session before returning
    new_messages = messages[1 + len(prior):]
    full_history = prior + new_messages
    return _summarise_session(full_history, goal, task_answer or "incomplete")
