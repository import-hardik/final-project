import os
import re
from command_runner import InteractiveCommandRunner

SCRIPTS_DIR = os.path.join(os.path.dirname(__file__), "scripts")
SCRIPTS_INDEX = os.path.join(SCRIPTS_DIR, "index.txt")

# Single persistent pty shell session shared across the whole agent run
_runner = InteractiveCommandRunner()
_session_active = False


def get_runner() -> InteractiveCommandRunner:
    global _session_active
    if not _session_active:
        _runner.create_session()
        _session_active = True
    return _runner


def teardown():
    global _session_active
    if _session_active:
        _runner.delete_session()
        _session_active = False


# ---------------------------------------------------------------------------
# Todo state — single instance shared across the agent run
# ---------------------------------------------------------------------------

class TodoState:
    PENDING = "pending"
    DONE    = "done"
    FAILED  = "failed"

    def __init__(self):
        self.items = []  # list of {"text": str, "status": str}

    def create(self, steps: list):
        self.items = [{"text": s, "status": self.PENDING} for s in steps]

    def mark(self, index: int, status: str, new_steps: list = None):
        if 0 <= index < len(self.items):
            self.items[index]["status"] = status
        if status == self.FAILED and new_steps:
            # Keep everything up to and including this item, replace the rest
            self.items = self.items[:index + 1] + [
                {"text": s, "status": self.PENDING} for s in new_steps
            ]

    def reset(self):
        self.items = []

    def has_items(self) -> bool:
        return bool(self.items)

    def display(self) -> str:
        if not self.items:
            return ""
        lines = ["  Todo:"]
        for i, item in enumerate(self.items):
            if item["status"] == self.DONE:
                marker = "✓"
            elif item["status"] == self.FAILED:
                marker = "✗"
            else:
                marker = "○"
            lines.append(f"    {marker} {i + 1}. {item['text']}")
        return "\n".join(lines)

    def to_dict(self) -> list:
        return list(self.items)


todo = TodoState()


# ---------------------------------------------------------------------------
# Tool schemas
# ---------------------------------------------------------------------------

TOOL_SCHEMAS = [
    {
        "type": "function",
        "function": {
            "name": "create_todo",
            "description": (
                "Create a todo list for the current task. "
                "Call this as the very first action when the task has more than one step. "
                "Each item is one concrete action to take."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Ordered list of steps to complete the task."
                    }
                },
                "required": ["steps"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "mark_todo",
            "description": (
                "Mark a todo item as done or failed. "
                "If marking as failed, provide new_steps to replace the remaining plan with a revised approach."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "index": {
                        "type": "integer",
                        "description": "0-based index of the todo item to update."
                    },
                    "status": {
                        "type": "string",
                        "enum": ["done", "failed"],
                        "description": "New status for the item."
                    },
                    "new_steps": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Revised remaining steps to use when status is failed."
                    }
                },
                "required": ["index", "status"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": "Run a shell command in a persistent bash session. State persists across calls.",
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string"},
                    "timeout": {"type": "number", "description": "REQUIRED. Seconds before abort. Estimate realistic run time and multiply by 1.5. Examples: ls/echo → 5, host/ping → 10, curl → 20, nmap top-ports → 60, nmap -p- → 300, brew install → 180."}
                },
                "required": ["command"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "Write text to a file. Creates missing directories. Overwrites if exists.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"},
                    "content": {"type": "string"}
                },
                "required": ["path", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "Read and return the text content of a file.",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string"}
                },
                "required": ["path"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "final_answer",
            "description": "Call when the task is fully complete. Ends the agent loop.",
            "parameters": {
                "type": "object",
                "properties": {
                    "answer": {
                        "type": "string",
                        "description": "Summary of what was done and the final result."
                    }
                },
                "required": ["answer"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "run_interactive_command",
            "description": (
                "Run a command that requires interactive user input mid-execution — "
                "for example: sudo (password), SSH first-connection (host key confirmation), "
                "custom installers, or any program that prompts for input and cannot be "
                "silenced with -y / --yes / --non-interactive flags. "
                "Provide expect/respond pairs upfront. Each 'expect' is a regex pattern "
                "to watch for in the output; each 'respond' is the text to send when matched. "
                "Set respond to '__ASK_USER__' when you do not know the answer "
                "(e.g. passwords) — the human will be prompted. "
                "Do NOT use this for brew, pip, apt-get, or npm when -y flags work."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The shell command to run."
                    },
                    "steps": {
                        "type": "array",
                        "description": "Ordered list of expect/respond pairs.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "expect": {
                                    "type": "string",
                                    "description": "Regex pattern to wait for in the program output."
                                },
                                "respond": {
                                    "type": "string",
                                    "description": "Text to send when pattern matches, or '__ASK_USER__' to prompt the human."
                                }
                            },
                            "required": ["expect", "respond"]
                        }
                    },
                    "timeout": {
                        "type": "number",
                        "description": "Seconds to wait between interactions. Default 60."
                    }
                },
                "required": ["command", "steps"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "create_script",
            "description": (
                "Create a reusable Python script in the scripts/ folder and register it in scripts/index.txt. "
                "Use this instead of run_command when: (1) the task takes > 30s, "
                "(2) output needs structured parsing by the LLM, or (3) the task may be repeated. "
                "Scripts MUST print JSON to stdout so the LLM can reason about the output. "
                "Use argparse for parameters. Always run the script immediately after creating it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Filename without .py (e.g. network_scan, port_audit)"
                    },
                    "description": {
                        "type": "string",
                        "description": "What this script does (1-2 sentences)"
                    },
                    "usage": {
                        "type": "string",
                        "description": "How to run it with all parameters, e.g. 'python3 scripts/network_scan.py --subnet 192.168.1.0/24'"
                    },
                    "content": {
                        "type": "string",
                        "description": "Full Python script. Must use argparse and print JSON to stdout."
                    }
                },
                "required": ["name", "description", "usage", "content"]
            }
        }
    },
    {
        "type": "function",
        "function": {
            "name": "hand_off_to_user",
            "description": (
                "Pause the agent and give the human direct terminal access to the same "
                "live shell session. The user can run commands freely and see real output. "
                "When done, they press Ctrl+] to return control to the agent. "
                "Use this when the task requires human judgment, manual GUI steps, "
                "credentials you cannot prompt for inline, or when the user wants to "
                "inspect or fix something themselves before the agent continues."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {
                        "type": "string",
                        "description": "One sentence explaining why you are handing off."
                    }
                },
                "required": ["reason"]
            }
        }
    }
]


# ---------------------------------------------------------------------------
# Output compressor
# Reduces stdout/stderr before it enters the LLM context window.
# Strategy:
#   1. Strip blank lines — pure whitespace carries zero information
#   2. Collapse consecutive duplicate lines — e.g. repeated tshark rows
#   3. If still > MAX_LINES, keep first HEAD_LINES + last TAIL_LINES
#      and insert a summary line showing how many lines were dropped
# This runs on every run_command result, keeping token usage flat
# regardless of how verbose the command output is.
# ---------------------------------------------------------------------------

MAX_LINES  = 120  # lines above this trigger head+tail truncation
HEAD_LINES = 40   # lines to keep from the top
TAIL_LINES = 40   # lines to keep from the bottom


def _compress_output(text: str) -> str:
    if not text:
        return text

    # Step 1: strip blank lines
    lines = [l for l in text.splitlines() if l.strip()]

    # Step 2: collapse consecutive duplicate lines
    deduped = []
    repeat_count = 1
    for i, line in enumerate(lines):
        if i == 0:
            deduped.append(line)
            continue
        if line == lines[i - 1]:
            repeat_count += 1
        else:
            if repeat_count > 1:
                deduped.append(f"  [previous line repeated {repeat_count} times]")
                repeat_count = 1
            deduped.append(line)
    if repeat_count > 1:
        deduped.append(f"  [previous line repeated {repeat_count} times]")

    # Step 3: head + tail truncation
    if len(deduped) > MAX_LINES:
        dropped = len(deduped) - HEAD_LINES - TAIL_LINES
        deduped = (
            deduped[:HEAD_LINES]
            + [f"  ... [{dropped} lines omitted] ..."]
            + deduped[-TAIL_LINES:]
        )

    return "\n".join(deduped)


# ---------------------------------------------------------------------------
# Tool executor
# ---------------------------------------------------------------------------

def execute_tool(name: str, args: dict, health_check_fn=None) -> dict:
    if name == "create_todo":
        steps = args.get("steps", [])
        todo.create(steps)
        return {"status": "created", "items": todo.to_dict()}

    elif name == "mark_todo":
        index    = args["index"]
        status   = args["status"]
        new_steps = args.get("new_steps")
        todo.mark(index, status, new_steps)
        return {"status": "updated", "items": todo.to_dict()}

    elif name == "run_command":
        runner = get_runner()
        result = runner.run(args["command"], timeout=args.get("timeout", 120), on_health_check=health_check_fn)
        result["stdout"] = _compress_output(result.get("stdout", ""))
        result["stderr"] = _compress_output(result.get("stderr", ""))
        return result

    elif name == "write_file":
        path = args["path"]
        content = args["content"]
        abs_path = os.path.abspath(path)
        parent = os.path.dirname(abs_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(abs_path, "w", encoding="utf-8") as f:
            f.write(content)
        return {"status": "success", "path": abs_path, "bytes_written": len(content)}

    elif name == "read_file":
        path = args["path"]
        abs_path = os.path.abspath(path)
        if not os.path.exists(abs_path):
            return {"error": f"File not found: {abs_path}"}
        with open(abs_path, "r", encoding="utf-8") as f:
            content = f.read()
        return {"content": content, "path": abs_path}

    elif name == "create_script":
        script_name = args["name"].removesuffix(".py")
        description = args["description"]
        usage       = args["usage"]
        content     = args["content"]

        os.makedirs(SCRIPTS_DIR, exist_ok=True)
        script_path = os.path.join(SCRIPTS_DIR, f"{script_name}.py")
        with open(script_path, "w", encoding="utf-8") as f:
            f.write(content)

        # Update index.txt — replace existing entry or append
        existing = ""
        if os.path.exists(SCRIPTS_INDEX):
            with open(SCRIPTS_INDEX, "r", encoding="utf-8") as f:
                existing = f.read()

        entry    = f"[{script_name}.py]\nDescription: {description}\nUsage: {usage}"
        marker   = f"[{script_name}.py]"
        if marker in existing:
            existing = re.sub(
                rf'\[{re.escape(script_name)}\.py\].*?(?=\n\[|\Z)',
                entry, existing, flags=re.DOTALL
            )
        else:
            existing = existing.rstrip("\n") + ("\n\n" if existing else "") + entry

        with open(SCRIPTS_INDEX, "w", encoding="utf-8") as f:
            f.write(existing.strip() + "\n")

        return {
            "status": "created",
            "path": script_path,
            "next_step": f"Run it now: python3 {script_path}"
        }

    elif name == "final_answer":
        return {"answer": args["answer"]}

    elif name == "run_interactive_command":
        runner = get_runner()
        result = runner.run_interactive(
            args["command"],
            args.get("steps", []),
            timeout=args.get("timeout", 60)
        )
        result["stdout"] = _compress_output(result.get("stdout", ""))
        result["stderr"] = _compress_output(result.get("stderr", ""))
        return result

    elif name == "hand_off_to_user":
        runner = get_runner()
        runner.hand_off_to_user()
        return {
            "status": "user_returned_control",
            "message": (
                "The human has returned control to the agent. "
                "Session state (cwd, env vars) may have changed. "
                "Run a command to check current state before continuing."
            )
        }

    else:
        return {"error": f"Unknown tool: {name}"}
