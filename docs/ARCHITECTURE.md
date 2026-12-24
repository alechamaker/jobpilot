# Architecture

## Processes

| Container | Command | Role |
|---|---|---|
| `db` | Postgres 17 | All state, including the task queue |
| `api` | `uvicorn jobpilot.web.app:app` | Dashboard and JSON API. Runs migrations on start |
| `worker` | `python -m jobpilot.worker` | Claims and runs tasks; schedules discovery every `DISCOVERY_INTERVAL_MINUTES` |
| `ollama` | Ollama server | Self-hosted models (profile `ollama`) |
| `ollama-pull` | one-shot | Downloads the configured Ollama models |
| `tests` | pytest | Profile `test` |

The dashboard never calls a model or the network itself. Every slow or
external step is a **task**, so the UI stays fast and failures are recorded
on the Activity page.

## Job statuses

```
 new ──prefilter──► filtered            (stored, not scored)
  │
  └─score─► scored (below threshold)
       └──► matched ──🔔──► preparing ──► ready ──preview + confirm──► submitting
                │                          ▲  │                          │
                └─► dismissed              │  └─"I applied myself"─┐     ├─ confirmed ──────► submitted (ACTIVE)
                                           │                       │     ├─ stopped before click ─► needs_manual ─► (fix, preview, confirm)
                                           └──── "it didn't" ◄── submit_unknown ◄─ clicked, no confirmation / crash
                                                                   └── "it went through" ──► submitted
 submitted ─► interviewing ─► offer / rejected / withdrawn
          └─► rejected / no_response / withdrawn
```

**Active applications** are the jobs in `submitted`: applied, with no
response yet. Statuses you can set by hand are listed in
`models.MANUAL_TRANSITIONS`.

## Tables (migrations/001_init.sql)

| Table | Contents |
|---|---|
| `profile` | One JSON row: contact details, preferences, enabled sources |
| `resumes` | Uploaded files (PDF/Typst bytes), extracted text, the cheap-model digest and search terms. One is active |
| `boards` | Greenhouse/Lever/Ashby boards to poll (`manual` or `discovered`) |
| `jobs` | **Every** posting ever seen, deduplicated by `(source, external_id)` and by a company+title fingerprint across sources. Holds the score, reasons and raw payload |
| `companies` | Website, research status, model-written brief (`summary` JSON) |
| `packets` | One per job: form fields (JSON), tailored resume PDF/Typst, cover letter text/PDF, preview screenshot and report, `version` / `preview_version` / `confirmed_version`, `submit_clicked_at`, submit screenshot and report, a frozen snapshot of what was sent |
| `packet_files` | Extra files you uploaded for a form (portfolio, transcript) |
| `job_events` | Per-job timeline |
| `notifications` | Bell items (matches, ready for review, submitted, needs manual, errors) |
| `tasks` | Work queue |
| `app_state` | Key/value (last discovery, next run, Remotive throttle) |

## Task queue (tasks.py)

- `enqueue(kind, payload, dedupe_key=...)`: a partial unique index stops two
  pending tasks from sharing a dedupe key (e.g. `score:42`).
- `claim()` uses `UPDATE … WHERE id = (SELECT … FOR UPDATE SKIP LOCKED LIMIT 1)`,
  so any number of workers can run.
- Failures retry with exponential backoff (30 s, 60 s, …) up to
  `max_attempts`. `PermissionError`, `ValueError` and `KeyError` don't retry.
- `submit` and `autofill_preview` are queued with `max_attempts=1`.
- `requeue_stale()` returns tasks locked for over 45 minutes (crashed worker)
  to the queue, **except `submit`**. A submit that was cut off is marked
  failed and the job goes to `submit_unknown`, so nothing is ever sent twice.
- Slow handlers (prepare, preview, submit, research) commit before their
  model or browser work and re-lock the job row (`SELECT … FOR UPDATE`) only
  to write the result. No row locks are held during slow work.
- When a task finally fails, `worker._on_final_failure` puts the job back in
  a sensible state (for example `preparing` → `matched`, with a notification).

| Task | Priority | Does |
|---|---|---|
| `submit` | 5 | Confirmed autofill submit |
| `autofill_preview` | 10 | Fill + screenshot, no submit |
| `prepare_application`, `regenerate_cover_letter` | 20 | Tailoring, cover letter, fields |
| `digest_resume`, `import_url` | 25 | Resume summary + search terms; add a job by URL |
| `research_company` | 30 | Website brief |
| `score_job` | 60 | Cheap-model match score |
| `discover` | 80 | Fan out to every source |
| `fetch_board` | 90 | One Greenhouse/Lever/Ashby board |

## Models (llm.py, prompts.py)

Two roles, each with its own provider and model:

| Role | Calls per discovery run | Calls per application |
|---|---|---|
| cheap | 1 per new job surviving the pre-filter, 1 per new HN comment, 1 per resume change | 1-2 (company brief, website guess) |
| smart | none | 1-2 (resume; a retry if Typst doesn't compile), 1 cover letter if needed, 1 for custom questions |

Ollama calls send a JSON schema in `format`, so even small models return
valid JSON. `complete_json` also tolerates code fences, `<think>` blocks and
surrounding prose, and retries once.

## Autofill (autofill.py)

1. Open the application URL; if no form is visible, click an "Apply" button.
2. For each packet field: locate it by `id`, then `name`, then visible label.
   File inputs are matched by name (resume, cover). Handles text inputs,
   textareas, native selects (by label or by Greenhouse option value), radio
   and checkbox groups (by fieldset/legend), and React-style comboboxes.
3. Collect required inputs still empty on the page, with their type and
   options.
4. Detect visible CAPTCHA challenges (reCAPTCHA, hCaptcha, Turnstile).
5. Preview: the page is cut off from the network right after the form loads,
   then fields are filled, screenshotted, and it stops. Submit: refuse if
   any field failed to fill or read back, or if (3) or (4) found anything.
   Otherwise commit `submit_clicked_at`, click the submit button **inside the
   form holding the filled fields**, then wait up to 20 s for *new*
   application-confirmation text, or for a move to a
   thank-you/confirmation URL.

Every request the browser makes goes through a route guard that applies the
same private-address rules as `net.safe_get`.
