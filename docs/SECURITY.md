# Security and safety

## Supply chain (PyPI / npm)

- **No npm at all.** The dashboard is server-rendered HTML with one small
  hand-written JS file.
- **11 direct Python dependencies**, all widely used, upstream-maintained
  projects: FastAPI, uvicorn, Jinja2, python-multipart, psycopg (+ pool),
  httpx, pypdf, beautifulsoup4, typst, playwright. The model clients use plain
  HTTP, so no vendor SDKs are installed.
- **Hash-pinned lock files.** `requirements.txt` and `requirements-dev.txt`
  list every transitive package with its sha256 hashes, and the Dockerfile
  installs with `pip install --require-hashes --no-deps`. A tampered or
  substituted file fails the build.
- **Cooldown.** The lock was resolved with `uv pip compile --exclude-newer
  2026-12-09`, so no package version less than two weeks old was eligible.
  Freshly compromised releases are usually caught and yanked within days.
- **Audit script.** `python scripts/audit_deps.py backend/requirements.txt`
  prints each pinned package's age, source repository and summary, as a quick
  check against typosquats. At lock time every package was at least 14 days
  old and pointed at its expected upstream repository.
- **Updating:** `scripts/update_deps.sh` re-locks with a fresh cooldown date.
  Then run the audit and review the diff before committing.
- **Container images** come from official sources, pinned by tag:
  `python:3.12-slim-bookworm`, `postgres:17-alpine`, `ollama/ollama:0.40.21`.
  Chromium is downloaded by Playwright from Microsoft's CDN, matched to the
  pinned `playwright` version. For extra assurance, pin images by digest
  (`docker image inspect --format '{{index .RepoDigests 0}}' <image>`).

## Network exposure

- The dashboard is published on `127.0.0.1` only. Postgres and Ollama aren't
  published at all.
- `TrustedHostMiddleware` rejects unexpected `Host` headers (DNS rebinding).
- `SameOriginMiddleware` rejects cross-site POSTs (CSRF), so a malicious web
  page can't press "Confirm & submit" on your local dashboard.
- Optional HTTP basic auth: `DASHBOARD_PASSWORD`.

## Untrusted content

Job postings, HN comments and company websites are untrusted.

- **SSRF:** every URL that comes from them is fetched through `net.safe_get`
  (also used by autofill), which refuses non-http(s) schemes and any host
  resolving to a private, loopback, link-local or reserved address, checked
  on every redirect hop, with a 3 MB cap on downloads. A posting can't make the
  worker reach Postgres, Ollama, your router or cloud metadata endpoints. The
  autofill browser applies the same check to **every** request it makes,
  including redirects, scripts and images. Known gap: a hostile DNS server
  could answer differently between the check and the connection (DNS
  rebinding). That's acceptable for a personal tool, but don't run the
  worker on a network where that matters.
- **Preview isolation:** once the application form has loaded, the preview
  browser is cut off from the network, so a page's scripts can't send out the
  details and resume typed into it. (Side effect: autocomplete widgets that
  load their options on demand may show as "didn't fill" in a preview. They
  work during the real submit.)
- **Prompt injection:** each prompt marks this text as data. The models have
  no tools and can't act. Their output becomes *draft* fields that you review
  before anything is sent. When the smart model edits your Typst resume, a
  posting could try to get it to add invisible text, so the job page shows
  **all text inside the PDF**, invisible text included.
- **XSS:** Jinja autoescaping is on, no template uses `|safe`, and outbound
  links open with `rel="noopener noreferrer"`. Only `http(s)` URLs are stored
  as job or apply links.

## Submission guarantees

1. **You submit what you last saw.** Every change to a packet bumps its
   version: your edits, uploads, a new cover letter, fields a preview adds.
   Confirming records the version shown on your page (a stale tab is
   refused). The worker submits only if the packet is still at exactly that
   version.
2. **Preview first.** Confirming requires an autofill preview of the current
   version that filled every field without errors, every required field
   filled (files included), every flagged field reviewed, and no background
   work running on that job.
3. **Background tasks can't undo a submission.** Prepare, preview and
   cover-letter tasks lock the job row and re-check its status before
   writing. Results from a job that changed meanwhile (dismissed, submitted)
   are thrown away, and a submitted packet is never rewritten.
4. **No double sends.** Submit tasks never retry, and an interrupted submit
   is never re-run. Before clicking submit, the worker commits a
   `submit_clicked_at` marker on a separate connection. After that point, any
   failure or missing confirmation leads to **submit_unknown** ("did it go
   through?"), never to a state that invites you to submit again. The
   worker's `stop_grace_period` (3 minutes) lets an in-flight submit finish
   during restarts.
5. **Strict filling.** Each value is read back after filling. Dropdowns and
   choices are picked only when an option matches, with no guessing. Any
   fill error, missing required field, unknown required field or CAPTCHA
   stops the submit *before* the click. The button pressed is the one inside
   the form that was filled, and "submitted" requires new
   application-confirmation text after the click, not just any "thanks".
6. CAPTCHAs are never solved or bypassed. The job is handed back to you.
7. A snapshot of exactly what was sent (`packets.submitted_fields`) and a
   screenshot are stored.

## Secrets

`.env` holds your API keys (if any) and is git-ignored. Your resume and
contact details live only in your Postgres volume. Nothing is sent anywhere
except the APIs you configure and the employers you confirm.
