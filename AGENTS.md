# AI Job Application Pipeline — notes for agents and maintainers

End-to-end automation for a job search: collect adverts from several sources
(job-alert emails, Adzuna, employers' job feeds, adverts the candidate adds,
and in full mode LinkedIn searches), score each against a candidate profile, write tailored documents for the jobs the
candidate approves, fill in the employer's form, and track it all on a local
Kanban board. State lives in SQLite (`jobs.db`, WAL mode). Setup and day-to-day
use are in [README.md](README.md); this file is how it works and what not to break.

## Working rules

- **Run the tests**: `venv/bin/python -m pytest -q tests`. Fixtures are
  anonymised copies of real emails; keep them that way.
- **Read [DISCLAIMER.md](DISCLAIMER.md).** Keep it true when behaviour changes -
  it states what the tool does with the candidate's account and data.
- **This repository is public. Nothing personal goes into it** — not in code,
  comments, docstrings, test fixtures, examples or *commit messages*: no names,
  phone numbers, emails, addresses, hostnames, home paths, employers, the
  companies applied to, or document filenames. Personal data lives in
  `CVS_DIR` and `.env`, both outside git. Use placeholders ("+41 12 345 67 89",
  "20260101_Example_CV.pdf") when an example is needed.
- **Never kill or take over a browser on `chrome_profile`.** It may be the
  candidate's own window with a half-filled application in it. If the profile
  is locked, stop and say so.
- **Test with scratch copies.** Copy `jobs.db` elsewhere before exercising code
  that writes to it, and do not let a test harness write `progress.json` or
  `last_run.json` in the repo — the dashboard shows those to the candidate.
- **Driving a live LinkedIn application is the candidate's call.** It spends
  their session and their draft; stubs are fine without asking.
- **The dashboard is long-lived** (a LaunchAgent on macOS). The worker modules
  it calls are reloaded before each run, but `db.py` is not, nor `app.py`, the
  templates or `.env`: a change to any of those needs the dashboard restarted
  (a new `db` function called from a reloaded worker otherwise fails with an
  AttributeError). Never restart it while a run, a filled form or a document
  being written depends on it. Static files carry their modification time in
  the address (`static_v` in `app.py`), so a reload of the page picks up a
  changed `app.js` or `style.css`.
- `dashboard.log`, `cron.log`, `progress.json`, `last_run.json` and `jobs.db*`
  are runtime files, not source.

## Components

### `mode.py` — full or safe
`JOBSCRAPER_MODE=full|safe` (anything else counts as safe). `open_linkedin_session()`
is the **only** place allowed to launch the logged-in profile, and it raises
`SafeModeViolation` in safe mode; `tests/test_mode.py` fails if any other file
calls `launch_persistent_context`. Safe mode is being built in issues #12-#18
(epic #20). The applier works in safe mode from the employer's own page (#15):
see **Applier invariants**. `open_employer_session()` is the only other
launcher of a persistent profile, and it cannot reach LinkedIn.

### `alerts.py` — LinkedIn's job-alert emails, in either mode
Reads LinkedIn job-alert emails over IMAP (`BODY.PEEK`, never moved; marked
read only with `IMAP_MARK_READ`, and only once the email's jobs are stored), parses each job's title, company, location and id, and adds it as
`new`. Only the numeric id is kept: alert links carry sign-in tokens, so links
are rebuilt bare. Messages already read are recorded in `alert_emails`, which also feeds the
settings dialog's alert table (`recent_alerts`) and the summary's cap warning.
`suggested_alerts` / `python alerts.py --suggest` turn `search_criteria.md`
into the alerts to create. A job
without a description is never scored — its description comes from the
logged-out fetch (`public_jobs.py`, #14), in both modes. In full mode the alerts
add the jobs the scraper's searches miss (about three in four, measured).

### `public_jobs.py` — safe mode's descriptions
Opens `https://www.linkedin.com/jobs/view/<id>/` in a fresh `chromium.launch()`
context — no profile, no cookies — and reads the description every visitor
sees. Also records `apply_type` (`offsite` / `easy_apply`) from the apply
control's tracking name; the employer's own URL is **not** exposed logged out.
On HTTP 999, a sign-in wall or a challenge it stops for the run and leaves the
rest pending. No proxies or evasion — that is a rule, not a gap. Newest jobs
are fetched first, so one still without a description after
`SAFE_FETCH_MAX_AGE_DAYS` (14) goes to Rejected unscored (`expire_stale`): a
backlog of old alerts otherwise never moved. It also reads
the job poster from the public page's hiring-team card
(`.message-the-recruiter`) into `hiring_manager_name`, and `fetch_poster()`
does the same on demand: the generator calls it before writing a letter for a
LinkedIn job with no addressee (scraped jobs never had the card read). A name
the scorer finds in the advert itself wins; a score without one never erases
a name already recorded.

### `adzuna.py` — a second source, in either mode
Runs the `search_criteria.md` searches through Adzuna's official API
(`title_only`: matching the whole advert brought in assistants to general
managers). Jobs get ids `adzuna-<id>` and Adzuna's `redirect_url` as their link,
which its terms require. The API cuts descriptions to 500 characters, so the
full text is read from the advert's Adzuna page over plain HTTP, 5-10 s apart.
Some adverts have no Adzuna page: their link is `/land/ad/`, Adzuna's redirect
to the advertiser, and Adzuna refuses every automated visitor there, a real
headless browser included (tested 2026-09-30). Those are scored on the API's
summary (kept in `snippet`, prefixed with `SUMMARY_NOTE`); no request is made.
Getting past that refusal would mean disguising the client - do not. A 403 on
an ordinary page costs that job an attempt; three in a row stop the run. A
404/410 closes the job. (An earlier theory that Adzuna rate-limits at 5-10 s
was wrong: the 403s were these redirect-only adverts.) Adverts
already on the board are skipped by normalised title and company; Job-Room
(the Swiss public portal) re-lists employers' adverts, so for it the title
alone decides. The dashboard labels these jobs "Jobs by Adzuna" (Adzuna's
terms). Limits: 25 calls/min, 250/day.

### `outcomes.py` — LinkedIn's application-status emails
Reads `jobs-noreply@linkedin.com` through `alerts.read_mail` (the one IMAP path;
these stay unread whatever `IMAP_MARK_READ` says; processed mail in `outcome_emails`). The body says nothing; the
meaning is the subject plus LinkedIn's tracking name in the links
(`email_jobs_application_rejected` / `email_jobs_job_application_viewed`).
Only jobs in Applied are matched; a decline needs company **and** role to match
exactly one job, "viewed" only adds a note, and everything else goes to the
summary untouched. Do not loosen the matching: a wrong match hides a live
application.

### `declines.py` — employers' decline emails, from a folder
The candidate files declines under a mail label (`DECLINE_FOLDER`, off when
empty). Labelling a Gmail conversation labels every message in it, so the
emails are grouped into conversations (References/In-Reply-To, or subject plus
correspondent - never subject alone: ATS mail is all "Your application") and
only the newest is read. The model reports whether it is a decline, the
company, the role and the reason; the code finds that company's jobs in
Applied, Interviewing or Declined (`candidates`): by the whole name, else by a
substantial part of it (`partial_match`: whole words, in order, four letters
or more). Exactly one is the application declined; with several, the model
may pick one by the role the email names, and otherwise the email is only
noted. Declines and unresolved decline emails (LinkedIn's too) close the
summary email in their own sections (`decline_notes`). A match moves the job to Declined with the reason in
its notes and "Found in: <sender>, <subject>, <date>, <folder>" in its
history. Infomaniak or Claude only (`llm.py`), never Gemini or Groq; a silent
model leaves the email for the next run.

### `link_queue.py` — links the candidate collected
`python link_queue.py add <file or URL>...` queues adverts (a list, or a saved
page of links) as Pending Eval jobs with only a link; `fetch_pending` reads
them nightly, in a fresh browser, with the + button's reader
(`generate_from_url._read_page` / `extract_metadata`), and retires a copy of
an advert already on the board. LinkedIn links are left to `public_jobs.py`,
which in turn skips `url-` jobs. Single adverts chosen by the candidate, 5-10 s
apart - not a crawl.

### `employer_alerts.py` — employers' own job-alert emails
The alerts an employer's careers site sends (talent communities), filed by the
candidate under `EMPLOYER_ALERT_FOLDER`, read through `alerts.read_mail` (the
one IMAP path; processed mail in `employer_alert_emails`). One parser per
applicant-tracking system, chosen by the sender: SAP SuccessFactors
(`...jobnotification@...jobs2web.com`; "Role - Place" linked to `/job/<slug>/<id>/`)
and Teamtailor (`no-reply@...teamtailor-mail.com`; `/jobs/<id>-<slug>`). Only
links of that job-page shape are taken, cut to the page itself (the emails'
links carry tracking and SuccessFactors' recipient id, `eid`); sign-in links,
receipts from a recruiter's address and welcome mail yield nothing and are
never followed. The jobs are queued as `url-` jobs with the employer, role and
place from the email and `apply_url` set to the page, so `link_queue` reads
them the same night and the applier starts there. `link_queue.store` keeps
what a job already has when the page gives no title, company or location.

### `listing_pages.py` — employers' listing pages the candidate watches
`CVS_DIR/listing_pages.txt` (one careers page per line, `| Company`, `| all`;
edited in Search Settings too) is read nightly in a fresh `chromium.launch()`.
Postings are found as the largest group of same-shaped links (`_template`;
links shaped like the listing's own address are its filters, not postings;
an id in the address weighs in), from schema.org JobPosting data, or from the
JSON a page embeds for its scripts (`embedded_links`: objects with a title
and an address) - and only if none of those finds any, the model picks them
from the links. Paging: a next address (rel=next, a "Next" link, page=/start=
in the address), else the page's own Next or "more results" button. **Every
request is checked against robots.txt** (`Robots`; the page's own requests
too, through a route guard that aborts disallowed document/XHR/fetch
requests), so a site that closes `?page=` or its `/api` to programs is read
as far as it allows and the summary says so. Do not add a way around that.
A `page=1` in a watched address is dropped (it is the plain listing). Past
`LISTING_MAX_PAGES`, the site's search (`search_url`) is used for the
keywords, if robots.txt allows. Matching titles (`ats_feeds.title_matches`)
are queued through `employer_alerts.store` with the posting as `apply_url`.

### `jobroom.py` — Job-Room, Switzerland's public job portal
Off unless `JOBROOM_ENABLED` is set: Job-Room's job service
(`/jobadservice/api/jobAdvertisements/_search`, POST) is not published for
other programs and robots.txt asks crawlers off the adverts, so it is used
only with SECO's permission. Each `search_criteria.md` keyword is searched
across Switzerland (`onlineSince` days; keywords pinned only abroad are
skipped); the service matches anywhere in the advert, so only titles passing
`ats_feeds.title_matches` are kept. Results mark matches with `<em>`, which is
stripped. Ids are `jobroom-<advert id>`, the link is the Job-Room page,
`apply_url` the advert's `applyChannel.formUrl` (else `externalUrl`), and the
300-character excerpt goes in `snippet`. `fetch_descriptions` reads each new
advert in full (GET `/jobAdvertisements/<id>`); 404/410 closes the job, and a
401/403/429 stops the run - never retried around. `public_jobs` skips these
jobs. Requests are 3-6 s apart, capped per run (`JOBROOM_MAX_CALLS_PER_RUN`,
`JOBROOM_FETCH_MAX_PER_RUN`).

### `ats_feeds.py` — employers' own job feeds, in either mode
One adapter per ATS (Greenhouse, Lever, Ashby, Personio, SmartRecruiters,
Recruitee), each reading the public feed documented for programs: never the
careers page's HTML. The watch list is `CVS_DIR/companies.yaml`. Postings are
kept when a keyword's significant words all appear in the title and the
location matches (country names expand to cities; "Europe" to European places;
"Worldwide" matches all). Ids are `ats-<ats>-<board>-<id>`, `apply_url` is the
employer's form, and a posting under 200 characters is not stored.
SmartRecruiters' listing has no description, so each new match costs one detail
call. A broken feed is reported in the summary, never fatal.

### `search_optimizer.py` — tuning the search terms between runs
`main.py` opens a `search_runs` row at the start (`start_run`), writes the
changes decided last run into `search_criteria.md` (`apply_pending`, keeping a
.bak) before any source reads it, and at the end records the run's **grand
average** (mean of `eval_stats['scores']`) and, with `SEARCH_OPTIMIZER` on,
decides the next changes (`finish_run`). Terms stay in the file - the
dashboard edits it and every source reads it; the database keeps the history
(`search_terms`, `search_term_stats`, `search_term_changes`). Jobs are tied to
terms by their `source` (`search:` - the scraper records it -, `adzuna:`,
`job-room:`, and LinkedIn alerts named "<term> in <place>"). A term's quality
is its time-weighted mean score shrunk towards the window average; it is
dropped only below the threshold on enough jobs **and** with no job at the
pass mark lately (broad terms with low means find many of the best jobs), or
after `SEARCH_OPT_DEAD_DAYS` watched without a job. Additions come from
`llm.chat_json(task='writing')`, checked against current and recently removed
terms and the known places. After each applied set it waits
`SEARCH_OPT_SETTLE_RUNS` runs and measures the gain in grand average; enough
marginal sets in a row make the state `optimal` (no more suggestions) until
the average drifts down. `"  # keep"` after a term pins it (the scraper's
parser ignores the comment). `python search_optimizer.py` prints each term's
standing without changing anything.

### `dedupe.py`
`already_listed(title, company)`: the cross-source duplicate check every source
uses before inserting - Adzuna, the employer feeds, the alerts and the
scraper. Titles match once punctuation, gender markers and workload are gone;
companies once legal forms and the home country's name are ("Example
Switzerland" is "Example" for a candidate in Switzerland; `COMPANY_ALIASES` in `.env` adds firms known by two names), with
Job-Room as a re-lister. `sweep()` runs nightly after the
sources: in each group of copies the one furthest along is kept, and a copy
still waiting, or approved when the advert was already applied to through
another copy, moves to Rejected with "Duplicate of #id". A copy under a
re-lister's name joins the employer's copy of that title when exactly one
employer has it. `sweep_recruiters()`
runs after scoring (which sets the recruiter flag): one mandate advertised by
several recruiters - the same title (three words or more) in the same town,
added within `MANDATE_DAYS` of each other - keeps the copy furthest along,
then the best scored; the others move to Rejected with "Same mandate via
another recruiter: #id".

### `main.py` — the nightly controller
Full mode also runs the LinkedIn searches; safe mode does not. Both then read the job-alert
emails (when IMAP is configured), fetch descriptions logged out and retire
the ones that never came (`expire_stale`), read the employers' alerts and the
watched listing pages, run the Adzuna and (when enabled)
Job-Room searches and the employer feeds, read the queued links, sweep duplicates, read LinkedIn's
status emails and the decline folder, score, sweep recruiters' copies of one
mandate, and email the summary. The search optimiser opens and closes the run
(`start_run` / `apply_pending` first, `finish_run` after scoring). Each step
is wrapped: one that fails (a crashed LinkedIn tab, a refused feed) is noted
in the summary and the rest still run. `--no-scrape` skips every source.
**It does not generate documents**: that waits for an explicit Approve on the
dashboard, so nothing is written for a job that will never be sent. Flags: `--no-scrape`, `--no-eval`, and `--gen` to
generate for everything on To Do.

### `scraper.py`
Playwright over a persistent Chromium profile (`./chrome_profile`) holding the
logged-in LinkedIn session. Reads `CVS_DIR/search_criteria.md` for keywords,
locations and job types; a keyword may pin its own locations
(`- Interim Manager @ Switzerland / France`). Job types map onto LinkedIn's
`f_JT` filter. `get_tracks()` reads the `# Tracks` section (`- Name: description`).
Searches go to LinkedIn's AI search (`/jobs/search-results/`, since November
2026), whose class names are generated: cards are found by their
`componentkey` (`job-card-component-ref-<id>`), the title by the card's
"Dismiss <title> job" button, and the description by the detail panel's
"About the job" section, read only once the address shows the clicked card's
`currentJobId`. `LINKEDIN_SEARCH_PAGES` (default 1) pages per search. The file wins over the `SEARCH_*` env vars, which apply only when
it does not exist. Skips jobs already in the database; emails when the session
has expired and waits five minutes for a login.

### `evaluate.py`
Scores each `new` job 0-10 against the career dossier and `CVS_DIR/rules.md`.
The model does not give the score: in one turn it rates ten factors 0-100
(`scoring.FACTORS`), plus its own `overall` 1-10 for reference and a
`rule_reason` when a hard rule applies. `apply_factors` turns them into the
composite (`scoring.composite`, two decimals) with the weight set of the
model that answered (`llm.answered_by()`). **Nothing caps the score** - the
candidate wants a weak factor outweighable by strong ones: rules.md's "must
score 1 or 2" is weighed in the factor it concerns, a job breaking the
location rules gets location 0 (`location_gate` on the reported facts), and
only `HARD_RULES` reasons (default "Already applied", "Blacklisted company")
set 1. An advert open only to UAE or Saudi nationals (`nationals_only`: "UAEN",
"UAE National", "Emirati", "Saudi National" in the title, or an explicit
"... nationals only" in the text) is set to 1 in code, reason "Nationals only". The move penalty applies only to old-style answers without factors.
The reasoning is asked for as "Pros:" and "Cons:" lists of "- " points, then
any other remark; what the code adds (a broken location rule, a rule-out, the
move penalty) goes after them as its own paragraph (`with_note`), and
`reasoningHtml` in `app.js` draws the lists.
The factors and the model are stored (`factor_scores`, `scored_by`) and
shown in the job's detail view. Keep the factor scale and the weights apart:
a model's grading bias belongs in its weight set (`scoring_weights.yaml`
`models:`, fitted by `scoring.fit` to equal pass shares), never in the prompt.
Everything before `THE JOB` in `eval_prompt.txt` is constant per run and
cached; keep anything job-specific after it.
At or above the pass mark it becomes `to_apply`, below it `scored`. The pass
mark comes from one place, `db.min_pass_score()`, read live, and is injected
into the prompt as `{min_score}` — so the board threshold and the score from
which the model is asked for the recruiter flag, hiring manager and language
cannot drift apart. The salary estimate is asked for every job, whatever it
scores: a job added by link lands on To Do even at 2/10, and should show one.
Whether that figure is the advert's own is decided in code, not asked
(`evaluate.salary_stated`: a number of the estimate is written in the
advert, one end of a range being enough) and stored as `salary_stated`; the board puts "~" before any other
figure. `python evaluate.py --salary-stated` marks every job again.
For a recruiter's advert that does not name its client the model also gives
`likely_clients`, a one-line best guess (up to three names and the clue),
kept only when the recruiter flag is set (`evaluate.likely_clients`), stored
on the job and shown above the reasoning as a guess. It is for the candidate
only: the generator never reads it, and no document may name a guessed client.
It also reads the advert's closing date (`application_deadline`, year 0000
when the advert gives none), checked and given its year in code
(`evaluate.deadline`, from the day the job was added) and stored as
`deadline`. Cards show it in red while the application is still to be sent
(`deadlineTag` in `app.js`), and To Do and Approved can sort by it (soonest
first, jobs without one last). `python evaluate.py --deadlines [--all]` reads
it for jobs scored before, asking only about adverts whose text announces a
date (`DEADLINE_WORDS`).

**Hard location rules are applied in code** (`location_gate`), not left to the
model. It reports facts - work arrangement, country, region - which it gets
right, and `HOME_COUNTRY` / `ONSITE_REGIONS` / `HYBRID_COUNTRIES` in `.env` set
the location factor of a job that breaks them to 0 (old-style answers without
factors: capped at 2). Nothing is tied to one country: "region" is
whatever `REGION_TYPE` says (a Swiss canton, a US state, a French
department), and the prompt asks for it in that form (`region_fact`). Asked to apply such a rule itself, gemma called an
on-site Geneva role compliant and scored it 9. A job abroad in one of the
`RELOCATION_COUNTRIES` passes those rules when the model's `salary_annual`
(its pay estimate as one annual figure, converted to `SALARY_CURRENCY`)
reaches `RELOCATION_MIN_SALARY`. For old-style answers only, a job that
passes but means a move loses points (`location_penalty`): `RELOCATION_PENALTY`
outside `HOME_COUNTRY`, `REGION_MOVE_PENALTY` outside `HOME_REGIONS`; the reasoning ends
"A move to <country>: -1 (fit 9)". The facts are stored (`work_arrangement`,
`country`, `region`), and `python evaluate.py --move-penalty` applies the
penalty once to To Do jobs scored before it. The "already applied" list
holds only real applications (Applied, Interviewing, Offer, Declined, or Rejected after
Applied) at the job's own company: the full list, with every hand-rejected
job in it, was 40,000+ characters that buried the rules.

A location starting "Fully" is a misread "Fully Remote" (boards map it to the
village of Fully, Valais): `db.clean_location` stores it as "Fully remote"
(`add_job`, and `init_db` for any other path), and `evaluate_job` tells the
model so and sets `work_arrangement` to remote and the region to none.

It also files every job under one of the search tracks (`track`). The model
answers with a name, and `normalise_track` keeps only a configured one, else
"Other". `python evaluate.py --classify-tracks [--all]` files jobs scored
before tracks existed, with a short prompt and no re-score.

When a job clears the bar and another unapproved job from the same company and
track is already on To Do, the model picks one and the other is rejected. That is
skipped for recruiters and aggregators, which post for many unrelated clients
under one name, and it never rejects an approved job.

### `generator.py`
Writes the tailored CV and cover letter with `python-docx` and converts them
with headless LibreOffice. The model writes the CV in English; it is
translated afterwards when the advert is in another language, and the cover
letter is written in the advert's language. Also saves the advert itself as a PDF. The
letter is addressed to the office hiring for the role - the job's location -
and to the company's headquarters only for remote or regional roles (a Swiss
role at a US agency was addressed to its US headquarters).
Both documents follow the advert's language by default, and Regenerate on
the dashboard can pick another for each. Regenerate can also write only
one of them (`documents`: its two checkboxes, both ticked by default): the
other is carried into the new folder as it was (`carry_over`), or written
after all when the job has none. **Refresh dates** (`refresh_dates`,
`/api/jobs/<id>/refresh-dates`) writes nothing again: it puts today's date
in the existing letter (`redate_docx`, which looks for the day the files are
named after, in every form `date_forms` knows), converts that letter again,
and renames the CV's and the letter's files and the folder. **Convert to PDF**
(`convert_existing`, `/api/jobs/<id>/convert-pdf`) only makes the PDFs again
from the Word documents as they are, for documents edited by hand. The CV is written in English and
then translated stretch by stretch of
formatting (`translate_docx`); a letter not in English gets its header -
"Hiring Team", country names, the sender band's text box - translated on the
template, before the company's name is filled in. An English greeting or
closing left in a letter in another language is replaced in code, as the
office's country writes it (`locales.letter_formulas`: "Freundliche Grüsse"
in Switzerland, "Mit freundlichen Grüßen" in Germany); the date follows that
country too, and the candidate's HOME_COUNTRY where the letter's country is
unknown. A
greeting too familiar for a stranger is made formal the same way
(`locales.formal_greeting`, and the rule is stated in the prompt via
`greeting_note`): never "Cher/Chère" or a first name in French ("Madame,
Monsieur," unless the advert gives the title), never "Liebe/Lieber" in
German. A letter
not in English has the continental addressee block, one line each: the named
person with their title ("Madame Jane Doe", "Frau Jane Doe"; the model reports
`hiring_manager_gender`, null when unsure) or else the HR department
(translated with the header, never hard-coded), the company, the street and
postcode when the advert states them (`office_street`, `office_postcode`,
never from memory), the town, and the country only when abroad; then the
sender's town and the date written out by Babel ("Sion, le 30 novembre 2026",
`locales.letter_date`). A named person in French or German is greeted with
title and surname (`named_greeting`: "Madame Doe,", "Sehr geehrte Frau Doe,");
in French a name with no known title gets "Madame, Monsieur,", never a guess.
An English letter puts a named person above the company. The person is the
one the scorer recorded, which includes the advert's contact for questions
("Renseignements", "Auskunft"); when it recorded none, the writer looks
(`addressee_name`) and the name found is stored on the job (`addressee`).
The company in the file names is the job's, or the one the regeneration
instructions ask for (`file_company`); such an instruction never changes
the letter's company. A
failed CV translation leaves it in English with a note in the job's history.
The scorer's recruiter flag goes in as a fact (`{recruiter_fact}`), so the letter
never writes to an agency as if it were the employer. The scorer's Pros go in
as hints for emphasis (`fit_hints`); its Cons and remarks never do. Semicolons are ruled out in the prompt and removed in code
(`no_semicolons`). The job's track and its description go into the prompt, so a business
analyst application reads like one (`track_vocabulary`). A country's own
spelling is applied in code (`locales` `spelling`): German documents for a
Swiss job use ss, never ß. With `COMMUTE_REGIONS` set, a job outside them
(another region, abroad, or a region not known; never a remote job) gets the
candidate's country in place of the town (`town_hidden`): `hide_home_town`
takes the town out of the documents' addresses and the letter's date line,
and the prompt is told not to name it. Forms still get the real address.

### `scoring.py` — factors and the composite
`FACTORS` (name → what the model rates), `DEFAULT_WEIGHTS`, and
`scoring_weights.yaml` (repo, then `CVS_DIR` key by key). The composite is
Σ weight·factor / Σ *default* weight / 10, clamped 0-10: a model's set that
sums higher lifts its composites, which is how calibration works. `fit()`
makes each model's set the default × (all models' mean / its mean) per factor,
then scales it so the same share of the comparison's jobs passes one mark.

Generated files are named by `generator.document_name` from `DOCUMENT_NAME`
(default `{date}_{company}_{doc}`); the applier and the dashboard tell a CV
from a letter by `{doc}` as a whole underscore-separated word
(`applier.document_kind`), never by position, so keep `{doc}` in the pattern.

### `cv_norms.py` — how a CV is expected to look where the job is
Regional norms (`REGIONS`, hard-coded): the document's name (a résumé in the
US and Canada), the photo rule, page range, personal details to leave out or
state, a UK personal statement, AU/NZ referees line, the DACH dossier, and
warnings (Japan's Rirekisho is not generated). `for_job` picks the job's
region from its location, else HOME_COUNTRY, and drops the photo when a
US/UK-headquartered employer hires in English in a photo-standard country
(the model reports `headquarters_country`). After the model answers they are
picked again (`job_cv_norms`): norms the regeneration instructions ask for
win (`norms_country`, "Europe" meaning HOME_COUNTRY when it is European);
a remote job never takes its headquarters' norms, though its letter is
addressed there. The generator applies them:
`prompt_block` instructs the model; `apply_cv_norms` removes the photo and
personal-detail lines, adds a nationality line (from profile.yaml) or the
referees line; the file is named `_Resume` in North America; the page limit
is the region's maximum, never above the template (`CV_PAGE_LIMIT=template`
keeps the old rule), and never above `CV_MAX_PAGES`, which is enforced: a CV
still too long after the model's retry has its type and spacing scaled down
(`fit_to_pages`, 95% to 80%) until the PDF fits. Removals never empty a
section (`adapt_cv`); `build_dossier` writes `_Dossier.pdf` (letter, CV,
profile.yaml `dossier:` attachments), which the applier offers as
`dossier` - only with `BUILD_DOSSIER=1` (`cv_norms.dossier_wanted`; off by
default, the CV and the letter usually being enough, and the letter then
promises no enclosures). Each job's history records what was done ("CV norms for ...").

### `locales.py` — what differs by country
One table (`COUNTRIES`): names in a country's own languages, its languages,
letter date format, dialling code and trunk prefix, letter closings that
differ from the language's standard (`LETTER_FORMULAS`), and spelling rules.
`country_of(place..., default=)` reads a country off free text. Conventions
belong here, not in the code that uses them; only adzuna.py and ats_feeds.py
keep their own maps of place names, for their APIs.

### `applier.py`
Walks from the LinkedIn posting to the employer's form, fills it from
`CVS_DIR/profile.yaml`, and submits when asked to. The longest and most
defensive file here — see **Applier invariants**.

### `infomaniak.py`
Infomaniak AI Services as an OpenAI-compatible provider, first in the default
`LLM_PROVIDERS` order. Its endpoint accepts **only** `response_format: json_schema` —
`json_object` and `text` are rejected — so every caller passes a schema.
Retries with jittered backoff across 408/429/5xx. Any one provider is enough to
run; `evaluate.any_model_configured()` is the gate.

### `claude.py` / `llm.py`
`claude.py` is Anthropic's Claude API (`ANTHROPIC_API_KEY`, default model
`claude-opus-5-5`, effort `medium`), with the same
`chat_json(prompt, schema)` as Infomaniak. **Prompt caching**: the scorer and
the generator pass `cache_prefix`, the start of the prompt that is the same
for every job (the CV, and for the generator the dossier too), which goes as
its own block marked `cache_control`. Keep the job-specific placeholders
*after* it in `eval_prompt.txt` and `generator_prompt.txt`
(`test_claude.py` checks), or every call pays full price. `claude.USAGE`
totals tokens per model. Answers are constrained with
structured outputs; `strict_schema` closes every object
(`additionalProperties: false`) and drops bounds the API rejects, so the
schemas elsewhere stay as they are. No `temperature` is sent (current models
reject it), and a classifier refusal is re-run server-side
(`fallbacks: "default"`). `llm.py` holds every provider - Infomaniak, Claude,
and the Gemini and Groq cascades - and asks them in `LLM_PROVIDERS` order
(default `infomaniak,claude,gemini,groq`; one left out is never asked). Every
caller goes through `llm.chat_json`; none has its own provider code. Decline
emails pass `private=True`: Infomaniak and Claude only.

### `generate_from_url.py`
One advert by URL, for the dashboard's + button - or by its text: pasted
(`/api/jobs/from-text`) or from an uploaded PDF (`/api/jobs/from-pdf`), both
through `run_for_text`, with an id from the text (`text-<sha1>`), no link,
and source `text` / `pdf` (the PDF kept as `CVS_DIR/jobs/<id>_advert.pdf`).
A link that serves a PDF (`is_pdf_link`) is downloaded over HTTP and read
(`read_pdf_link`), never opened in the browser, here and in `link_queue`.
The applier needs the employer's link for jobs with no page or a PDF link
(`plan_start` -> `needs_link`). The metadata comes from `llm.chat_json`. With several links in its
box (pasted one per line, or from an uploaded text file or saved page, parsed
by `/api/links/parse` with `link_queue.urls_in`), the button instead calls
`/api/jobs/from-urls` → `link_queue.add_and_read`: queue them, read them now
(LinkedIn ones logged out through `public_jobs`), and score them, filed on To
Do or Discarded by score like any queued link; links already on the board are
listed, not re-read. Reads the page, scores it, and
files it on To Do *whatever it scores* — a link pasted by hand is a job already
chosen. If the link is for a job already approved or applied to, it goes back
where it was. `--generate` writes the documents immediately. A LinkedIn link
is always reduced to `/jobs/view/<id>/` first (`canonical_url`): links copied
from LinkedIn or its emails carry sign-in tokens. In safe mode every page is
read in a fresh `chromium.launch()` browser, never the profile, and a LinkedIn
sign-in wall is reported, not worked around.

### `search.py` — the board's search box
`/api/search` (`search.search`): free text over title, company, place, the
advert, the scoring reasoning, notes and history, with the filters
(`read_filters`: columns, sources, score, date added, salary, work
arrangement, recruiter, language, archived). Text is folded (`fold`: case,
accents, ß) and a word matches at the start of a word, so "AI" does not find
"email". A place matches its other names (`PLACES`), a company its
`COMPANY_ALIASES`, and a spelt-out umlaut the plain letter ("zuerich"). Only
a word that no title, company or place contains gets spelling neighbours
(edit distance 1, 2 from nine letters): "Lausane" finds Lausanne, but
"Geneva" never finds Genova. Query syntax: "phrases", OR, -word, and field
prefixes (`FIELD_NAMES`). The folded text of every job is cached and rebuilt
when `jobs.db` or its WAL changes (about a second; the dashboard builds it at
start). The board shows the results in their columns and hides empty ones
(`searchActive`/`searchJobs` in `app.js`); a job only the search found
(archived) is never added to `allJobs`.

### `job_chat.py` — Ask about this job
The detail view's chat (`/api/jobs/<id>/ask`). Each question goes to
`llm.chat_json(task='writing')` with `prompts/ask_prompt.txt`, the candidate's
CV and dossier (the cached start), and the job whole: every field, the
reasoning and factors, notes, history, the advert and the text of the
documents written for it (`documents`: each .docx, or the PDF when there is no
.docx), and the conversation so far (last `MAX_TURNS`). Conversations are
stored per job in `job_chat_messages` - a question with its answer, never a
question no model answered - shown when the job is opened
(`GET /api/jobs/<id>/chat`) and kept until Clear (`DELETE`).

### `exports.py` / `orp_export.py` — exporting applications
The dashboard's Export (`/api/export`, or `python exports.py <format>
<YYYY-MM|YYYY> [fields]`) writes the applications of a period as a CSV: a
month, a year, or two dates, both included (`period`). An application counts
on the day its job first moved to Applied (`orp_export.applications`).
The dialog sends the jobs themselves (`selection`, `{'type': 'jobs', 'ids',
'label', 'period'}`): the board's chosen columns (Applied by default; the
ORP format starts with Applied, Interviewing and Declined, where a period's
applications sit), all of them or only what the current filters show
(`shownJobs` in `app.js`, as `renderBoard` last drew it), and - unless "Any
time" is picked - only those applied to in the period. Without a period the
jobs may never have been applied to: their `applied_date` is empty, and the
ORP format leaves them out and says how many. An ORP file is named after
its period alone, so the month's entered-marks survive a change of columns.
Formats: `full` is every column of the job plus what is worked out (date
applied, the employer's address, the advert's contact, workload, result,
decline reason; `fields` gives the order, long texts last); `custom` is the
fields picked from that list, in that order; both go to `CVS_DIR/exports`.
`orp` is the unemployment office's (`orp_export.py`), written to
`CVS_DIR/orp/<period>.csv`: the fields of Job-Room's proof-of-search form
(date, "Par voie électronique", employer and address, contact, position,
link, workload, interview, result from the board's status today, and the
employer's reason when it declined), with `INSTRUCTIONS.md` telling an
assistant (Claude Cowork) how to enter them. The address is read from the
cover letter's header (`letter_header`: street and postcode only when the
advert gave them), else the town from the location; a row with no town says
so and is never guessed. The assistant records each saved row in
`orp_status`, which a new export of the period keeps (`previous_status`), so
nothing is entered twice. The tool itself never touches Job-Room for this.

### `app.py` / `static/app.js` / `templates/index.html`
Flask dashboard. Columns: Pending Eval (`new`), To Do, Approved, Applied,
Interviewing, Declined, Discarded (status `rejected`; the
label changed, the status did not) — every one ordered by last
modification, newest first, unless its sort control (added to every column by
`addSortControls` in `app.js`, remembered per column) picks date added, score
or salary - or, on To Do and Approved, the deadline. Salary sorts on `salary_annual`, the scorer's annual figure in
`SALARY_CURRENCY`; `python evaluate.py --salary-figures` fills it for jobs
scored before it was stored, else the board reads the estimate's text. Every
column has Clear filters (its text and score filters). The detail view of a
discarded job (`rejected` or `scored`) has Approve, which writes the documents
like any approval; the chat's input takes focus only after a question, so the
view opens at its top. There is no
clear-the-column button: Select all and a bulk move do that. Every card has a checkbox; "Select all" takes the
cards on screen (not those a filter hides or behind Load More), and while any
are selected the column offers its moves in a menu (`BULK_ACTIONS` in
`app.js`). `/api/jobs/bulk` makes the moves, skips jobs a background run
holds, and writes documents for jobs approved together one after another
(Approved's Regenerate documents rewrites them the same way, status unchanged).
The menu is hidden with `visibility`, not removed, so the cards never shift.
A track filter above the board (`/api/tracks`) applies to every column, and each
column's text and score filters to all its jobs, not just the cards drawn:
`renderBoard` builds every column from the jobs that pass, so counts ("n of
m") and Load More follow the filters. Below
768px wide (`style.css`'s phone block) the board shows one column per screen
width, with a sticky `.column-nav` strip of column names and counts to jump
between them (`renderColumnNav` in `app.js`). `/api/settings` edits `search_criteria.md` and
`rules.md` in place, keeping a `.bak`, refusing empty content, and reporting
what the next run will search for.

## Statuses

| Status | Meaning |
|---|---|
| `new` | Scraped, not yet scored. |
| `scored` | Below the bar. Shown on Discarded for `REJECTED_BOARD_DAYS` after its last change (job_history, else `created_at`), then hidden — the row stays, so the scraper still recognises the job. |
| `rejected` | Discarded: by hand, by the same-company comparison, as a duplicate, or never fetched. Same board rule. Shown as "Discarded". |
| `to_apply` | At or above the bar. (`generated` is the same column, with documents.) |
| `approved` | Approved by hand; documents are written on this transition. |
| `ready_to_submit` | Form filled, open in Chrome, waiting for a person to send it. Shown in Approved, tagged "Form filled" — no column of its own. |
| `easy_apply` | LinkedIn Easy Apply only — left for a person, nothing clicked. Shown in Approved, tagged. |
| `applied` | Submitted — set only when the applier pressed submit itself, or by hand. |
| `interviewing` | Set by hand. |
| `declined` | The employer turned the application down: by hand (with a reason) or from LinkedIn's decline email. Never hidden. |
| `failed` | No apply button, closed listing, CAPTCHA, or unmappable fields. Shown in Approved with a red "Failed" tag — there is no Failed column; Fill Now / Apply Now try again, and "Clear the Failed mark" makes it `approved`. |
| `generating` / `evaluating` / `applying` | Transient, while a background run holds the job. The dashboard no longer sets `generating`: Approve and Regenerate write documents without changing the status (`generator.generate_for_job(final_status=None)`); `app.WRITING` lists those jobs and the API reports `writing_assets`, which the card shows as "Writing documents". |

**Protected statuses.** `approved`, `ready_to_submit`, `easy_apply`,
`applied`, `interviewing` and `declined` record a person's decision
(`db.PROTECTED_STATUSES`). Re-evaluating, regenerating or re-adding a job by
link must leave it in one of those — a new score informs, it does not undo an
application. Re-evaluating from the dashboard also never takes a job off To
Do, nor changes a failed one (`app.KEPT_ON_REEVALUATE`), and a scoring that fails puts
the job back where it was; a discarded job that now passes still moves up to
To Do. Only the nightly scoring of a new advert files by score.

## Models

**Per task, for every provider** (`model_settings.py`): `<P>_MODELS`,
`<P>_MODELS_SCORING`, `<P>_MODELS_WRITING` (cascades) and `<P>_EFFORT`,
`<P>_EFFORT_SCORING`, `<P>_EFFORT_WRITING`, with `<P>` one of CLAUDE,
INFOMANIAK, GEMINI, GROQ. `llm.chat_json(task=)` hands every provider the
task ('scoring': the scorer and the small reads around it; 'writing': CVs,
letters, translation; none: the applier, declines), and each reads its own.
A task's setting beats the general one, which beats the module's default.
Effort is Claude's `effort`, Infomaniak's and Groq's `reasoning_effort`,
Gemini's thinking level, mapped to the nearest level each has
(`effort_for`); a model that answers 400 to it is asked again without and
not sent it again in the process. Claude's older `CLAUDE_MODEL` /
`CLAUDE_MODEL_SCORING` / `CLAUDE_MODEL_WRITING` still work. `python llm.py`
prints what each task uses; `--models` lists what the keys can use. The
weight sets in `scoring_weights.yaml` are per model, so a model newly used
for scoring has none of its own until `scoring.fit` is run for it.

`LLM_PROVIDERS` sets the order; by default Infomaniak (`google/gemma-4-31B-it`
→ `mistralai/Mistral-Small-4-119B` → `swiss-ai/Apertus-v1.5-70B`), then Claude
(`claude-opus-5-5`), then the Gemini cascade, then Groq's `gpt-oss` models. The
cascades live in `llm.py` and are shared by every caller.

gemma leads despite being slower. Scoring the same 395 jobs with gemma and
Mistral showed they agree on only 11%, with Mistral averaging 1.59 points high
— not taste but rule-following: Mistral treats the hard gates in `rules.md` as
preferences, passing jobs in the wrong location and duplicates of applications
already sent. A lenient evaluator is worse than a slow one.

The models read screenshots accurately but cannot ground coordinates (off by
130-320px on buttons 150px wide). If clicking from a screenshot is ever needed,
number the DOM elements on the image and ask which number.

## Applier invariants

Do not weaken these. Each one exists because it failed once.

- **It never invents an answer.** Anything `profile.yaml` does not cover is
  left blank, listed in the job's note, and collected into the batch email
  (grouped by question) so it can be added there. Single-job runs report on the
  dashboard only.
- **The pre-submit gate** blocks submission unless every required field is
  filled, nothing was left unanswered, no field refused input, and every
  required upload got a document.
- **No blind force-clicks.** A forced click lands at the element's coordinates
  whatever is painted above it; on a modal wizard that is *Next*, and the form
  silently advances. Tick boxes with the DOM `click()` method, which fires the
  page's handler without hit-testing. Setting `el.checked` is not enough: React
  re-renders from its own state and drops it.
- **Controls come from the open dialog, never the page behind it** — a site's
  own chrome (a chat widget's "Send") must not be taken for the form's submit.
- **Values are checked after filling.** A rejected value is retried in other
  shapes (phone numbers: E.164, 00-prefixed, national) and otherwise reported.
- **Submitting can be switched off** with
  `policies.never_submit_without_review: true` in `profile.yaml`. The applier
  then only fills, whatever it is asked (`--submit` included), the endpoint
  refuses a submit request, and Apply Now is disabled with a tooltip saying how
  to enable it.
- **It does not solve CAPTCHAs.** That gate is deliberate.
- **Account creation is allowed** when `policies.allow_account_creation` is set.
  Generated passwords go to `CVS_DIR/ats_accounts.yaml` (chmod 600) *before* the
  registration is submitted.
- **The browser profile is shared** with the scraper and the + button in full
  mode. The applier reclaims it only from an orphaned browser; one owned by a
  live run is left alone and the run refuses to start.
- **In safe mode the applier never reaches LinkedIn.** It runs in
  `employer_profile` (`mode.open_employer_session`), which aborts every request
  to linkedin.com at the browser level, and starts from the employer's page:
  the job's `apply_url` (pasted on the dashboard) or its link when that is not
  LinkedIn (`applier.plan_start`). A job with only a LinkedIn link stays
  Approved with a note asking for the employer link; do not add a fallback to
  the posting.
- **One run, fed by a queue.** Fill Now and Apply Now on the dashboard add the
  job to `app.APPLY_QUEUE` (with its own submit choice) and start a run only
  if none is active; the run (`run_applications(queue=...)`) takes newly
  queued jobs after every job and while forms wait for review, in a new tab
  of the same browser, and ends only when `queue(final=True)` is empty. Never
  answer a click with "busy", and never start a second browser on the profile.
  Stop / Close forms ends the run and drops what is still queued (those jobs
  stay Approved).
- **A sign-in wall pauses the job, it does not end it.** `process_job` returns
  `login_needed` with the wall's tab (`login_pause`); the run keeps that tab
  open, lists the job in `applier.WAITING_LOGIN` (the card shows "Log in, then
  Continue") and goes on with the queue. Continue (`/api/jobs/<id>/continue`)
  queues it as a resume, and `_walk_to_form` carries on from that tab as it is
  now - never navigating away, which would lose the login. The job's status
  never changes while paused; a run that ends first leaves it where it was
  with a note. There is no Account Required status any more (`db.init_db`
  moved jobs parked there back to Approved).
- **A form that creates the account is filled, not paused.** SuccessFactors
  and similar put the CV upload, contact details and "Choose password" on one
  page (`registration_form`: password fields plus an upload or 6+ other
  fields). Everything but the passwords is filled; password fields are never
  shown to the model nor filled by index (`apply_actions` skips an idx it
  was not given), and the gate never submits such a form (`PASSWORD_LEFT`).
  The candidate chooses the password. A plain sign-in page still pauses.
- **Every job gets its own tab**, and a filled form stays open until it has been
  idle — values unchanged — for `APPLY_REVIEW_IDLE_MINUTES`. Nothing persists a
  half-filled form, so a closed tab is lost work.
- **Waits are jittered** (`APPLY_PACE`): identical gaps between clicks are a
  cheap automation signal, and this is the scraper's own LinkedIn session.
- **Every page touched is screenshotted** into the application folder, numbered
  in order, with a `<job_id>_run.json` manifest recording which file went into
  which field. Re-filling a job deletes its previous trail first.

**Uploads** are routed by the model from a menu built at run time — the
generated `cv` and `cover_letter` plus the `attachments:` in `profile.yaml` — so
it cannot name a file that does not exist. `ATTACHMENT_RULES` is the fallback.
Where a form wants the cover letter as text rather than a file, the model asks
for it by placeholder and the letter is pasted verbatim from its salutation on.

### LinkedIn Easy Apply is not automated

Deliberately. Easy Apply runs inside LinkedIn on the candidate's own logged-in
account — the most bot-like thing this tool could do with it, for a saving of
about three clicks, against the risk of a restricted account and a lost
network. The applier reads the apply control's accessible name and, if it says
"Easy Apply", stops *without clicking*: the job becomes `easy_apply` with a
direct link, shown in the Approved column with an Easy Apply tag. Do not add Easy Apply
automation back.

Only external applications are automated: the applier follows the posting's
Apply link off LinkedIn and fills the employer's own form.

## Quirks

- **DOCX → PDF fonts.** LibreOffice's headless backend on macOS resolves fonts
  through fontconfig, which cannot see the system fonts, and substitutes all of
  them; Verdana has no metric-compatible clone and falls back to a serif.
  `SOFFICE_VCLPLUGIN=osx` (the macOS default) fixes it, and the converter warns
  when a last-resort font appears in its output. On Linux, install the
  Microsoft core fonts.
- **`pgrep` and a leading `--`.** A pattern starting with `--` is parsed as an
  option; pass `--` first. The profile-lock code was a silent no-op for weeks
  because of this.
- **`python-docx`** is finicky: the prompt makes the model replace the CV's
  skills paragraph whole rather than edit it in place.
- **Memory.** A batch aborts below `APPLY_MIN_FREE_MB` (Linux only — macOS
  reports no figure); a runaway run once took a shared host down.
- **Windows.** Set `SOFFICE_PATH` to `soffice.exe` and start the dashboard with
  `start_dashboard.bat`. The macOS-specific pieces (LaunchAgent, the `osx`
  LibreOffice backend) do not apply.
