# Autonomous ReAct Agent

An autonomous command-line AI agent that plans tasks, executes tools, observes results, and self-corrects when commands fail. The project uses a ReAct-style loop with persistent shell state, structured tool calling, and interactive human control when needed.

## Table of Contents

- [Overview](#overview)
- [Core Capabilities](#core-capabilities)
- [Architecture](#architecture)
- [Repository Structure](#repository-structure)
- [Requirements](#requirements)
- [Installation](#installation)
- [Configuration](#configuration)
- [How to Run](#how-to-run)
- [How the Agent Works](#how-the-agent-works)
- [Tools Exposed to the LLM](#tools-exposed-to-the-llm)
- [Task Flows and Script Reuse](#task-flows-and-script-reuse)
- [Example Usage](#example-usage)
- [Limitations](#limitations)
- [Troubleshooting](#troubleshooting)
- [Dependencies](#dependencies)

## Overview

This project implements an autonomous AI agent that can:

- accept a natural-language task,
- generate a concise plan,
- execute one tool action per step,
- analyze command and tool output,
- recover from errors with targeted retry guidance,
- summarize completed work for session continuity.

The system is optimized for terminal-centric workflows such as software setup, diagnostics, script generation, file edits, and network analysis tasks.

## Core Capabilities

- **ReAct execution loop**: step-by-step reasoning + action + observation cycle.
- **Persistent shell session**: command state is preserved across actions (cwd, env variables, shell context).
- **Planning phase before execution**: the agent creates a numbered plan before the first tool call.
- **Classified self-healing**: command failures are categorized (missing command, permission, network, syntax, etc.) and repaired with targeted prompts.
- **Interactive command support**: can handle tools that require prompts (e.g., password or confirmation flows).
- **Human hand-off mode**: user can temporarily take over the live terminal session, then return control.
- **Prompt optimization**: flow rules are selectively injected by keyword matching instead of always loading the full flow file.
- **Session summarization**: completed tasks are compressed into short memory summaries to reduce token growth.

## Architecture

### 1) Orchestration Layer (`agent.py`)

- Loads provider configuration (OpenAI by default, Gemini optional).
- Builds a system prompt with environment snapshot + selected flow rules.
- Creates an up-front plan for the user task.
- Streams model output and executes tool calls.
- Applies error classification and healing prompts on failed commands.
- Tracks token usage and returns a summarized session history.

### 2) Tool Layer (`tools.py`)

- Defines tool schemas exposed to function-calling LLMs.
- Executes tool operations (command execution, file reads/writes, todo updates, interactive control).
- Manages one shared command runner instance across the agent run.
- Compresses long command output to keep context manageable.

### 3) Execution Layer (`command_runner.py`)

- Runs a persistent `/bin/bash` process using `pexpect` + PTY.
- Detects command completion with unique marker tags.
- Streams output in near real-time with optional health checks.
- Supports interactive expect/respond workflows and secure hidden input via `getpass`.
- Supports direct user takeover of the active shell session.

### 4) Entry Layer (`main.py`)

- CLI entry point.
- Accepts user tasks in a loop.
- Supports `reset`, `exit`, and `quit` control commands.

## Repository Structure

```text
final-project/
├── agent.py              # Main autonomous ReAct orchestrator
├── tools.py              # Tool schemas + tool execution dispatcher
├── command_runner.py     # Persistent PTY-based shell execution backend
├── main.py               # Interactive CLI entry point
├── flows.txt             # Reusable behavior rules and task-specific flow blocks
├── requirements.txt      # Python dependencies
├── .env.example          # Environment variable template
├── memory.txt            # Historical design notes and version log
├── README.md             # Project documentation
├── generate_doc.py       # Utility script for DOCX report generation
├── hello.py              # Basic sample script
├── index.js              # Basic sample JS file
├── agent_test.txt        # Misc test artifact
├── faketool_report.txt   # Misc report artifact
└── search_results.html   # Misc output artifact
```

## 🛠️ Requirements

Before you begin, ensure you have the following installed on your system:

- **Python 3.10 or higher** (Python 3.11 is recommended)
- **A Bash-compatible shell** (available by default on Mac/Linux at `/bin/bash`)
- **API Keys**: You will need an API key from either **OpenAI** or **Google Gemini** to power the AI engine.

> **Windows Users Note:** Since the agent requires a persistent `/bin/bash` terminal, running directly in `cmd.exe` or `PowerShell` is not recommended. Please use **Windows Subsystem for Linux (WSL)** or Git Bash.

---

## 🚀 Installation & Setup

Follow these step-by-step instructions to get the project running locally:

### 1. Clone the Repository
Open your terminal and clone the project folder (or navigate to your extracted folder).
```bash
cd final-project-main
```

### 2. Create a Virtual Environment
It is best practice to isolate your Python dependencies.
```bash
# Create the virtual environment
python3 -m venv .venv

# Activate it (Mac/Linux)
source .venv/bin/activate

# Activate it (Windows WSL / Git Bash)
source .venv/Scripts/activate
```

### 3. Install Dependencies
Once the virtual environment is activated, install all required packages:
```bash
pip install -r requirements.txt
```
*(This installs `openai`, `python-dotenv`, `inquirer`, and `pexpect`)*

### 4. Configure Environment Variables
The agent needs your API keys to function. 
1. Copy the provided `.env.example` file and rename it to `.env`.
2. Open the `.env` file and add your keys:

```env
# Choose your AI model provider: 'openai' (default) or 'gemini'
LLM=gemini

# Add your chosen provider's API key
OPENAI_API_KEY=your_openai_api_key_here
GEMINI_API_KEY=your_gemini_api_key_here
```

---

## 💻 How to Run

To start the Autonomous Agent, simply run the main Python script from your terminal:

```bash
python main.py
```

**Once it starts:**
1. You will be greeted by the `Task >` prompt.
2. Type in any natural language command. For example:
   - *"Create a new folder called 'test_dir' and write a python script inside it that prints hello world."*
   - *"List all the files in this directory and tell me which one is the largest."*
3. The agent will begin reasoning, creating a plan, and automatically running the necessary terminal commands.
4. **Commands:**
   - Type `reset` to clear the agent's memory of past tasks.
   - Type `exit` or `quit` to stop the program.

## How the Agent Works

For each task, the runtime flow is:

1. Build system prompt with environment snapshot + selected task flow.
2. Generate a compact numbered plan (with fallback branches).
3. Start ReAct loop (reason -> call one tool -> observe -> continue).
4. If command fails, classify error and inject recovery guidance.
5. Stop when `final_answer` is called.
6. Summarize the task into compact session memory for the next user request.

## Tools Exposed to the LLM

| Tool | Purpose |
|------|---------|
| `create_todo` | Create an ordered task checklist |
| `mark_todo` | Mark a checklist item done/failed, optionally replace remaining steps |
| `run_command` | Execute a shell command in the persistent session |
| `run_interactive_command` | Execute a command requiring interactive prompt responses |
| `write_file` | Write/overwrite file content |
| `read_file` | Read file content into context |
| `create_script` | Create reusable Python scripts in `scripts/` and index them |
| `hand_off_to_user` | Give temporary direct terminal control to the user |
| `final_answer` | End the task with a final result |

## Task Flows and Script Reuse

### `flows.txt`

`flows.txt` contains:

- global behavior rules,
- specialized workflows (e.g., install flow, network scan flow, troubleshooting flow).

The orchestrator selects relevant flow blocks by keyword overlap with the current task and injects only those sections into the system prompt.

### `scripts/index.txt` (optional, created on demand)

Before creating a new utility script, the agent checks this script index to reuse existing scripts. New scripts are registered with description and usage, enabling repeatable long-running operations.

## Example Usage

Example prompts you can provide in the CLI:

- "Inspect this project and list all Python entry points."
- "Check whether `tshark` is installed and report the version."
- "Create a script that parses a JSON log file and returns summary stats."
- "Read `requirements.txt` and explain what each dependency is used for."

## Limitations

- Tool behavior depends on shell and OS capabilities.
- Safety is policy-guided but not a replacement for human review on destructive commands.
- Long, heavily interactive workflows may still require human handoff.
- Model and API availability can affect reliability and latency.

## Troubleshooting

### 1) `ModuleNotFoundError` or import failures

- Ensure virtual environment is activated.
- Reinstall dependencies: `pip install -r requirements.txt`.

### 2) Authentication/provider errors

- Verify `.env` values for `LLM` and the corresponding API key.
- If `LLM=gemini`, ensure `GEMINI_API_KEY` is set.
- If `LLM=openai`, ensure `OPENAI_API_KEY` is set.

### 3) Shell/session issues on Windows

- Run inside WSL for best compatibility.
- Ensure `/bin/bash` exists and is callable in your runtime environment.

### 4) Interactive commands hang

- Use `run_interactive_command` with explicit expect/respond patterns.
- Use `hand_off_to_user` for manual intervention when prompt patterns are unknown.

## Dependencies

Declared in `requirements.txt`:

- `openai==2.30.0`
- `python-dotenv==1.2.1`
- `inquirer==3.4.1`
- `pexpect==4.9.0`

---
