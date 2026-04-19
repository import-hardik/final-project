import os
from dotenv import load_dotenv
from agent import run_agent

load_dotenv()
MODEL_NAME = os.getenv("GEMINI_MODEL", "gemini-2.0-flash")


def main():
    print("=" * 60)
    print("  Autonomous ReAct Agent")
    print(f"  Powered by {MODEL_NAME} | ReAct Framework")
    print("=" * 60)
    print("  Type your task and press Enter.")
    print("  Type 'exit' or 'quit' to stop.")
    print("  Type 'reset' to clear session memory.\n")

    session_history = []

    while True:
        try:
            task = input("  Task > ").strip()

            if not task:
                continue

            if task.lower() in ("exit", "quit"):
                print("\n  Goodbye.")
                break

            if task.lower() == "reset":
                session_history = []
                print("  Session memory cleared.\n")
                continue

            session_history = run_agent(task, session_history)
            print()

        except KeyboardInterrupt:
            print("\n\n  Interrupted. Goodbye.")
            break


if __name__ == "__main__":
    main()
