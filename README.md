# J.A.R.V.I.S. — Autonomous LMS Monitor & Hybrid Multi-Model Coding Agent

An autonomous academic monitoring and coding assistant built with **Google ADK**, **LiteLLM**, **Ollama**, **Playwright**, **ChromaDB**, and **python-telegram-bot**. It continuously watches BINUSMAYA LMS for new assignments, forum posts, and schedule changes, analyzes multimodal course materials, and lets you remotely command your workstation from Telegram to write, compile, test, and reuse verified solutions—protected by an interactive Telegram approval gate.

---

## Key Capabilities

- **24/7 State-Aware LMS Monitoring**: Periodically polls BINUSMAYA (`lms_watcher.py`) every 15 minutes (or on-demand via `/cek`) for new tasks, attachments (including auto-unzipping `.zip` archives), and schedule changes, backed by SQLite deduplication (`database.py`).
- **Multimodal Academic Briefs & Desktop Alerts**: Extracts text from `.docx` / `.pptx` files and uploads `.pdf` / image attachments to the Gemini File API (`ai_analyzer.py`) to generate structured `BRIEF_ANALISIS_AI.md` reports, Windows 11 toast notifications (`winotify`), and instant Telegram alerts.
- **Local-First Hybrid Multi-Model Brain**: Routes text/coding workloads to a local Ollama model (`qwen2.5-coder:7b`) at zero API credit cost (`model_router.py`), supports an optional OpenRouter slot for heavy debugging, and falls back seamlessly to native Gemini models.
- **Raw JSON Tool-Call Guardrail**: Intercepts local models that fail native function-calling and emit raw JSON tool-call payloads (plain or markdown-fenced), automatically triggering fallback so raw JSON never leaks to Telegram.
- **Telegram Interactive Approval Mode**: Suspends sensitive terminal or file-system operations (`approval_manager.py`) and sends `[✅ Izinkan]` / `[❌ Tolak]` inline buttons to the admin's Telegram chat before execution.
- **Self-Expanding Skill Library & Long-Term Memory**: Indexes verified Python scripts in ChromaDB (`memory_manager.py` + `skills/`) so recurring tasks can be executed locally without regenerating code from scratch, while retaining user corrections and lecturer rules across sessions.

---

## System Architecture

```mermaid
flowchart TD
    User["User / Admin via Telegram"] -->|"Text Command or /cek /status /skills"| Bot["Telegram Bot Entrypoint (main.py)"]
    Bot -->|"Every 15 min or /cek"| Watcher["Playwright LMS Watcher (lms_watcher.py)"]
    Watcher -->|"Countdown-Stripped Schedule & Seen Items"| DB[("SQLite State DB (binusmaya_state.db)")]
    Watcher -->|"New Task + Attachments"| Analyzer["ADK Multimodal Analyzer (ai_analyzer.py)"]
    Analyzer -->|"BRIEF_ANALISIS_AI.md + Win11 Toast"| Bot

    Bot -->|"Remote Instruction"| Executor["Task Executor (task_executor.py)"]
    Executor <-->|"Recall Memories & Search Skills"| Memory[("ChromaDB + skills/ (memory_manager.py)")]
    Executor -->|"get_routed_models()"| Router{"Hybrid Model Router (model_router.py)"}

    Router -->|"Multimodal Files Attached"| Gemini["Gemini Cloud Native (MODEL_PRIORITY)"]
    Router -->|"Complexity = heavy + Key Set"| OpenRouter["OpenRouter via LiteLlm"]
    Router -->|"Ollama Online (1.5s probe)"| Ollama["Local Ollama (qwen2.5-coder:7b via LiteLlm)"]
    Ollama -->|"Tool-Call Fail or Raw JSON Guardrail"| Gemini

    Executor -->|"ADK FunctionTool Calls"| Gate{"Sensitive Action? is_sensitive_action()"}
    Gate -->|"Safe (HASIL_AI Sandbox)"| Tools["Local Sandbox Execution (.py, .c, .cpp, .java)"]
    Gate -->|"Sensitive (System Cmd / .env / Root .py / External Path)"| Approval["Telegram Approval Gate (approval_manager.py)"]
    Approval -->|"Inline Buttons: Approve or Reject"| User
    Approval -->|"Approved (Future = True)"| Tools
    Approval -->|"Rejected or 120s Timeout"| Block["Strict Refusal Returned to Agent"]
    Tools -->|"Reply + Generated Files"| Bot
```

---

## Technical Deep Dive

### 1. Local-First Hybrid Multi-Model Brain (`model_router.py`)
`get_routed_models(has_multimodal_files, complexity)` dynamically builds an ordered fallback chain for Google ADK's `Agent`:
- **Multimodal Priority**: When `.pdf`, `.png`, `.jpg`, or `.jpeg` files are uploaded to the Gemini File API, routing bypasses LiteLLM and targets native Gemini models directly so Gemini File URIs resolve without error.
- **Heavy Complexity Slot**: When `complexity == "heavy"` and `OPENROUTER_API_KEY` is configured, `LiteLlm(model=HEAVY_DEBUG_MODEL)` (default: `openrouter/anthropic/claude-3.7-sonnet`) is placed first.
- **Zero-Cost Local Inference**: `is_ollama_online()` performs a fast 1.5-second health check against `OLLAMA_API_BASE/api/tags`. When online, `LiteLlm(model=LOCAL_CODER_MODEL)` (default: `ollama_chat/qwen2.5-coder:7b`) becomes the primary brain.
- **Single-Source Cloud Fallback**: Native Gemini fallback models are imported directly from `ai_analyzer.MODEL_PRIORITY` (`gemini-3.5-flash-lite`, `gemini-flash-lite-latest`, `gemini-3.8-flash`, `gemini-3.7-flash`) to keep fallback order synchronized across the codebase.

### 2. Raw JSON Tool-Call Guardrail (`task_executor.py`)
Local quantized models occasionally fail native tool-calling and print the JSON call payload as chat text instead of invoking the tool. After `runner.run_async(...)` completes, `_is_raw_tool_call_json()` inspects `final_reply`:
- Strips outer or embedded markdown code fences (` ```json ... ``` ` or ` ``` ... ``` `) as well as plain or concatenated JSON objects.
- Recursively checks whether any decoded JSON object contains both `"name"` and `"arguments"` keys.
- When detected, clears `final_reply` and raises `RuntimeError("Model gagal mengeksekusi native tool call")`, forcing the executor loop to advance to the next fallback model and guaranteeing raw JSON is never sent to Telegram.

### 3. Telegram Interactive Approval Mode (`approval_manager.py`, `main.py`, `task_executor.py`)
To prevent unintended destructive actions during autonomous execution:
- **`is_sensitive_action()`** inspects both terminal commands and target file paths, flagging:
  - Destructive/system commands: `rm`, `del`, `remove-item`, `rmdir`, `format`, `taskkill`, `shutdown`, `git push`, `pip uninstall`.
  - Core agent files: `.env` or any `.py` file located in the workspace root (`C:\ai agent`).
  - External paths: drive letters, UNC paths, env vars (`%USERPROFILE%`, `$HOME`), or `..` traversals escaping the workspace root.
- **Non-Blocking Async Suspension**: Sensitive tools (`run_terminal_command`, `save_solution_file`, `run_and_test_code`, `run_saved_skill`) are `async def` and await `request_approval(action_title, detail, timeout=120)`.
- **Deadlock Prevention**: `main.py` initializes `ApplicationBuilder().concurrent_updates(True)` and registers `CallbackQueryHandler(handle_approval_callback, pattern=r"^(approve|reject):")` so button clicks are dispatched while `handle_remote_instruction` is suspended on the `asyncio.Future`.
- **Admin Enforcement & Auto-Expiry**: Only `update.effective_user.id == admin_chat_id` can resolve the `Future`; unauthorized clicks receive an `"Unauthorized"` alert. Unanswered requests expire after 120 seconds, update the Telegram message to `⌛ Permintaan kedaluwarsa (Otomatis Ditolak)`, remove inline buttons, and return `False`.

### 4. Self-Expanding Skill Library & Long-Term Memory (`memory_manager.py`)
Built around a **"Learn Once, Execute Locally"** workflow:
- **Vector-Indexed Skills**: Verified `.py` solutions created in `HASIL_AI` can be promoted via `promote_to_skill_library` into `./skills/` (`registry.json` + ChromaDB `skill_library` collection). Future matching requests execute directly via `run_saved_skill` without regenerating code.
- **Persistent Long-Term Memory**: Lecturer formatting rules, user corrections, and bug-fix lessons are stored in ChromaDB (`long_term_memory` collection) with a JSONL backup (`learned_skills.jsonl`) and injected into the agent prompt before each run.
- **Multi-Language Self-Healing Sandbox**: `run_and_test_code` supports `.py`, `.c` (`gcc`), `.cpp` (`g++ -std=c++17`), and `.java` (`javac`/`java`) inside the task's `HASIL_AI` sandbox, bounded by `MAX_SELF_HEAL_RETRIES` and `EXECUTION_TIMEOUT_SEC`.

### 5. State-Aware LMS Watcher (`lms_watcher.py`, `database.py`)
- Uses a persistent Chromium context (`./browser_profile`) to monitor the BINUSMAYA dashboard and notification bell.
- `_strip_countdown()` strips standalone countdown tokens (`\b\d+[dhm]\b`, such as `2d 18h` or `45m`) before comparing `Upcoming Class` snapshots against SQLite (`schedule_snapshot`), preventing hourly countdown ticks from triggering false schedule-change alerts while preserving room numbers, F2F/Online modes, and `HH:MM` class times.

---

## Project Structure

```text
C:\ai agent\
├── main.py               # Telegram bot entrypoint, job queue & approval callback wiring
├── model_router.py       # Hybrid router (Ollama local, OpenRouter heavy, Gemini fallback)
├── task_executor.py      # ADK agent runner, tools, JSON guardrail & sensitive action checks
├── approval_manager.py   # Async Telegram InlineKeyboard approval manager & timeout handler
├── lms_watcher.py        # Playwright BINUSMAYA scraper, attachment downloader & countdown filter
├── ai_analyzer.py        # Multimodal Gemini File API analyzer & Windows 11 toast alerts
├── memory_manager.py     # ChromaDB vector store for Skill Library & Long-Term Memory
├── database.py           # SQLite persistence (seen_items, schedule_snapshot)
├── auth.py               # Interactive Microsoft SSO login helper (no hardcoded credentials)
└── .gitignore            # Excludes .env, venv/, *.db, browser_profile/, chroma_db/, downloads/
```

---

## Windows Installation & Setup

### Prerequisites
- **Python 3.11+** (tested with virtual environment `.\venv`)
- **Ollama** installed and running locally (`ollama pull qwen2.5-coder:7b`)
- **Telegram Bot Token** (from `@BotFather`) and your **Telegram Chat/User ID**
- **Gemini API Key** (from Google AI Studio)
- *(Optional)* `gcc`, `g++`, and `javac` in `PATH` if you want the agent to compile C, C++, and Java solutions.

### 1. Create Virtual Environment & Install Dependencies
```powershell
cd "C:\ai agent"
python -m venv venv
.\venv\Scripts\pip.exe install google-adk google-genai litellm python-telegram-bot python-dotenv playwright chromadb python-docx python-pptx winotify requests
.\venv\Scripts\playwright.exe install chromium
```

### 2. Configure `.env`
Create a `.env` file in the project root (`C:\ai agent\.env`):

```env
# --- Core API & Bot Credentials ---
GEMINI_API_KEY=your_gemini_api_key_here
TELEGRAM_BOT_TOKEN=your_telegram_bot_token_here
TELEGRAM_CHAT_ID=your_numeric_telegram_user_id

# --- Sandbox Execution Limits ---
MAX_SELF_HEAL_RETRIES=4
EXECUTION_TIMEOUT_SEC=10

# --- Hybrid Multi-Model Brain (Ollama Local + Gemini Cloud + OpenRouter) ---
OLLAMA_API_BASE=http://localhost:11434
LOCAL_CODER_MODEL=ollama_chat/qwen2.5-coder:7b
OPENROUTER_API_KEY=
HEAVY_DEBUG_MODEL=openrouter/anthropic/claude-3.7-sonnet
```

### 3. Authenticate BINUSMAYA SSO Session
`auth.py` contains **no hardcoded credentials**. It opens a visible Chromium window so you can sign in manually via Microsoft SSO and caches the session locally in `./browser_profile` (git-ignored):

```powershell
.\venv\Scripts\python.exe auth.py
```

### 4. Start the Agent
Make sure Ollama is running (`ollama serve`), then launch the Telegram bot and periodic LMS watcher:

```powershell
.\venv\Scripts\python.exe main.py
```

---

## Security Notes
- Never commit `.env`, `browser_profile/`, `chroma_db/`, or `*.db` files—all are excluded in `.gitignore`.
- All Telegram commands and interactive approval callbacks are restricted to `TELEGRAM_CHAT_ID`.
