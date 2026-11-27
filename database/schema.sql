-- Discovered jobs, one row per unique listing per source.
-- UNIQUE(source, external_id) is what stops the same LinkedIn/Greenhouse
-- listing from being inserted twice across repeated search runs.
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source TEXT NOT NULL,              -- linkedin | naukri | indeed | wellfound | greenhouse | lever | ashby | career_page
    external_id TEXT NOT NULL,         -- source's own job id / URL slug, used for de-dup
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    location TEXT,
    remote_type TEXT,                  -- remote | hybrid | onsite
    url TEXT NOT NULL,
    description TEXT,
    salary_range TEXT,
    relevance_score REAL,
    discovered_at TEXT NOT NULL,       -- ISO 8601 timestamp
    -- A hiring post is a first-class opportunity, not a lesser job row. Indian
    -- startups routinely never touch a job board: they write "we're hiring, mail
    -- me at x@y.com" in a feed post, and that channel is invisible to every ATS
    -- connector. These columns carry what a post has and a board listing doesn't.
    kind TEXT NOT NULL DEFAULT 'board',  -- board | social_post
    post_text TEXT,                    -- the original post, kept verbatim for drafting
    posted_by TEXT,                    -- who wrote it
    posted_by_profile TEXT,            -- their profile URL
    contact_email TEXT,                -- the address published *in* the post
    apply_instructions TEXT,           -- "DM me", "mail your CV", "apply by Friday"
    UNIQUE (source, external_id)
);

-- One application record per job. UNIQUE(job_id) is the duplicate-application
-- guard: a job can only be applied to once through this system.
CREATE TABLE IF NOT EXISTS applications (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id INTEGER NOT NULL REFERENCES jobs (id),
    company TEXT NOT NULL,
    role TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'discovered',  -- discovered | tailored | applied | rejected | interview | offer
    applied_at TEXT,
    resume_version TEXT,               -- filename/hash of the tailored PDF used
    recruiter_name TEXT,
    recruiter_contact TEXT,
    outreach_sent INTEGER NOT NULL DEFAULT 0,   -- 0/1 boolean
    interview_stage TEXT,
    offer INTEGER NOT NULL DEFAULT 0,           -- 0/1 boolean
    notes TEXT,
    UNIQUE (job_id)
);

-- Hiring contacts discovered per company. Separate from applications.recruiter_*
-- because the strategy is outreach-first: most companies get cold-emailed with
-- no application row at all, and a company usually publishes more than one
-- usable address (careers@ plus a named recruiter, say), which a single
-- recruiter_name/recruiter_contact pair on applications cannot hold.
-- `email` is nullable because a recruiter confirmed on LinkedIn may have a
-- name, a title and a profile but no published address - they are reached by
-- DM instead. The two partial-uniqueness indexes below are what keep both
-- kinds de-duplicated: SQLite treats NULLs as distinct in a UNIQUE index, so
-- email rows collide only with email rows and profile rows only with profiles.
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    name TEXT,                         -- best-effort, only when published alongside the address
    title TEXT,
    channel TEXT NOT NULL DEFAULT 'email',  -- email | linkedin
    email TEXT,                        -- null for a LinkedIn-only contact
    profile_url TEXT,                  -- null for an email-only contact
    source TEXT NOT NULL,              -- job_description | company_site | pattern | linkedin
    source_url TEXT,                   -- where it was published; empty for pattern guesses
    confidence REAL NOT NULL,          -- 0..1, see recruiter_agent.SOURCE_CONFIDENCE
    verified INTEGER NOT NULL DEFAULT 0,  -- 1 = seen published somewhere, 0 = constructed guess
    job_id INTEGER REFERENCES jobs (id),  -- set when the address came from a specific posting
    discovered_at TEXT NOT NULL,       -- ISO 8601 timestamp
    -- Deliverability state, kept separate from `verified`.
    --
    -- `verified` answers "did a human or a company publish this?", which is a
    -- fact about provenance and never changes. Whether the mailbox still
    -- accepts mail is a different question with a different lifetime, and
    -- overloading one column with both lost the distinction: an address retired
    -- for bouncing became indistinguishable from a pattern guess that was never
    -- checked, so a re-check could not tell what still needed checking.
    mailbox_status TEXT,               -- null = never checked; else a verify_agent STATUS_*
    checked_at TEXT,                   -- ISO 8601; when mailbox_status was last written
    retired_reason TEXT,               -- why this is out of rotation; null = still in play
    risk_score REAL,                   -- 0..1 from list_hygiene.score; higher = likelier to bounce
    UNIQUE (company, email),
    UNIQUE (company, profile_url)
);

-- What each recipient domain has actually done with our mail.
--
-- A compiled directory lists many people at one employer, and the addresses
-- share a pattern ("first.last@"). When one of them hard-bounces, the others
-- are not independent guesses: either the pattern is wrong for that employer or
-- the directory's snapshot of it is stale. Recording the outcome per domain is
-- what lets one bounce protect the siblings behind it instead of costing four
-- more sends to learn the same thing four times.
CREATE TABLE IF NOT EXISTS domain_health (
    domain TEXT PRIMARY KEY,
    mx_host TEXT,                      -- best-preference MX, for provider fingerprinting
    sent INTEGER NOT NULL DEFAULT 0,
    bounced INTEGER NOT NULL DEFAULT 0,
    last_bounce_at TEXT,
    last_sent_at TEXT,
    status TEXT NOT NULL DEFAULT 'unknown'  -- unknown | ok | suspect | dead
);

-- Checkpoints marking when the list was last cleaned.
--
-- The campaign circuit breaker measures bounce rate over recent sends. Without
-- a checkpoint it measures them over sends made against the *old* list, which
-- makes the breaker unrecoverable: it halts sending, and the clean sends that
-- would bring the rate back down are exactly what it has forbidden. A cleaning
-- run records a row here, and the breaker only counts what happened after it.
CREATE TABLE IF NOT EXISTS hygiene_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at TEXT NOT NULL,              -- ISO 8601
    checked INTEGER NOT NULL DEFAULT 0,
    retired INTEGER NOT NULL DEFAULT 0,
    note TEXT
);

-- Every outreach message, drafted or sent. This table is the audit trail and
-- the rate limiter in one: daily caps and send spacing are both computed from
-- `sent_at`, so a crash mid-run can never reset the day's count and let the
-- agent blow through the sending limit on a retry.
CREATE TABLE IF NOT EXISTS outreach (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    contact_id INTEGER NOT NULL REFERENCES contacts (id),
    job_id INTEGER REFERENCES jobs (id),
    company TEXT NOT NULL,
    channel TEXT NOT NULL,             -- email | linkedin
    subject TEXT,                      -- null for LinkedIn messages
    body TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'drafted',  -- drafted | sent | failed | skipped
    resume_pdf TEXT,                   -- the tailored PDF attached, if any
    drafted_at TEXT NOT NULL,
    sent_at TEXT,                      -- ISO 8601; null until it actually goes out
    error TEXT,
    -- 'outreach' | 'verification'. A verification row is a deliverability
    -- ping sent to settle whether an address is alive before ever mentioning
    -- the job search to it - fixed generic content, sent from `secondary`,
    -- never the tailored pitch. It must not count as "already contacted" for
    -- pending_contacts' purposes, or a contact that merely passed a ping would
    -- become permanently unreachable for the real outreach that was the point
    -- of checking it in the first place.
    kind TEXT NOT NULL DEFAULT 'outreach',
    -- Which of our accounts this went, or will go, through: 'primary' or
    -- 'secondary' - see config.yaml's email.source_routing. Assigned once at
    -- draft time from the contact's source and never reassigned, so a contact
    -- is owned by exactly one sending identity for its whole life; pacing
    -- (sent_today, the campaign ramp, the bounce breaker) is computed per
    -- account from this column, so a risky tier's bounces cannot halt the
    -- account that never touched it.
    sender TEXT NOT NULL DEFAULT 'primary',
    -- When the recipient answered. Separate from `status` on purpose: a replied
    -- message is still a sent one for quotas and the "already contacted" check.
    replied_at TEXT
);

-- Free-text application-question answers, written once by a human (in a
-- manual apply, or dictated to the agent afterward) and reused from then on.
--
-- This is deliberately separate from config.yaml's applicant.answers: those
-- are short factual/yes-no fields the user commits and reviews in a text
-- editor; these are narrative essay answers ("tell us about a time you..."),
-- which is exactly the kind of question applicant.never_answer keeps out of
-- config-driven auto-fill ("written in your voice or not at all"). Storing
-- them here instead of there means a reused answer is always a *suggestion*
-- apply_agent surfaces for review, never something that silently marks a
-- form ready_to_submit - see agents/qa_bank.py and answer_questions() in
-- agents/apply_agent.py. Requested by the user, 16 Aug 2026, after answering
-- the same style of question by hand on a manual Stripe application.
CREATE TABLE IF NOT EXISTS qa_bank (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    question TEXT NOT NULL,            -- the question as the form presented it
    answer TEXT NOT NULL,
    category TEXT,                     -- freeform tag, e.g. "customer support", "technical problem"
    company TEXT,                      -- where this was first answered, if known
    role TEXT,
    job_id INTEGER REFERENCES jobs (id),
    source TEXT NOT NULL DEFAULT 'manual',  -- manual | agent
    created_at TEXT NOT NULL,          -- ISO 8601
    UNIQUE (question, answer)
);

CREATE INDEX IF NOT EXISTS idx_applications_status ON applications (status);
CREATE INDEX IF NOT EXISTS idx_outreach_sent_at ON outreach (sent_at);
CREATE INDEX IF NOT EXISTS idx_outreach_contact ON outreach (contact_id);
-- idx_outreach_sender is created by db.migrate_outreach_sender instead, for
-- the same reason idx_contacts_mailbox_status is: this script runs in full
-- before any migration, so on an older database the column doesn't exist yet.
CREATE INDEX IF NOT EXISTS idx_jobs_company ON jobs (company);
CREATE INDEX IF NOT EXISTS idx_contacts_company ON contacts (company);
-- idx_contacts_mailbox_status is created by db.migrate_contact_hygiene instead:
-- this script runs in full before any migration, so on an older database the
-- column it indexes does not exist yet.
