import json
import os
import re
import subprocess
import inquirer
from openai import OpenAI
from dotenv import load_dotenv
from tools import TOOL_SCHEMAS, execute_tool, teardown, todo

load_dotenv()

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY", "").strip()
GEMINI_BASE_URL = os.getenv(
    "GEMINI_BASE_URL",
    "https://generativelanguage.googleapis.com/v1beta/openai/"
).strip()
MODEL = os.getenv("GEMINI_MODEL", "gemini-2.0-flash").strip()

if not GEMINI_API_KEY:
    raise RuntimeError(
        "GEMINI_API_KEY is missing. Set it in .env or your environment before running the agent."
    )

client = OpenAI(api_key=GEMINI_API_KEY, base_url=GEMINI_BASE_URL)

MAX_ITERATIONS        = 20
CHECKPOINT_EVERY      = 5
MAX_CONSEC_FAILURES   = 3

FLOWS_FILE = os.path.join(os.path.dirname(__file__), "flows.txt")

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
    best_flow = None
    best_score = 0
    for name, block_lines in flow_blocks.items():
        flow_words = set(re.findall(r'\w+', name))
        score = len(flow_words & goal_words)
        if score > best_score:
            best_score = score
            best_flow = name

    # Always include "anything else" as fallback if nothing matched well
    if best_score == 0:
        best_flow = next((n for n in flow_blocks if "anything" in n or "fallback" in n or "default" in n), None)

    parts = [rules_block] if rules_block else []
    if best_flow and best_flow in flow_blocks:
        parts.append("\n".join(flow_blocks[best_flow]))
    # Always include install flow if goal mentions install/build/compile/setup
    install_keywords = {"install", "build", "compile", "setup", "download", "source"}
    if install_keywords & goal_words:
        install_flow = next((n for n in flow_blocks if "install" in n or "package" in n), None)
        if install_flow and install_flow != best_flow:
            parts.append("\n".join(flow_blocks[install_flow]))

    return "\n\n".join(parts)


def _build_system_prompt(goal: str = "") -> str:
    flows_text = _load_flows()
    selected = _select_flow(goal, flows_text)
    env = get_env_snapshot()

    prompt = BASE_SYSTEM_PROMPT
    if env:
        prompt += f"\n\nEnvironment (do not re-probe these):\n{env}"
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


def _create_streaming_completion(messages: list):
    """
    Start a streaming completion with small compatibility fallbacks for
    Gemini's OpenAI-compatible API behavior differences.
    """
    variants = [
        {"tool_choice": "required", "stream_options": {"include_usage": True}},
        {"tool_choice": "required"},
        {"tool_choice": "auto"}
    ]

    last_error = None
    for variant in variants:
        try:
            return client.chat.completions.create(
                model=MODEL,
                messages=messages,
                tools=TOOL_SCHEMAS,
                stream=True,
                **variant
            )
        except Exception as exc:
            last_error = exc
            message = str(exc).lower()
            # Auth/quota errors are terminal and should not be retried blindly.
            if any(token in message for token in ["api key", "unauthorized", "permission", "quota", "429"]):
                raise

    raise last_error if last_error else RuntimeError("Failed to start streaming completion.")


# ---------------------------------------------------------------------------
# Improvement 5: Planning phase
# Before the ReAct loop starts, a single non-streaming LLM call generates
# a structured plan with explicit decision branches. The plan is printed,
# used to pre-populate the todo list, and injected into the first message
# so the agent executes the plan rather than improvising.
# ---------------------------------------------------------------------------

def _plan_task(goal: str, system_prompt: str) -> list:
    response = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": (
                    f"Task: {goal}\n\n"
                    "Produce a minimal numbered plan to complete this task. Rules:\n"
                    "- Match plan length to task complexity. Simple read/check/list tasks need 1-3 steps. Only complex multi-phase tasks need more.\n"
                    "- Stop as soon as the answer is obtained. Do not add verification, cleanup, or summary steps unless the task requires them.\n"
                    "- For any step that might fail, add: 'IF FAILS: <one alternative action>'.\n"
                    "- NEVER include steps that create, modify, or delete things unless the task explicitly asks for it.\n"
                    "- Return ONLY the numbered list. No preamble. Maximum 5 steps."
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
    response = client.chat.completions.create(
        model=MODEL,
        messages=[
            {"role": "system", "content": "Summarise the following agent session history into 3-5 bullet points capturing: what tasks were done, key findings, and any important state (installed tools, created files, discovered IPs, etc). Be specific. No preamble."},
            {"role": "user", "content": json.dumps([{"role": m["role"], "content": str(m.get("content", ""))[:200]} for m in exchange])}
        ]
    )
    summary_text = response.choices[0].message.content.strip()
    return [{"role": "assistant", "content": f"Session context:\n{summary_text}"}]


# ---------------------------------------------------------------------------
# Final review
# ---------------------------------------------------------------------------

def _final_review(goal: str, messages: list, task_answer: str, tool_call_log: list, user_instructions: list) -> tuple:
    method_block = "\n".join(f"  {i+1}. {entry}" for i, entry in enumerate(tool_call_log)) or "  none"
    instructions_block = "\n".join(f"  - {ins}" for ins in user_instructions) or "  none"

    review_messages = [
        {"role": "system", "content": "You are reviewing a completed agent task. Be concise and structured."},
        *_compress_history(messages),
        {
            "role": "user",
            "content": (
                f"Original task: {goal}\n\n"
                f"Tools called in order:\n{method_block}\n\n"
                f"User instructions given during execution:\n{instructions_block}\n\n"
                f"Agent final answer: {task_answer}\n\n"
                "Generate a structured summary in exactly this format:\n"
                "TASK: <restate the original task in one line>\n"
                "METHOD: <one sentence describing the approach taken and tools used>\n"
                "USER_INSTRUCTIONS: <any specific instructions the user gave, or 'none'>\n"
                "ANSWER: <the final answer, clear and complete>\n"
                "FULFILLED: YES or NO\n"
                "REASON: <one sentence on why the task was or was not fulfilled>"
            )
        }
    ]
    response = client.chat.completions.create(model=MODEL, messages=review_messages)
    content = response.choices[0].message.content.strip()
    usage = response.usage
    prompt_tokens = usage.prompt_tokens if usage else 0
    completion_tokens = usage.completion_tokens if usage else 0
    fulfilled = "UNKNOWN"
    for line in content.splitlines():
        if line.strip().startswith("FULFILLED:"):
            fulfilled = line.replace("FULFILLED:", "").strip()
            break
    return content, fulfilled, prompt_tokens, completion_tokens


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
    tool_call_log        = []
    user_instructions    = []
    consecutive_failures = 0
    todo.reset()

    # Pre-populate todo from plan
    if plan_steps:
        todo.create(plan_steps)

    try:
        for iteration in range(1, MAX_ITERATIONS + 1):
            failure_tag = f"  [{consecutive_failures} failure(s)]" if consecutive_failures else ""
            print(f"\n  Step {iteration} / {MAX_ITERATIONS}{failure_tag}")
            _print_divider()

            stream = _create_streaming_completion(_compress_history(messages))

            reasoning_text = ""
            tool_calls_accum = []
            in_reasoning = False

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

            # Enforce one tool call per step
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
                print("\n  [AGENT] No tool called. Stopping.")
                break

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

                # hand_off_to_user needs no permission check — the user is taking control themselves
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

                result = execute_tool(tool_name, tool_args)

                # Log tool call
                input_summary = next(iter(tool_args.values()), "")
                if isinstance(input_summary, str) and len(input_summary) > 80:
                    input_summary = input_summary[:80] + "..."
                exit_info = f"exit_code {result.get('exit_code', '')}" if "exit_code" in result else "ok"
                tool_call_log.append(f"{tool_name}: {input_summary} → {exit_info}")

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

                # Improvement 6: classified error healing
                # Applies to both run_command and run_interactive_command
                if tool_name in ("run_command", "run_interactive_command") and result.get("exit_code", 0) not in (0, -1):
                    consecutive_failures += 1
                    messages.append({
                        "role": "user",
                        "content": _healing_prompt(
                            result["exit_code"],
                            result.get("stderr", ""),
                            result.get("stdout", "")
                        )
                    })
                elif tool_name in ("run_command", "run_interactive_command"):
                    consecutive_failures = 0
                elif tool_name == "hand_off_to_user":
                    # User had direct control — reset failure counter, agent re-orients
                    consecutive_failures = 0

                if tool_name == "final_answer":
                    task_answer = result["answer"]
                    done = True
                    break

            if todo.has_items():
                print()
                print(todo.display())

            if done:
                break

            needs_checkpoint = (
                iteration % CHECKPOINT_EVERY == 0 or
                consecutive_failures >= MAX_CONSEC_FAILURES
            )
            if needs_checkpoint:
                reason = (
                    f"{consecutive_failures} commands failed in a row — agent may be stuck"
                    if consecutive_failures >= MAX_CONSEC_FAILURES
                    else f"{iteration} steps completed"
                )
                print()
                choice = inquirer.list_input(
                    f"Checkpoint ({reason}). Continue?",
                    choices=["Yes, keep going", "No, stop here", "Give instruction"]
                )
                if choice == "No, stop here":
                    print("  Stopped by user.")
                    break
                elif choice == "Give instruction":
                    instruction = inquirer.text("Your instruction")
                    user_instructions.append(instruction)
                    messages.append({
                        "role": "user",
                        "content": f"User instruction: {instruction}. Adjust your plan accordingly."
                    })
                    consecutive_failures = 0

        else:
            print("\n  [AGENT] Max iterations reached. Stopping.")

    finally:
        teardown()

        if task_answer:
            review_text, fulfilled, r_in, r_out = _final_review(goal, messages, task_answer, tool_call_log, user_instructions)
            total_tokens_in  += r_in
            total_tokens_out += r_out
            print()
            _print_divider("=")
            print(f"  QUESTION:  {goal}")
            print("  ANSWER:")
            for line in task_answer.splitlines():
                print(f"    {line}")
            print()
            print("  REVIEW:")
            for line in review_text.splitlines():
                print(f"    {line}")
            print()
            print(f"  FULFILLED: {fulfilled}")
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
