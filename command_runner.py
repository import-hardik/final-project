import pexpect
import re
import uuid
import getpass
import threading
import time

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
        self._run_lock = threading.Lock()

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

    def run(self, command: str, timeout: float = 120) -> dict:
        """
        Summary: Sends a non-interactive command into the persistent shell.
        Appends a UUID marker echo after the command so that command completion
        and exit code are detected precisely without relying on prompt timing.
        ANSI codes and carriage returns are stripped from the captured output.
        In:
          - command (str): Raw shell command to execute.
          - timeout (float): Seconds before aborting if no marker appears.
        Out: Dict with 'stdout' (str), 'stderr' (str, always empty — pty merges
             stderr into stdout), and 'exit_code' (int, -1 on timeout/EOF).
        """
        if not self.child or not self.is_running:
            raise RuntimeError("Session not active. Call create_session() first.")

        with self._run_lock:
            marker = f"AGENTEND{uuid.uuid4().hex[:8]}"
            # Send command, then immediately echo marker with exit code on next line
            self.child.sendline(f'{command}\necho "{marker}:$?"')

            idx = self.child.expect(
                [re.escape(marker) + r':(-?\d+)', pexpect.TIMEOUT, pexpect.EOF],
                timeout=timeout
            )

            stdout = _clean_output(self.child.before or "").strip()
            exit_code = -1

            if idx == 0:
                try:
                    exit_code = int(self.child.match.group(1))
                except (AttributeError, ValueError):
                    pass
                # Consume the trailing prompt so it does not bleed into the next call
                try:
                    self.child.expect(re.escape(BASH_PROMPT), timeout=5)
                except pexpect.TIMEOUT:
                    pass
            elif idx == 2:
                self.is_running = False

            return {"stdout": stdout, "stderr": "", "exit_code": exit_code}

    def run_stream(
        self,
        command: str,
        on_chunk,
        timeout: float = 120,
        poll_interval: float = 0.25
    ) -> dict:
        """
        Summary: Executes a non-interactive command and streams output chunks in
        real time via callback while still returning final stdout/exit_code.
        In:
          - command (str): Raw shell command.
          - on_chunk (callable): Function called with each cleaned output chunk.
          - timeout (float): Max wall-clock seconds for command completion.
          - poll_interval (float): Incremental expect timeout used for streaming.
        Out: Dict with 'stdout', 'stderr' (pty-merged), and 'exit_code'.
        """
        if not self.child or not self.is_running:
            raise RuntimeError("Session not active. Call create_session() first.")

        with self._run_lock:
            marker = f"AGENTEND{uuid.uuid4().hex[:8]}"
            marker_pattern = re.escape(marker) + r':(-?\d+)'
            deadline = None if timeout is None else (time.monotonic() + timeout)

            chunks = []
            exit_code = -1

            self.child.sendline(f'{command}\necho "{marker}:$?"')

            while True:
                if deadline is None:
                    this_timeout = poll_interval
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    this_timeout = min(poll_interval, remaining)

                idx = self.child.expect(
                    [marker_pattern, pexpect.TIMEOUT, pexpect.EOF],
                    timeout=this_timeout
                )

                chunk = _clean_output(self.child.before or "")
                if chunk:
                    chunks.append(chunk)
                    if on_chunk:
                        on_chunk(chunk + "\n")

                if idx == 0:
                    try:
                        exit_code = int(self.child.match.group(1))
                    except (AttributeError, ValueError):
                        pass
                    try:
                        self.child.expect(re.escape(BASH_PROMPT), timeout=5)
                    except pexpect.TIMEOUT:
                        pass
                    break

                if idx == 2:
                    self.is_running = False
                    break

            return {"stdout": "\n".join(chunks).strip(), "stderr": "", "exit_code": exit_code}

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

        with self._run_lock:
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
