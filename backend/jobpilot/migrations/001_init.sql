-- Initial schema for jobpilot.

-- Single-row table holding the candidate's preferences and contact details.
CREATE TABLE profile (
    id          int PRIMARY KEY DEFAULT 1 CHECK (id = 1),
    data        jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
INSERT INTO profile (id) VALUES (1);

CREATE TABLE resumes (
    id            bigserial PRIMARY KEY,
    filename      text NOT NULL,
    kind          text NOT NULL CHECK (kind IN ('pdf', 'typst')),
    content       bytea NOT NULL,
    text          text NOT NULL,
    digest        jsonb,            -- cheap-model summary of the resume
    search_terms  jsonb,            -- cheap-model search keywords
    is_active     boolean NOT NULL DEFAULT false,
    created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX resumes_one_active ON resumes (is_active) WHERE is_active;

-- Company career boards on Greenhouse / Lever / Ashby that get polled.
CREATE TABLE boards (
    id               bigserial PRIMARY KEY,
    ats              text NOT NULL CHECK (ats IN ('greenhouse', 'lever', 'ashby')),
    token            text NOT NULL,
    company_name     text,
    enabled          boolean NOT NULL DEFAULT true,
    origin           text NOT NULL DEFAULT 'manual' CHECK (origin IN ('manual', 'discovered')),
    last_fetched_at  timestamptz,
    last_error       text,
    created_at       timestamptz NOT NULL DEFAULT now(),
    UNIQUE (ats, token)
);

CREATE TABLE companies (
    id                bigserial PRIMARY KEY,
    name              text NOT NULL,
    normalized_name   text NOT NULL UNIQUE,
    website           text,
    website_source    text,          -- posting | guess | user
    summary           jsonb,
    research_status   text NOT NULL DEFAULT 'none'
                      CHECK (research_status IN ('none', 'queued', 'done', 'failed')),
    research_error    text,
    researched_at     timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE jobs (
    id                 bigserial PRIMARY KEY,
    source             text NOT NULL,     -- greenhouse | lever | ashby | remotive | arbeitnow | hn | manual
    external_id        text NOT NULL,
    url                text NOT NULL,
    apply_url          text,
    title              text NOT NULL,
    company_id         bigint REFERENCES companies(id) ON DELETE SET NULL,
    company_name       text NOT NULL,
    location           text,
    remote             boolean,
    description        text NOT NULL DEFAULT '',
    posted_at          timestamptz,
    ats                text CHECK (ats IN ('greenhouse', 'lever', 'ashby')),
    ats_token          text,
    ats_job_id         text,
    fingerprint        text NOT NULL,
    status             text NOT NULL DEFAULT 'new' CHECK (status IN (
                         'new', 'filtered', 'scored', 'matched', 'dismissed',
                         'preparing', 'ready', 'submitting', 'needs_manual', 'submit_unknown',
                         'submitted', 'interviewing', 'offer', 'rejected',
                         'withdrawn', 'no_response')),
    status_changed_at  timestamptz NOT NULL DEFAULT now(),
    match_score        int,
    match_reason       text,
    match_detail       jsonb,
    raw                jsonb,
    discovered_at      timestamptz NOT NULL DEFAULT now(),
    updated_at         timestamptz NOT NULL DEFAULT now(),
    UNIQUE (source, external_id)
);
CREATE INDEX jobs_status ON jobs (status);
CREATE INDEX jobs_fingerprint ON jobs (fingerprint);
CREATE INDEX jobs_company ON jobs (company_id);

-- Everything that will be sent to the employer, reviewed before submission.
CREATE TABLE packets (
    id                   bigserial PRIMARY KEY,
    job_id               bigint NOT NULL UNIQUE REFERENCES jobs(id) ON DELETE CASCADE,
    fields               jsonb NOT NULL DEFAULT '[]'::jsonb,
    resume_typst         text,
    resume_pdf           bytea,
    resume_warnings      jsonb NOT NULL DEFAULT '[]'::jsonb,
    needs_cover_letter   boolean NOT NULL DEFAULT false,
    cover_letter_reason  text,
    cover_letter         text,
    cover_letter_pdf     bytea,
    model_info           jsonb NOT NULL DEFAULT '{}'::jsonb,
    preview_screenshot   bytea,
    preview_report       jsonb,
    preview_at           timestamptz,
    confirmed_at         timestamptz,
    submit_screenshot    bytea,
    submit_report        jsonb,
    submitted_at         timestamptz,
    submitted_fields     jsonb,         -- frozen snapshot of what was sent
    -- Every write bumps version. Confirm records the version you saw; submit
    -- refuses unless it is still current and was previewed.
    version              int NOT NULL DEFAULT 0,
    preview_version      int,
    confirmed_version    int,
    submit_clicked_at    timestamptz,   -- set (and committed) just before the submit click
    created_at           timestamptz NOT NULL DEFAULT now(),
    updated_at           timestamptz NOT NULL DEFAULT now()
);

-- Extra files a form asks for (portfolio, transcript...), uploaded by you.
CREATE TABLE packet_files (
    id          bigserial PRIMARY KEY,
    job_id      bigint NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    key         text NOT NULL,
    filename    text NOT NULL,
    content     bytea NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (job_id, key)
);

CREATE TABLE job_events (
    id          bigserial PRIMARY KEY,
    job_id      bigint NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    kind        text NOT NULL,
    message     text NOT NULL,
    data        jsonb,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX job_events_job ON job_events (job_id, created_at);

CREATE TABLE notifications (
    id          bigserial PRIMARY KEY,
    job_id      bigint REFERENCES jobs(id) ON DELETE CASCADE,
    kind        text NOT NULL,
    title       text NOT NULL,
    body        text NOT NULL DEFAULT '',
    read_at     timestamptz,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX notifications_unread ON notifications (created_at DESC) WHERE read_at IS NULL;

-- Durable work queue (claimed with SELECT ... FOR UPDATE SKIP LOCKED).
CREATE TABLE tasks (
    id            bigserial PRIMARY KEY,
    kind          text NOT NULL,
    payload       jsonb NOT NULL DEFAULT '{}'::jsonb,
    dedupe_key    text,
    status        text NOT NULL DEFAULT 'queued'
                  CHECK (status IN ('queued', 'running', 'done', 'failed')),
    priority      int NOT NULL DEFAULT 100,     -- lower runs first
    attempts      int NOT NULL DEFAULT 0,
    max_attempts  int NOT NULL DEFAULT 3,
    run_after     timestamptz NOT NULL DEFAULT now(),
    locked_at     timestamptz,
    error         text,
    result        jsonb,
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX tasks_ready ON tasks (priority, run_after) WHERE status = 'queued';
CREATE UNIQUE INDEX tasks_dedupe_open ON tasks (dedupe_key)
    WHERE dedupe_key IS NOT NULL AND status IN ('queued', 'running');

CREATE TABLE app_state (
    key         text PRIMARY KEY,
    value       jsonb NOT NULL,
    updated_at  timestamptz NOT NULL DEFAULT now()
);
