import pexpect
import re
import time
import uuid
import getpass

# Patterns whose lines are noisy/repetitive during live streaming.
# Matching lines are suppressed individually; a rolling summary is printed instead.
_NOISE_RE = re.compile(
    r'CONN \(\d+\.\d+s\) TCP '              # nmap TCP connect scan probes
    r'|Initiating (SYN|Connect|Ping) Scan'  # nmap scan phase announcements
    r'|^\s*SF[:-]'                          # nmap service fingerprint dump lines
    r'|^={10}'                              # nmap fingerprint section separators
)


def _should_suppress(line: str) -> bool:
    return bool(_NOISE_RE.search(line))

# Unique bash prompt marker — reliable command completion detection
BASH_PROMPT = "AGENTPROMPT> "

# Strip ANSI escape codes and bare carriage returns from pty output
_ANSI_RE = re.compile(r'\x1b\[[0-9;]*[A-Za-z]|\x1b\].*?\x07|\r')


def _clean_output(text: str) -> str:
    """Strip ANSI codes and any leaked PS1 prompt markers from captured pty output.
    In interactive bash, the shell emits PS1 between chained commands even when
    running non-interactively. Since our PS1 is a unique fixed string, removing
    it from captured output is safe and keeps the returned text clean.
    """
    text = _ANSI_RE.sub('', text)
    text = text.replace(BASH_PROMPT, "")
    return text.strip()


class InteractiveCommandRunner:
    """
    Summary: A persistent bash session backed by a pty (pseudoterminal) via pexpect.
    The pty makes the shell believe it is connected to a real terminal, which
    allows interactive programs (sudo, ssh, apt-get, custom installers) to work
    without pipe-mode quirks. State (env vars, cwd, shell functions) persists
    across all calls for the lifetime of the session.
    """

    def __init__(self):
        """
        Summary: Initialises internal state only — no shell process is started yet.
        In: None
        Out: None
        """
        self.child = None
        self.is_running = False

    def create_session(self, shell: str = "/bin/bash"):
        """
        Summary: Spawns a persistent bash shell inside a pty, disables terminal echo,
        and sets a unique PS1 prompt marker used for command-completion detection.
        In:
          - shell (str): Path to the shell binary (default: /bin/bash).
        Out: None
        """
        self.child = pexpect.spawn(shell, encoding='utf-8', timeout=30)
        # Wide terminal so long command output does not wrap into extra lines
        self.child.setwinsize(50, 220)
        # Disable echo — shell input should not appear in captured output
        self.child.setecho(False)
        # Replace the default prompt with a unique string we can reliably detect
        self.child.sendline(f"export PS1='{BASH_PROMPT}'")
        self.child.expect(re.escape(BASH_PROMPT), timeout=10)
        self.is_running = True

    def run(self, command: str, timeout: float = 120, on_health_check=None) -> dict:
        """Runs a command in the persistent shell, streaming output live.
        on_health_check(elapsed, timeout, remaining, recent_output) is called every
        5 s and should return {"action":"continue"|"kill"|"extend","seconds":N}."""
        if not self.child or not self.is_running:
            raise RuntimeError("Session not active. Call create_session() first.")

        marker = f"AGENTEND{uuid.uuid4().hex[:8]}"
        marker_re = re.compile(re.escape(marker) + r':(-?\d+)')
        self.child.sendline(f'{command}\necho "{marker}:$?"')

        start_time  = time.time()
        deadline    = start_time + timeout
        raw_buffer  = ""
        printed_count = 0
        exit_code   = -1
        first_output = True
        countdown_on = False
        last_countdown_tick   = 0.0
        last_health_check     = start_time
        # Scale check interval to timeout: short commands check often, long ones less so.
        # timeout ≤30s → 5s, timeout ≤120s → 10s, timeout ≤300s → 20s, >300s → 30s
        health_check_interval = 5.0 if timeout <= 30 else 10.0 if timeout <= 120 else 20.0 if timeout <= 300 else 30.0
        timed_lines: list     = []   # (float_ts, str_line) for health-check window
        suppressed_count      = 0    # rolling count of noise lines suppressed

        def _fmt_remaining(secs: float) -> str:
            s = max(0, int(secs))
            return f"{s // 60}m{s % 60:02d}s" if s >= 60 else f"{s}s"

        def _show_countdown(secs: float) -> None:
            nonlocal countdown_on
            print(f"\r  \033[33m⏱  {_fmt_remaining(secs)} remaining\033[0m   ", end="", flush=True)
            countdown_on = True

        def _clear_countdown() -> None:
            nonlocal countdown_on
            if countdown_on:
                print("\r" + " " * 32 + "\r", end="", flush=True)
                countdown_on = False

        while True:
            now = time.time()
            remaining = deadline - now
            if remaining <= 0:
                _clear_countdown()
                break

            try:
                chunk = self.child.read_nonblocking(size=4096, timeout=min(0.3, remaining))
                raw_buffer += chunk
            except pexpect.TIMEOUT:
                now = time.time()
                # Countdown tick
                if now - last_countdown_tick >= 1.0:
                    _show_countdown(deadline - now)
                    last_countdown_tick = now
                # Health-check tick
                if on_health_check and (now - last_health_check) >= health_check_interval:
                    two_ago = now - 2.0
                    recent_lines = [l for ts, l in timed_lines if ts >= two_ago]
                    if recent_lines:
                        recent_str = "\n".join(recent_lines)
                    elif timed_lines:
                        # Command went quiet — show last 10 lines so LLM can detect completion
                        last_lines = [l for _, l in timed_lines[-10:]]
                        recent_str = "(no new output — last lines seen:)\n" + "\n".join(last_lines)
                    else:
                        recent_str = "(no output yet)"
                    _clear_countdown()
                    decision = on_health_check(
                        elapsed=now - start_time,
                        timeout=timeout,
                        remaining=deadline - now,
                        recent_output=recent_str,
                    )
                    action = decision.get("action", "continue")
                    if action == "kill":
                        self.child.sendintr()
                        time.sleep(0.5)
                        return {"stdout": _clean_output(raw_buffer).strip(), "stderr": "", "exit_code": -1}
                    elif action == "complete":
                        # Command finished — return buffered output immediately, no signal needed
                        return {"stdout": _clean_output(raw_buffer).strip(), "stderr": "", "exit_code": 0}
                    elif action == "extend":
                        extra = float(decision.get("seconds", 60))
                        deadline += extra
                        timeout  += extra
                    last_health_check = time.time()
                    _show_countdown(deadline - time.time())
                    last_countdown_tick = time.time()
                continue
            except pexpect.EOF:
                self.is_running = False
                _clear_countdown()
                break

            # New data — stream new complete lines
            m = marker_re.search(raw_buffer)
            pre_marker = raw_buffer[:m.start()] if m else raw_buffer
            lines = _clean_output(pre_marker).splitlines()
            limit = len(lines) if (pre_marker.endswith('\n') or m) else max(0, len(lines) - 1)
            new_lines = lines[printed_count:limit]
            if new_lines:
                ts = time.time()
                for line in new_lines:
                    timed_lines.append((ts, line))
                _clear_countdown()
                if first_output:
                    print()
                    first_output = False
                for line in new_lines:
                    if not line.strip():
                        continue
                    if _should_suppress(line):
                        suppressed_count += 1
                        print(f"\r  \033[2m[{suppressed_count} noisy lines suppressed...]\033[0m   ", end="", flush=True)
                    else:
                        if suppressed_count:
                            print(f"\n  \033[2m[{suppressed_count} noisy lines suppressed]\033[0m", flush=True)
                            suppressed_count = 0
                        print(f"  \033[2m{line}\033[0m", flush=True)
                printed_count += len(new_lines)
                _show_countdown(deadline - time.time())
                last_countdown_tick = time.time()

            if m:
                _clear_countdown()
                if suppressed_count:
                    print(f"\n  \033[2m[{suppressed_count} noisy lines suppressed]\033[0m", flush=True)
                    suppressed_count = 0
                try:
                    exit_code = int(m.group(1))
                except (AttributeError, ValueError):
                    pass
                try:
                    self.child.expect(re.escape(BASH_PROMPT), timeout=5)
                except pexpect.TIMEOUT:
                    pass
                return {"stdout": _clean_output(pre_marker).strip(), "stderr": "", "exit_code": exit_code}

        return {"stdout": _clean_output(raw_buffer).strip(), "stderr": "", "exit_code": exit_code}

    def run_interactive(self, command: str, steps: list, timeout: float = 60) -> dict:
        """
        Summary: Runs a command that requires interactive input mid-execution.
        Accepts a list of expect/respond pairs; when any pattern matches it
        sends the corresponding response and continues waiting for more patterns
        or for the bash prompt (which signals the command has finished).
        If respond is '__ASK_USER__', the human is prompted for input at that
        moment. Sensitive prompts (password/passphrase) are hidden via getpass.
        In:
          - command (str): Shell command to run (e.g. 'sudo apt-get install vim').
          - steps (list): [{"expect": "<regex>", "respond": "<text or __ASK_USER__>"}]
            Patterns are evaluated as regex. Multiple patterns can match in any
            order and multiple times within one command run.
          - timeout (float): Max seconds to wait between interactions.
        Out: Dict with 'stdout' (str), 'stderr' (str), 'exit_code' (int).
        """
        if not self.child or not self.is_running:
            raise RuntimeError("Session not active. Call create_session() first.")

        marker = f"AGENTEND{uuid.uuid4().hex[:8]}"
        # Wrap with marker so we capture the true exit code after interaction ends
        self.child.sendline(f'{command}; _exit=$?; echo "{marker}:$_exit"')

        output_chunks = []
        # Build pattern list: all step patterns + end marker + timeout/EOF sentinels
        patterns = [step["expect"] for step in steps]
        patterns.append(re.escape(marker) + r':(-?\d+)')
        patterns.append(pexpect.TIMEOUT)
        patterns.append(pexpect.EOF)

        marker_idx = len(steps)
        exit_code = 0

        while True:
            idx = self.child.expect(patterns, timeout=timeout)
            output_chunks.append(_clean_output(self.child.before or ""))

            if idx < len(steps):
                # A step pattern matched — send the corresponding response
                step = steps[idx]
                output_chunks.append(_clean_output(str(self.child.after or "")))
                response = step.get("respond", "")

                if response == "__ASK_USER__":
                    matched_text = (self.child.after or "").strip()
                    print(f"\n  [Program needs input — matched: {matched_text}]")
                    is_sensitive = any(
                        w in matched_text.lower()
                        for w in ["password", "passphrase", "secret", "token", "pin"]
                    )
                    if is_sensitive:
                        response = getpass.getpass("  Your input (hidden) > ")
                    else:
                        response = input("  Your input > ").strip()

                self.child.sendline(response)

            elif idx == marker_idx:
                # End marker found — command has finished
                try:
                    exit_code = int(self.child.match.group(1))
                except (AttributeError, ValueError):
                    pass
                try:
                    self.child.expect(re.escape(BASH_PROMPT), timeout=5)
                except pexpect.TIMEOUT:
                    pass
                break

            else:
                # Timeout or EOF — break and return what we have
                break

        return {
            "stdout": "".join(output_chunks).strip(),
            "stderr": "",
            "exit_code": exit_code
        }

    def hand_off_to_user(self):
        """
        Summary: Pauses the agent and hands direct terminal control to the human.
        The user can type any commands freely in the same shell session, seeing
        live output exactly as in a normal terminal. When the user presses Ctrl+]
        (ASCII 0x1D), pexpect.interact() returns and control reverts to the agent.
        The PS1 marker is re-established afterwards so future run() calls still work.
        This is the 'collaborative canvas' mode — human and agent share one session.
        In: None
        Out: None
        """
        print(
            "\n  [Terminal handed to you — you are now in the live shell session.]\n"
            "  [Type any commands freely. Press Ctrl+] to return control to the agent.]\n"
        )
        self.child.interact(escape_character='\x1d')
        # Re-establish the marker prompt in case the user changed PS1 or opened a subshell
        self.child.sendline(f"export PS1='{BASH_PROMPT}'")
        try:
            self.child.expect(re.escape(BASH_PROMPT), timeout=10)
        except pexpect.TIMEOUT:
            pass
        print("\n  [Agent has resumed control.]\n")

    def cancel_active_command(self):
        """
        Summary: Sends Ctrl+C (SIGINT) to the foreground process inside the pty,
        interrupting a hung or long-running command without killing the shell session.
        In: None
        Out: None
        """
        if self.child and self.is_running:
            self.child.sendintr()

    def delete_session(self):
        """
        Summary: Closes the pty and terminates the underlying bash process,
        releasing all file descriptors and child process resources.
        In: None
        Out: None
        """
        if self.child:
            self.is_running = False
            try:
                self.child.close(force=True)
            except Exception:
                pass
            self.child = None


if __name__ == "__main__":
    import time
    import threading

    runner = InteractiveCommandRunner()

    print("--- Creating session ---")
    runner.create_session()

    print("\n--- Command 1: persist an env variable ---")
    res = runner.run("export DEMO_VAR='hello from the pty session'")
    print("exit_code:", res["exit_code"])

    print("\n--- Command 2: read it back (tests persistence) ---")
    res = runner.run("echo $DEMO_VAR")
    print("stdout:", res["stdout"])
    print("exit_code:", res["exit_code"])

    print("\n--- Command 3: test cancel (sleep 10, cancel after 2s) ---")
    def _long():
        r = runner.run("echo 'sleeping...'; sleep 10; echo 'done'", timeout=15)
        print("Long command result:", r)

    t = threading.Thread(target=_long)
    t.start()
    time.sleep(2)
    print("Sending Ctrl+C...")
    runner.cancel_active_command()
    t.join()

    print("\n--- Session still alive after cancel ---")
    res = runner.run("echo $DEMO_VAR is still here")
    print("stdout:", res["stdout"])

    print("\n--- Deleting session ---")
    runner.delete_session()
    print("Done.")
