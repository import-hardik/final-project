# final-project

## Dashboard UI

Run the backend server first, then open the dashboard in your browser:

1. Install dependencies:
	- `pip install -r requirements.txt`
2. Configure environment:
	- Copy `.env.example` to `.env`
	- Set `GEMINI_API_KEY` in `.env`
3. Start dashboard server:
	- `python dashboard_server.py`
4. Open:
	- `http://127.0.0.1:8008`

Files added:
- `dashboard.html`: main layout with jobs panel (left) and chat panel (right)
- `dashboard.css`: styling, animations, and responsive behavior
- `dashboard.jsx`: React frontend orchestration for job execution, key-based job creation, auto-refresh, SSE streaming, and state persistence
- `dashboard_server.py`: Flask API backend for command execution, output streaming, and persistent state

### Features

- Add multiple job boxes dynamically
- React-based interactive dashboard UI
- Give each job its own command input and extra arguments
- Execute one job or run all jobs using a real Python backend runner
- See per-job output streamed in real time and final exit code
- Auto-refresh jobs every 5 seconds (or custom interval)
- Convert user key commands (like `key weather`) into generated shell commands
- Pass command output to LLM and show processed summary in each job card
- See per-job status (`Idle`, `Running`, `Complete`, `Failed`)
- Use the right-side chat panel with quick commands: `help`, `status`, `run all`, `run <job-number>`, `key <weather|time|disk|network> [query]`
- Persist jobs and chat history in both browser local storage and backend `dashboard_state.json`
