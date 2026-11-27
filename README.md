# AI Job Agent

A job-search assistant that runs on your own computer. It finds openings, tailors your LaTeX resume to them **without inventing experience**, builds a one-page PDF, fills application forms, finds published hiring contacts, drafts cold emails, and tracks everything in a local database and an Excel sheet.

Built for freshers and early-career job seekers, mainly in India. Free to use and modify.

> **Read this before running it.** Some stages take real actions on your accounts: they submit applications, change your Naukri profile and send email. Read [What can happen without asking you](#what-can-happen-without-asking-you) first.

## What it does

| Stage | What happens | Needs |
| --- | --- | --- |
| Discover | Pulls jobs from Greenhouse, Lever, Ashby, Naukri, LinkedIn and Apify scrapers, filters by role, city and experience, ranks them | Chrome for browser sources, Apify token for hosted ones |
| Hiring posts | Finds "we're hiring" posts on LinkedIn, or parses any post you paste | Chrome (not for pasting) |
| Tailor | Rephrases and reorders your resume for a job. Validation rejects new skills, changed numbers and anything not already there | Claude (CLI, API or copy-paste) |
| Compile | Builds the PDF locally and rejects it if it exceeds one page | pdflatex |
| Apply | Fills ATS, company-site, Naukri and LinkedIn forms | Chrome |
| Contacts | Collects hiring addresses companies have published | internet |
| Outreach | Drafts, validates, paces and sends cold email; prints LinkedIn messages for you to send | SMTP |
| Hygiene | Reads bounces, retires dead addresses, stops sending if bounce rate climbs | email account |
| Track | Records everything in SQLite and exports an Excel tracker | nothing |

```
discover → tailor → compile (1-page gate) → apply
        ↘ find contacts → draft → send → read bounces
                         everything → SQLite → Excel tracker
```

More detail: [docs/how-it-works.md](docs/how-it-works.md).

## Requirements

- Windows 10/11 (built and tested there; the Chrome launcher and scheduler scripts are Windows-only)
- Python 3.10 or newer
- Google Chrome
- [MiKTeX](https://miktex.org/download) or any `pdflatex`
- One way to reach Claude: [Claude Code CLI](https://www.npmjs.com/package/@anthropic-ai/claude-code) (uses your subscription), an Anthropic API key, or manual copy-paste
- Optional: a Gmail App Password (outreach), an [Apify](https://apify.com) token (hosted scrapers, paid)

## Quick start

**1. Install**

```powershell
git clone https://github.com/itzzdev09/ai-job-agent.git
```

```powershell
cd ai-job-agent
```

```powershell
python -m venv .venv
```

```powershell
.venv\Scripts\activate
```

```powershell
pip install -r requirements.txt
```

**2. Create your private files** (all gitignored)

```powershell
Copy-Item config\config.example.yaml config\config.yaml
```

```powershell
Copy-Item .env.example .env
```

```powershell
New-Item -ItemType Directory -Force resumes; Copy-Item examples\resume.tex resumes\main.tex
```

**3. Make them yours**

1. Edit `resumes\main.tex` with your real details. Keep the section names and `\resume...` commands.
2. Copy your contact details from the resume into the config:
   ```powershell
   python -m scripts.sync_applicant --write
   ```
3. Edit `config\config.yaml`: **every** entry under `applicant:`, then `job_search:` (roles, cities, companies) and `email.from_name`.
4. Add any credentials to `.env`.

**4. Check the setup and build your resume**

```powershell
python -m scripts.check_setup
```

```powershell
python -m agents.compile_agent
```

**5. First safe run** (finds jobs only; sends and submits nothing)

```powershell
python -m agents.search_agent --no-browser
```

```powershell
python -m agents.tracker_agent
```

Open `output\application_tracker.xlsx` to see what was found.

## Using the browser stages

The agent attaches to a separate Chrome profile, so your everyday Chrome is untouched.

```powershell
python -m scripts.launch_chrome
```

Log in to LinkedIn, Naukri and Gmail once in that window; the sessions persist in `chrome-automation-profile\`. The window opens off-screen. To see it:

```powershell
python -m scripts.show_chrome
```

Do not use that window yourself while a batch is running.

## What can happen without asking you

| Action | Default | Controlled by |
| --- | --- | --- |
| Naukri one-click applications | **Filed immediately** by `run_all` or `apply_batch` | nothing: running the stage is the decision |
| Naukri profile resume re-upload | **Done** by `run_all`'s `resume` stage | leave `resume` out with `--only` |
| ATS / company-site submit | off, form left open | `app.auto_submit` |
| LinkedIn Easy Apply submit | off, stops at review | `app.linkedin_auto_submit` |
| Sending email | asks per message; `--yes` skips the question | `--no-send`, `outreach.auto_send.enabled` |

So **do not start with a bare `run_all`.** Start with:

```powershell
python -m agents.run_all --only discover contacts draft
```

Applications cannot be withdrawn and emails cannot be unsent. Read [docs/responsible-use.md](docs/responsible-use.md).

## Commands

### Whole pipeline

```powershell
python -m agents.run_all --help
```

Stages: `resume`, `discover`, `apply`, `posts`, `contacts`, `hygiene`, `followup`, `draft`, `send`. Flags: `--only`, `--no-browser`, `--no-send`, `--apply-limit`, `--draft-limit`, `--contact-limit`, `--yes`.

### Single stages

| Task | Command |
| --- | --- |
| Find jobs | `python -m agents.search_agent` |
| Parse a pasted hiring post | `python -m agents.post_parser --file post.txt` |
| Search LinkedIn hiring posts | `python -m agents.post_discovery` |
| Tailor resume for a job | `python -m agents.tailor_agent --job-id 12` |
| Compile a PDF | `python -m agents.compile_agent` |
| Fill one application | `python -m agents.apply_agent --job-id 12` |
| Apply in batch | `python -m agents.apply_batch --limit 5` |
| Find contacts | `python -m agents.recruiter_agent --company "Acme"` |
| Find people on LinkedIn | `python -m agents.recruiter_linkedin --company "Acme"` |
| Draft, review, send | `python -m agents.outreach_agent`, then `--list`, then `--send` |
| Read bounces | `python -m agents.inbox_agent` |
| Check for replies | `python -m agents.reply_agent` |
| Check replies, draft follow-ups | `python -m agents.followup_agent` |
| Clean the contact list | `python -m agents.list_hygiene` |
| Sending allowance | `python -m agents.campaign` |
| Export / sync tracker | `python -m agents.tracker_agent` / `--sync` |
| Save an essay answer | `python -m agents.qa_bank --question "..." --answer "..."` |

Every command accepts `--help`.

## Configuration

Two files, both private:

- `.env`: secrets only. See [.env.example](.env.example).
- `config/config.yaml`: everything else. [config.example.yaml](config/config.example.yaml) explains each setting.

| Section | Controls |
| --- | --- |
| `app` | auto-submit switches |
| `browser` | Chrome port, pacing between page loads |
| `llm` | `auto`, `cli`, `api` or `manual` |
| `daily_goals` | daily limits and spacing between emails |
| `applicant` | form answers, and questions never to answer |
| `email` / `outreach` | SMTP, auto-send rules |
| `verification` | mailbox checking |
| `recruiter` | contact discovery, known company domains |
| `job_search` | roles, cities, experience ceiling, sources, company boards |

### No API key needed

`llm.backend: auto` uses the Claude CLI if installed, else the API key, else manual mode:

```powershell
npm install -g @anthropic-ai/claude-code
```

`tailor_agent`, `post_parser` and `outreach_agent` also take `--manual` and `--response`: they write a prompt, you paste it into Claude, and the reply goes through the same validation.

### Email

Gmail needs 2-factor authentication and an [App Password](https://myaccount.google.com/apppasswords) in `.env`. Start with a low `daily_goals.outreach`: a personal address that sends many cold emails gets spam-filtered. The built-in ramp (`agents/campaign.py`, `DEFAULT_RAMP`) starts at 22 a day; lower it for a new account.

### Replies and follow-ups

The `followup` stage looks for answers from the addresses you wrote to, reading headers only and ignoring auto-replies. If someone is still silent after `daily_goals.follow_up_after_days` (default 5, `0` turns it off), it drafts one follow-up. Follow-ups are sent like any other draft, are never auto-sent, and drop out of the queue if a reply arrives. `--yes` confirms them along with everything else. A reply from a different address than the one you wrote to is not detected.

### Indeed

Add `apify_indeed` to `job_search.sources`, set `job_search.country` (two-letter code) and put an Apify token in `.env`. Results are for applying by hand.

### Your own contact list (optional)

Put a workbook at `output\hr_contacts_master.xlsx` with a sheet named `HR Contacts` (columns: name, email, company, title), then:

```powershell
python -m scripts.import_hr_list --dry-run
```

Imported contacts get low confidence and never auto-send. No contact list ships with this project.

## Run it daily (Windows)

[scripts/daily_run.ps1](scripts/daily_run.ps1) launches Chrome and runs `run_all --yes`. That submits Naukri applications and sends email unattended, so schedule it only after you trust the output. Replace the path:

```powershell
schtasks /create /tn JobAgentDailyRun /sc daily /st 09:00 /tr "powershell -NoProfile -ExecutionPolicy Bypass -File C:\path\to\ai-job-agent\scripts\daily_run.ps1"
```

Logs go to `logs\`.

## Your data stays local

`.gitignore` excludes `.env`, `config/config.yaml`, `resumes/`, the database, the Chrome profile, `downloads/`, `output/`, `logs/`, and all PDF, Word, Excel and CSV files. If you fork this, run `git status` before every commit.

Job descriptions and your resume text are sent to Claude when tailoring or drafting. Search queries go to Apify if you enable it.

## Project layout

```
agents/            one module per stage; agents/job_sources/ has the board connectors
browser/           attaches to the automation Chrome window
config/            settings loader, logger, config.example.yaml
database/          SQLite schema and migrations
prompts/           instructions given to Claude
scripts/           setup check, Chrome launcher, scheduler, importers
examples/          fictional resume template
tests/             test suite
```

## Tests

```powershell
pytest -q
```

Tests use the example config and resume, never yours. Compile tests need `pdflatex`.

## Limitations

- Wellfound is listed as a source but has no connector yet.
- Indeed works only through Apify (paid), with no automatic applying.
- Site layouts change; browser selectors for LinkedIn and Naukri will break from time to time. A run that finds nothing logs a warning saying so.
- CAPTCHAs, logins and account-creation screens stop the agent. It does not bypass them.
- Defaults (cities, company boards, question wording) are India-focused.
- Reply detection matches only the exact address written to.

## Contributing

Issues and pull requests are welcome. Add a test for changed behaviour, and never include real names, addresses, resumes or contact lists, including in test data.

## License

[MIT](LICENSE). Provided as is: you are responsible for what it does with your accounts.
