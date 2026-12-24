# jobpilot

A self-hosted job search pipeline. It finds postings, scores them against
your resume with a small local model, researches the company, tailors your
resume and cover letter with a larger model, shows you every field it plans
to send, and submits the application with a headless browser **only after
you confirm**.

Everything runs on your machine with `docker compose`. No accounts, no
subscriptions. Paid models (the Claude API or any OpenAI-compatible API) are
optional, and you can choose them separately for each model role.

```
 sources ──► discovery ──► pre-filter ──► cheap model scores ──► 🔔 match
                                                                      │
                                                        you: "Prepare"│
                                                                      ▼
   company research (website brief) ◄──── prepare ────► smart model tailors
                                                         resume + cover letter
                                                         + answers questions
                                                                      │
                                                                      ▼
            you review every field ──► autofill preview (screenshot, no submit)
                                                                      │
                                                     you: "Confirm & submit"
                                                                      ▼
                         headless Chromium fills + submits ──► Active applications
                         (stops on CAPTCHA / unknown field ──► "needs manual")
```

---

## Tech stack

| Layer | What | Why |
|---|---|---|
| Backend | **Python 3.12**: FastAPI (dashboard + JSON API) and a worker process | One language for the web app, the scraping and the model calls |
| Database | **PostgreSQL 17** | Stores every job ever seen, plus packets, events, notifications, and the work queue |
| Queue | Postgres table claimed with `FOR UPDATE SKIP LOCKED` | No Redis or broker to run; you can run several workers safely |
| Dashboard | Server-rendered Jinja templates, about 60 lines of plain JS, no build step | No npm dependencies at all |
| Models | **Ollama** (default; `qwen3:4b` cheap, `qwen3:14b` smart), or the Claude API, or any OpenAI-compatible server (llama.cpp, vLLM, LM Studio) | Self-hosting is always possible; each role is configured separately |
| PDFs | **Typst** (via the `typst` Python package) | Clean resume and cover-letter typesetting. If you upload a `.typ` resume, its own design is kept |
| Autofill | **Playwright + Chromium** | Fills Greenhouse, Lever, Ashby and plain HTML forms |
| Deploy | Docker Compose, with an optional NVIDIA GPU override | One command |

Python dependencies are pinned **with hashes** and were resolved with a
14-day cooldown. See [docs/SECURITY.md](docs/SECURITY.md).

---

## Quick start

**You need:** Docker with Compose v2.20+. For GPU inference, you also need an
NVIDIA driver and the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html).
Plan on about 15 GB of disk: roughly 12 GB of models plus a 2 GB image.

```bash
cd jobpilot
cp .env.example .env          # defaults: GPU + Ollama with qwen3:4b / qwen3:14b
docker compose up -d --build  # first run builds the image and downloads both models
docker compose logs -f ollama-pull   # wait for "models ready" (several GB)
```

Open **http://localhost:8080**.

The dashboard only listens on 127.0.0.1. Postgres and Ollama aren't published
to the host at all.

### First-time setup (in the dashboard)

1. **Settings → Resume:** upload a `.pdf` or a single-file `.typ` resume. The
   cheap model summarises it and writes the search terms that discovery uses.
   They appear under the resume after a minute.
2. **Settings → Contact details:** enter your name, email, phone, links, work
   authorization and sponsorship. These fill the forms. Use *Extra facts* for
   things like salary expectations and notice period, so the smart model can
   answer custom questions.
3. **Settings → What to look for:** set target titles, keywords, exclusions,
   locations or remote-only, the score threshold that triggers a notification
   (default 70), and the cover-letter policy.
4. **Settings → Company boards:** paste careers URLs of companies you like,
   e.g. `https://job-boards.greenhouse.io/acme`, `https://jobs.lever.co/acme`
   or `https://jobs.ashbyhq.com/acme`. Boards linked from other sources are
   added automatically; you can switch that off.
5. **Dashboard → Run discovery now.** After that it runs every 6 hours
   (`DISCOVERY_INTERVAL_MINUTES`).

### Applying to a job

1. A 🔔 notification appears for each match. Open it to see the score, the
   model's reasons, and the posting.
2. Click **Prepare application**. In the background:
   - the company's website is found and summarised (*About <company>*);
   - your resume is tailored. A `.typ` resume is edited in place, and a PDF is
     rewritten into the built-in template;
   - a cover letter is written **if the posting or form asks for one**, or
     always/never, per your settings. You can also click *Write one anyway*;
   - the form's fields are built. For Greenhouse this is the **exact form**
     from its API, custom questions included. The smart model drafts the
     answers it can.
3. Review **Everything that will be submitted**. Fields that need attention
   are highlighted (low-confidence answers, voluntary EEO questions defaulted
   to *decline*, required fields left empty). Edit anything, then click
   **Save & mark reviewed**.
   If a form asks for another file (portfolio, transcript), upload it right in
   that row.
4. **Run autofill preview** (required). It opens the real form, fills it, and
   shows a screenshot. The page is cut off from the network while it does
   this, and nothing is submitted. Any required field on the page that your
   packet doesn't cover is added to your list, with its dropdown options, so
   you can fill it. **Any change you save after a preview means previewing
   again**: you always confirm what you last saw.
   **Wrong form?** If the preview opened the wrong page (common for HN posts,
   where the cheap model picks the link), paste the real application link
   under the preview, or click one of the links found in the posting. Changing
   the link cancels the old preview and any confirmation. For HN posts, a link
   the model proposes is kept only if it actually appears in the comment.
5. Tick *I've reviewed everything* and click **Confirm & submit**. Autofill
   fills the form again, clicks the submit button of that form, and waits for
   an application-confirmation message.
   - On success, the job moves to **Active applications** (submitted, no
     response yet).
   - If anything is off **before** the click (a CAPTCHA, an unknown required
     field, a value that won't fill), it sends nothing, moves the job to
     **needs manual**, and keeps a screenshot. Use the *copy* buttons and the
     form link to finish it yourself, then click **I applied to this myself**.
   - If it clicked but saw no confirmation, the job moves to **did it go
     through?** (`submit_unknown`). Check your email, then pick *It went
     through* or *It didn't*. It never offers to submit again until you've
     answered.
6. When you hear back, set the job to *interviewing*, *rejected*, *offer*,
   *withdrawn* or *no response*. It then leaves the active list.

You can also add any job by URL from **Jobs → Add job**.

---

## How it works

**Discovery** (`backend/jobpilot/discovery.py`) pulls from:

| Source | API | Notes |
|---|---|---|
| Greenhouse / Lever / Ashby boards | free public JSON (`boards-api.greenhouse.io`, `api.lever.co`, `api.ashbyhq.com`) | One task per board. Lever EU boards (`jobs.eu.lever.co`) aren't supported yet |
| Remotive | `remotive.com/api/remote-jobs` | Fetched at most once every 6 hours, per Remotive's terms. Listings are delayed 24 hours. The job page links back to the Remotive posting, as the terms ask |
| Arbeitnow | `arbeitnow.com/api/job-board-api` | Two pages (about 600 jobs). Europe-heavy. Personal use only, per its terms |
| HN "Who is hiring?" | `hn.algolia.com` | The cheap model's search terms query the newest thread, and the cheap model turns each free-text comment into roles. Comments already stored aren't sent to the model again |

**Every posting is stored** (requirement 12), including ones the pre-filter
rejects (status `filtered`). A posting seen through two sources is stored once.

**Matching** (`matching.py`) has two stages. First, free keyword rules: the
title must contain all the words of a search term (in any order) or one of
your keywords, plus exclusions, location/remote, and age. Then the cheap model
scores each surviving job from 0 to 100 against a digest of your resume. A
dealbreaker caps the score at 30. A score at or above your threshold creates a
**notification**.

**Company research** (`research.py`) looks for the website in this order: a
URL you set, the HN post's link, links in the posting that resemble the
company name, the apply URL's domain, then the cheap model's guess, which is
kept only if the page mentions the company. It then reads the homepage and up
to three about/product pages and writes a brief. If it can't find a site, the
brief is based on the posting and says so.

**Tailoring** (`tailoring.py`) tells the smart model to reorder, rephrase and
trim, and never to invent anything. Two automatic checks flag invented
content: employers not in your original resume, and numbers or metrics not in
your original resume. Flags show as ⚠ warnings above the PDF.

**Submission safety** (`submission.py`, `web/app.py`, `autofill.py`):
- Every change to a packet bumps its version. Confirming records the version
  on your screen. The worker submits only if the packet is still exactly
  that version, so a background task finishing late can't change what's
  sent.
- Confirming requires a clean preview of the current version, no empty
  required fields (files included), no unreviewed flags, and no background
  work running on that job.
- Background tasks re-check the job under a row lock before writing, and
  never touch a submitted application.
- Submit tasks never retry, and an interrupted submit is never re-run. A
  "button clicked" marker is committed first, so any doubt lands in *did it
  go through?*, never in a second application.
- Values are read back after filling, dropdowns are only picked on a real
  match, and "submitted" needs new application-confirmation text.
- It never tries to solve a CAPTCHA. It hands the job back to you.
- Dashboard POSTs from other sites are rejected (CSRF), unknown `Host`
  headers are refused (DNS rebinding), and the browser can't reach private
  network addresses.

More in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## Configuration

All settings are in `.env` (see `.env.example`). The important ones:

| Variable | Default | Meaning |
|---|---|---|
| `COMPOSE_FILE` | `docker-compose.yml:docker-compose.gpu.yml` | Drop the GPU file for CPU-only |
| `COMPOSE_PROFILES` | `ollama` | Clear it if you only use API models (no Ollama container) |
| `CHEAP_PROVIDER` / `CHEAP_MODEL` | `ollama` / `qwen3:4b` | Search terms, HN extraction, scoring, company briefs |
| `SMART_PROVIDER` / `SMART_MODEL` | `ollama` / `qwen3:14b` | Resume, cover letter, application answers |
| `RESEARCH_MODEL_ROLE` | `cheap` | Use `smart` for better company briefs |
| `CHEAP_NUM_CTX` / `SMART_NUM_CTX` | `8192` / `16384` | Ollama context sizes. Lower them if you run out of VRAM |
| `ANTHROPIC_API_KEY` | empty | Needed only if a role uses `anthropic` |
| `OPENAI_BASE_URL` / `OPENAI_API_KEY` | | For `openai` (any OpenAI-compatible server) |
| `DISCOVERY_INTERVAL_MINUTES` | `360` | `0` means manual runs only |
| `RESUME_PAPER` | `us-letter` | or `a4` |
| `JOBPILOT_PORT` | `8080` | Dashboard port on 127.0.0.1 |
| `DASHBOARD_PASSWORD` | empty | Adds HTTP basic auth if you expose the port |
| `ALLOWED_HOSTS` | `localhost,127.0.0.1` | Add a hostname if you reach it by another name |

**Model choices.**
- **12 GB+ NVIDIA GPU (default):** `qwen3:4b` + `qwen3:14b`. Ollama swaps them
  in and out of VRAM as needed.
- **8 GB GPU:** use `qwen3:8b` as the smart model, or lower `SMART_NUM_CTX`.
- **CPU only:** remove the GPU file from `COMPOSE_FILE`, and consider
  `qwen3:1.7b` / `qwen3:8b`. Expect each tailoring to take minutes.
- **Claude for quality where it counts:**
  `SMART_PROVIDER=anthropic`, `SMART_MODEL=claude-sonnet-5-6`,
  `ANTHROPIC_API_KEY=...`, and keep the cheap role on Ollama. Only a handful
  of calls per application go to the API.

After changing models, run `docker compose up -d` again. `ollama-pull`
fetches any new Ollama model.

---

## Operating it

```bash
docker compose ps                       # health
docker compose logs -f worker           # what the background worker is doing
docker compose exec db psql -U jobpilot # poke at the data (SELECT status, count(*) FROM jobs GROUP BY 1;)
docker compose exec db pg_dump -U jobpilot jobpilot > backup.sql   # backup
docker compose down                     # stop (data stays in the pgdata/ollama volumes)
```

The **Activity** page lists every background task, with its errors.

### Running the tests

```bash
docker compose --profile test run --rm tests
```

This creates a scratch `jobpilot_test` database on the first Postgres start
and runs the suite (113 tests, about 2 minutes). Covered: the queue, every
source adapter, matching, discovery, tailoring and its checks for invented
content, company research, SSRF guards, the dashboard routes and CSRF/host
checks, the version/confirm/submit safety rules and their race conditions,
and **real-browser autofill** against local fake forms. The browser tests
include the CAPTCHA and unknown-field stops, a decoy newsletter form, a plain
"Thanks!" that must not count, and a page whose scripts try to leak what's
typed during a preview.

To run the tests without Docker, point `TEST_DATABASE_URL` at a scratch database:

```bash
cd backend
python -m venv .venv && . .venv/bin/activate
pip install --require-hashes --no-deps -r requirements.txt -r requirements-dev.txt
TEST_DATABASE_URL=postgresql://user:pass@localhost/jobpilot_test python -m pytest
# Browser tests use BROWSER_EXECUTABLE, a system Chrome/Chromium, or `python -m playwright install chromium`.
```

---

## Troubleshooting

| Symptom | Fix |
|---|---|
| Resume stays "Analysing…" | Check `docker compose logs ollama-pull`; the models may still be downloading. Then look at the error on the **Activity** page |
| `Ollama model ... not found` | `docker compose exec ollama ollama pull qwen3:14b` (or re-run `docker compose up -d`) |
| `could not select device driver "nvidia"` | Install the NVIDIA Container Toolkit, or remove `:docker-compose.gpu.yml` from `COMPOSE_FILE` |
| Out of VRAM / very slow | Lower `SMART_NUM_CTX`, or use `qwen3:8b` for the smart model |
| A board shows a 404 error | Wrong board name. Open the company's careers page and copy the slug from the Greenhouse/Lever/Ashby URL |
| Autofill always "needs manual" on one site | Look at the preview screenshot and report. The site may use a CAPTCHA (common on Lever) or custom widgets. Finish it by hand with the copy buttons |
| Dashboard says "Invalid host header" | You reached it by a name not in `ALLOWED_HOSTS`; add it |
| Port 8080 taken | Set `JOBPILOT_PORT` |

---

## Limitations, honestly

- **Previews run offline** once the form loads (to protect your data), so
  autocomplete fields that fetch their options on demand may show as "didn't
  fill" in a preview. Fill those on the site yourself, or adjust the value.
- **Autofill is best-effort.** Greenhouse forms are known exactly, from the
  API. Lever, Ashby and other forms are matched by field name and visible
  label, so custom widgets can defeat it. Many ATSs use CAPTCHAs. The safety
  design means failures always fall back to you, never to a silent half-submit.
- **Local models write rougher prose** than frontier APIs. Read the cover
  letter, always. The checks for invented employers and numbers catch the
  worst mistakes, not every one.
- **Responses aren't read from your email.** You mark interviews and
  rejections yourself.
- Typst resumes must be **one self-contained file**. Imports of local files
  aren't uploaded. Typst Universe `@preview` packages are downloaded when
  compiling.

## Project layout

```
docker-compose.yml, docker-compose.gpu.yml, .env.example
db/init/                      first-start SQL (creates the test database)
scripts/audit_deps.py         checks pinned packages against PyPI metadata
scripts/update_deps.sh        re-locks dependencies with a cooldown
docs/ARCHITECTURE.md          data model, statuses, task queue
docs/SECURITY.md              supply chain and safety design
backend/
  Dockerfile, requirements*.txt (hash-pinned), pyproject.toml
  jobpilot/
    web/                      FastAPI app, templates, static CSS/JS
    sources/                  ats.py (Greenhouse/Lever/Ashby), feeds.py, hn.py
    discovery.py matching.py research.py tailoring.py fields.py
    autofill.py submission.py importer.py resume.py
    llm.py prompts.py net.py worker.py tasks.py repo.py db.py models.py config.py
    migrations/001_init.sql   typst_templates/
  tests/
```
