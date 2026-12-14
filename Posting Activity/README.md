# AI Multi-Agent Social Media Content Automation System

A Windows-first, CLI-driven multi-agent AI automation system built with **Python**, **LangChain (`langchain-google-genai`)**, **LangGraph**, **LangGraph PostgreSQL Checkpointer (`PostgresSaver`)**, **LangSmith**, **Supabase PostgreSQL**, **Google Chrome (Playwright)**, **SMTP Email Reporting**, and **Official LinkedIn & X APIs**.

There is **no React frontend** and **no web dashboard** — the system runs through `START_AUTOMATION.bat` and the Python CLI (`main.py`).

---

## 1. System Architecture

### 8-Agent Multi-Agent Design
1. **Agent 1 — Manager / Orchestrator (`agents/orchestrator.py` + `graph/workflow.py`)**: Controls workflow initialization, shared `WorkflowState`, conditional routing, bounded recovery, human approval enforcement, and final status aggregation.
2. **Agent 2 — Trend Discovery Agent (`agents/trend_agent.py`)**: Uses Google Chrome via Playwright across 7 configurable AI sources, deduplicates by canonical URL + headline fingerprint against Supabase `discovered_topics`, and ranks topics.
3. **Agent 3 — Research Agent (`agents/research_agent.py`)**: Opens the selected article in Google Chrome (with `httpx` fallback if needed), extracts clean text, and synthesizes structured research notes saved in `research_results`.
4. **Agent 4 — Fact-Checking Agent (`agents/fact_checker_agent.py`)**: Audits claims against the extracted source text and returns `VERIFIED`, `PARTIALLY_VERIFIED`, `FAILED`, or `NEEDS_HUMAN_REVIEW`. Critical unsupported claims route to `research_recovery` (bounded by `MAX_FACT_CHECK_LOOPS`).
5. **Agent 5 — LinkedIn Content Agent (`agents/linkedin_agent.py`)**: Generates original professional LinkedIn posts with source references and hashtags (runs in parallel with Agent 6).
6. **Agent 6 — X Content Agent (`agents/x_agent.py`)**: Generates standalone, concise X posts (`<= 280` chars) without truncating LinkedIn posts (runs in parallel with Agent 5).
7. **Agent 7 — Image Creation Agent (`agents/image_agent.py`)**: Independently creates and validates `1200x675` PNG visuals (`IMAGE_PROVIDER` + `IMAGE_FALLBACK_PROVIDER`), persists metadata to `image_assets`, and uploads to Supabase Storage or controlled local `storage/images/`.
8. **Agent 8 — Quality Review Agent (`agents/quality_agent.py`)**: Reviews factual consistency, formatting, character limits, source attribution, and image readiness (`APPROVED`, `NEEDS_REVISION`, `REJECTED`), routing revisions back to the responsible agent (bounded by `MAX_REVISION_LOOPS`).

### LangGraph Workflow & Checkpointing
- `START -> manager_orchestrator -> trend_discovery -> topic_ranking -> topic_selection -> research -> fact_check`
- Conditional fact-check recovery: `fact_check -> research_recovery -> fact_check`
- Parallel content writers: `parallel_content_dispatch -> [linkedin_writer || x_writer] -> image_creation -> quality_review`
- Conditional quality revision loop: `quality_review -> revision_dispatch -> [linkedin_writer | x_writer | image_creation] -> quality_review`
- Human-in-the-loop gate: `human_approval` (uses LangGraph `interrupt()` + Supabase `PostgresSaver` checkpointing)
- Independent parallel publishers: `publishing_decision -> [linkedin_publisher || x_publisher] -> collect_results -> update_supabase -> generate_email_report -> smtp_send -> save_final_log -> END`

---

## 2. Project Structure

```text
Posting Activity/
├── START_AUTOMATION.bat            # Windows BAT launcher
├── main.py                         # Interactive & subcommand CLI
├── requirements.txt
├── .env                            # Local secrets (gitignored)
├── .env.example
├── config/
│   ├── settings.py
│   ├── sources.py                  # 7 default AI sources + extensible custom_sources.json
│   └── model_config.py
├── agents/                         # 8 logical AI agents
├── graph/                          # LangGraph state, nodes, routing, recovery, PostgresSaver
├── tools/                          # Google Chrome Playwright, extractor, image tools, clipboard
├── services/                       # Gemini, LangSmith, Supabase Postgres, Storage, SMTP, Reporting
├── publishers/                     # Deterministic LinkedIn & X official APIs + test mode
├── repositories/                   # Parameterized PostgreSQL CRUD repositories
├── migrations/
│   └── 001_initial_schema.sql      # Idempotent Supabase PostgreSQL schema + RLS
├── storage/                        # articles/, generated_content/, images/, reports/
├── logs/                           # Rotating automation.log
└── tests/                          # Automated pytest suite
```

---

## 3. Windows Setup & Virtual Environment

```powershell
cd "c:\Temp Files\Daily Tasks Automation\Posting Activity"
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\pip.exe install -r requirements.txt
Copy-Item .env.example .env
```

---

## 4. Configuration Guide

### A. Google Gemini (`langchain-google-genai`)
Set in `.env`:
```env
GOOGLE_API_KEY=your_gemini_api_key
GEMINI_API_KEY=your_gemini_api_key
GEMINI_MODEL=gemini-2.5-flash
```
- Startup validates the key and model via `GeminiService.validate_connection()`.
- Never hardcode keys or commit `.env`.

### B. LangSmith Tracing
```env
LANGSMITH_TRACING=true
LANGSMITH_API_KEY=your_langsmith_api_key
LANGSMITH_PROJECT=AI-Content-Automation
```
- Traces LangGraph executions, agent spans, Gemini calls, durations, and errors across the whole run.
- If `LANGSMITH_API_KEY` is omitted or unreachable, the workflow logs a warning and continues safely.

### C. Supabase PostgreSQL & LangGraph Checkpointer
- Direct host `db.<project-ref>.supabase.co:5432` resolves to IPv6 only. On IPv4-only Windows networks, `services/database_service.py` automatically falls back to `DATABASE_POOLER_URL` (Supabase Session Pooler on port `5432`, which supports prepared statements for `PostgresSaver`):
```env
DATABASE_URL=postgresql://postgres:<PERCENT_ENCODED_PASSWORD>@db.mbddmyuaauqkpzcwofpb.supabase.co:5432/postgres
DATABASE_POOLER_URL=postgresql://postgres.mbddmyuaauqkpzcwofpb:<PERCENT_ENCODED_PASSWORD>@aws-1-ap-southeast-2.pooler.supabase.com:5432/postgres?sslmode=require
```
- Percent-encode special characters in passwords (`@` -> `%40`).
- Migrations (`migrations/001_initial_schema.sql`) and `PostgresSaver.setup()` run idempotently on startup and enable Row Level Security on all `public` tables.

### D. Google Chrome (Playwright)
- Auto-detected from `C:\Program Files\Google\Chrome\Application\chrome.exe`. Override with `CHROME_EXECUTABLE_PATH` and toggle live window visibility with `CHROME_HEADLESS=false`.

### E. SMTP Email Reporting
```env
SMTP_HOST=smtp.your-provider.com
SMTP_PORT=587
SMTP_USERNAME=your_email@example.com
SMTP_PASSWORD=your_smtp_password
SMTP_FROM=your_email@example.com
SMTP_TO=recipient@example.com
SMTP_USE_TLS=true
```

### F. Image Provider & Publishing APIs
- `IMAGE_PROVIDER=browser_search` (default): Runs the 4-role image pipeline (`ImageSearchManager` → `ImageFinder` in Google Chrome across source article meta, Openverse, and Wikimedia Commons → `ImageChecker` dimension/format/watermark verification → `ImageMatcher` using Gemini multimodal vision), saving the winning image as `downloads\YYYY-MM-DD.png`. Falls back automatically to `editorial_pillow` if no web candidate passes verification. Supports `editorial_pillow`, `gemini_image`, and `gemini_chat_assisted` as alternative modes.
- **LinkedIn**: Free (`$0`) for personal `Share on LinkedIn` (`w_member_social`). Set `LINKEDIN_ACCESS_TOKEN` and `LINKEDIN_PERSON_URN`.
- **X (Twitter)**: Paid pay-per-use credit model on X Developer Console. Set `X_API_KEY`, `X_API_SECRET`, `X_ACCESS_TOKEN`, `X_ACCESS_TOKEN_SECRET`.
- If platform API credentials are not configured, drafts are saved with `MANUAL_PENDING` status and the CLI triggers the **Assisted Chrome Publishing** workflow: it opens `https://www.linkedin.com/feed/` or `https://x.com/compose/post` in your already-logged-in Google Chrome browser, copies your approved post text to the Windows clipboard, highlights the generated image in Windows Explorer, and records your confirmed post URL in Supabase (or run `publish-manual` anytime for the latest pending workflow).

---

## 5. Running via BAT Launcher & CLI

Launch interactive shell:
```bat
START_AUTOMATION.bat
```

Or run direct commands:
```bat
START_AUTOMATION.bat start
START_AUTOMATION.bat auto
START_AUTOMATION.bat linkedin
START_AUTOMATION.bat twitter
START_AUTOMATION.bat daily-run
START_AUTOMATION.bat serve-aws
START_AUTOMATION.bat linkedin-auth
START_AUTOMATION.bat publish-manual
START_AUTOMATION.bat status
START_AUTOMATION.bat history
START_AUTOMATION.bat report
START_AUTOMATION.bat retry
START_AUTOMATION.bat stop
```

- `auto` (or `start --auto`): Runs the complete pipeline with **zero interactive prompts** (generates the dated PNG into `downloads\YYYY-MM-DD.png`, saves `downloads\YYYY-MM-DD_<wf_id>_posts.txt`, publishes via official APIs if credentials are set, updates Supabase, and sends the SMTP report).
- `linkedin-auth`: Launches the official LinkedIn OAuth 2.0 consent flow in Chrome (`Share on LinkedIn`, free `$0` for personal profiles) and writes `LINKEDIN_ACCESS_TOKEN` and `LINKEDIN_PERSON_URN` into `.env` so future runs publish to LinkedIn automatically.

Test mode (mocks external social publishing and falls back safely if live Gemini quota/key is unavailable):
```bat
START_AUTOMATION.bat start --test-mode --auto-approve APPROVE_BOTH
```

---

## 6. Running Automated Tests

```powershell
cd "c:\Temp Files\Daily Tasks Automation\Posting Activity"
.\.venv\Scripts\python.exe -m pytest tests -v
```

---

## 7. Troubleshooting

- **`direct PostgreSQL host unreachable`**: Your network lacks IPv6 routing; verify `DATABASE_POOLER_URL` uses the Supabase **Session Pooler** (`port 5432`) for your project's region (`aws-1-ap-southeast-2.pooler.supabase.com`).
- **`API_KEY_INVALID` from Gemini**: Generate or verify an active API key in Google AI Studio and update `GEMINI_API_KEY` / `GOOGLE_API_KEY` in `.env`.
- **`SMTP` skipped or failed**: Verify `SMTP_HOST`, `SMTP_PORT`, TLS, and app password in `.env`; reports remain persisted in `email_reports` and `storage/reports/`.

---

## 8. AWS Daily Hosting & One-Click Email Approval

The project supports unattended **daily scheduled execution** on AWS EC2 / Lightsail with **minimal Gemini & scraping calls** and **one-click HMAC-signed email approval links**:

1. **Daily Schedule (`APScheduler` in `approval_server.py`)**:
   - Runs **twice per day** at randomized times inside **`08:00-11:00` AM** and **`16:00-19:00` (4:00-7:00 PM)** IST (`Asia/Kolkata`) for `DAILY_COMMAND` (`start` by default).
   - Discovers trending AI news, researches & fact-checks the top topic, drafts the post, finds & verifies an image (`browser_search`), pauses at `AWAITING_APPROVAL` in Supabase (`PostgresSaver`), and sends an approval email with three signed buttons:
     - **POST**: Resumes the checkpointed workflow in Supabase and publishes the approved post (`APPROVE_LINKEDIN_ONLY` / `APPROVE_X_ONLY` / `APPROVE_BOTH`).
     - **REJECT (Retry Another)**: Reuses the remaining ranked topics already stored in Supabase (`skip_scrape_if_queued=True`, **zero extra web scraping**) and emails you a fresh draft.
     - **TODAY NO POST**: Cancels the checkpointed workflow cleanly (`CANCELLED_TODAY`) without posting.
   - Duplicate link clicks are blocked once `workflow_status` leaves `AWAITING_APPROVAL`.

2. **Minimal API Calls (`MINIMAL_API_CALLS=true`)**:
   - Skips redundant Gemini startup connection pings (validates key presence locally).
   - Skips LLM image query-planning (uses deterministic keyword query expansion).
   - Batches up to 2 candidate thumbnails into **1 single Gemini Vision call** inside `ImageMatcher`.
   - Uses deterministic attribution, length, and file checks in `QualityReviewAgent` instead of an extra LLM audit call.
   - Reuses Supabase queued topics on `REJECT` retries with **0 web-scraping requests**.

3. **Environment Variables for AWS (`.env`)**:
   ```env
   MINIMAL_API_CALLS=true
   APPROVAL_PUBLIC_BASE_URL=https://your-ec2-domain-or-ip:8080
   APPROVAL_WEBHOOK_SECRET=replace-with-random-64-char-hex
   APPROVAL_SERVER_HOST=0.0.0.0
   APPROVAL_SERVER_PORT=8080
   DAILY_SCHEDULE_ENABLED=true
   DAILY_RANDOM_WINDOW_ENABLED=true
   DAILY_WINDOW_START=08:00
   DAILY_WINDOW_END=11:00
   DAILY_PEAK_START=08:00
   DAILY_PEAK_END=11:00
   DAILY_PEAK_WEIGHT=1.0
   DAILY_SECOND_SLOT_ENABLED=true
   DAILY_EVENING_WINDOW_START=16:00
   DAILY_EVENING_WINDOW_END=19:00
   DAILY_TIMEZONE=Asia/Kolkata
   DAILY_COMMAND=start
   ```
   Also configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME` (or `SMTP_USER`), `SMTP_PASSWORD` (or `SMTP_PASS`), `SMTP_FROM`, and `SMTP_TO` so daily approval emails and completion reports deliver, and optionally `GROQ_API_KEY` + `GROQ_MODEL` as an automatic backup LLM fallback if Gemini hits quota or transient errors.

4. **Deploying on AWS EC2**:
   - **Option A — Docker Compose** (`Dockerfile` + `docker-compose.yml`):
     ```bash
     docker compose up -d --build
     ```
   - **Option B — Ubuntu EC2 systemd** (`aws/systemd-ai-automation.service`):
     Install dependencies (`pip install -r requirements.txt && playwright install chromium`), place `.env` in the app directory, copy `aws/systemd-ai-automation.service` to `/etc/systemd/system/`, and enable:
     ```bash
     sudo systemctl enable --now ai-automation-approval
     ```
   - Open inbound TCP port `8080` (or terminate HTTPS with Nginx/Caddy in front of `127.0.0.1:8080`) so `POST` / `REJECT` / `TODAY NO POST` email links reach `GET /approve`, and check `GET /health` to verify DB connectivity and `next_run`.
   - **X (Twitter) with `DAILY_COMMAND=start`**: Add X API keys (`X_API_KEY`, etc.) for direct EC2 publishing, or leave X keys empty and run `START_AUTOMATION.bat sync-x-tagui` on Windows to auto-post any email-approved EC2 X drafts via TagUI.
