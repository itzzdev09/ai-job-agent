# How it works

Each stage is a separate module that reads and writes one SQLite database, so any stage can be run alone or re-run. `agents/run_all.py` runs them in order and a failure in one never stops the rest.

## 1. Discovery

`search_agent` collects postings from the sources in `job_search.sources`:

- **Greenhouse, Lever, Ashby**: public JSON APIs, one company board at a time (`ats_companies`).
- **Naukri, LinkedIn**: read from the rendered page in your logged-in Chrome, with deliberate pauses.
- **Apify**: hosted scrapers for LinkedIn, Naukri, Glassdoor and Indeed. No login, paid per result.

Postings are filtered by role substring, seniority and `max_years_required`, scored (earlier cities rank higher) and de-duplicated.

## 2. Hiring posts

Many small companies hire through a social post. `post_discovery` searches LinkedIn; `post_parser` accepts any pasted text (WhatsApp, Telegram, Instagram).

Emails, phones and links are read by regex, never by the model. The model reads company, role and requirements, and any value not literally in the post is rejected. Job seekers, course adverts and engagement bait are filtered out.

## 3. Resume tailoring

`resume_model` parses `resumes/main.tex` into editable spans. Education and certifications are locked. `tailor_agent` asks Claude to rewrite the summary and bullets and reorder skills, then rejects the result if it:

- changes, adds or drops a number
- adds, removes or renames a skill
- introduces a LaTeX command outside a small allow-list
- unbalances braces or grows the text noticeably

`compile_agent` runs `pdflatex` and rejects anything over `resume.max_pages`.

## 4. Applying

| Route | Module | Behaviour |
| --- | --- | --- |
| Greenhouse, Lever, Ashby, company site | `apply_agent` | fills the form; submits only with `auto_submit` and nothing unanswered |
| Naukri | `apply_naukri` | one-click listings are filed immediately; external ones are followed and filled |
| LinkedIn | `apply_linkedin` | fills Easy Apply to review; submits only with `linkedin_auto_submit` |

Form answers come from `applicant.answers`. `never_answer` wins over every answer. Unknown questions stay blank and are reported. Essay answers saved with `qa_bank` are suggested, never auto-filled.

## 5. Contacts

`recruiter_agent` uses addresses published in postings and on company sites, honouring `robots.txt`. It never constructs personal address patterns. Generic aliases (`careers@`) are guessed only at configured domains and flagged unverified. `recruiter_linkedin` shows people one at a time and stores only those you approve. `contact_classifier` separates founders, in-house recruiters, agencies and job seekers.

## 6. Outreach

`outreach_agent` drafts from your resume only. A draft is rejected if it has placeholders, filler openings, unsupported claims about the company, wrong length or corrupted characters. Sending is a separate step with a daily ramp, a hard ceiling and a minimum gap.

Auto-send (off by default) additionally requires an address the contact published, an allowed source, enough confidence and a passing draft. Guessed addresses never auto-send.

## 7. Keeping the list clean

- `inbox_agent` reads delivery-failure reports and retires dead addresses.
- `list_hygiene` scores risk, remembers domains that bounced and holds risky rows.
- `verify_agent` checks DNS, and optionally mailboxes through SMTP or an API.
- `campaign` halts sending when the bounce rate is too high.
- `reply_agent` marks who answered, from message headers only.
- `followup_agent` drafts one follow-up for those still silent.
- A second email account can optionally send a neutral "is this address live" ping to risky sources before real outreach.

## 8. Tracking

`tracker_agent` exports every discovered job, application and email to `output/application_tracker.xlsx`. Edit the Status column and run with `--sync` to write it back. A sync never moves a status backwards.
