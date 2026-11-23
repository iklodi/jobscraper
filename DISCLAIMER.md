# Disclaimer — read before using this tool

This software is provided **as is, without warranty of any kind**. You use it
entirely **at your own risk**. The authors accept no liability for anything
that happens to your accounts, your applications, your data or your job search
as a result of running it.

## Full mode puts your LinkedIn account at risk

LinkedIn's User Agreement prohibits accessing the service with bots, scrapers
or other automated means, and copying data from it. In **full
mode**, this tool does exactly that: it drives a browser signed in to *your*
LinkedIn account to run searches and read job postings.

LinkedIn enforces this against the account. Consequences range from security
checkpoints and CAPTCHAs to temporary restriction and **permanent suspension**
— which would take your professional network with it. LinkedIn does not
distinguish a tool that helps you apply for jobs from one that harvests data.
Using full mode rarely does not make it allowed.

If you use full mode anyway, keep what it does on your account to a minimum:

- **As few search keywords and locations as possible**, and each as focused
  as possible. Every keyword in `search_criteria.md` is searched in every one
  of its locations, so five keywords in four regions are twenty searches a
  night. A precise job title in the cities you would actually work in yields
  a short list; a broad term ("Manager") across a whole country yields
  hundreds of postings, each new one opened through your account.
- **One results page per search** (`LINKEDIN_SEARCH_PAGES=1`, the default).
  Each extra page is another search on your account.
- **Let the other sources do the rest.** Job-alert emails, Adzuna and
  employers' own job feeds and listing pages bring many jobs without touching your account.

This lowers how much the tool does on your account. It does not make it
permitted, and it does not remove the risk.

This project is not affiliated with, endorsed by or connected to LinkedIn, or to
any employer or applicant-tracking system it interacts with.

## Safe mode

For this reason the sample configuration starts in **safe mode**
(`JOBSCRAPER_MODE=safe`). In safe mode it never automates your logged-in
account. New jobs come from job-alert emails, Adzuna's job API, employers'
own job feeds and listing pages, and the adverts you add, and job descriptions are read from
public job pages with no session attached. Applications are filled in
a separate browser that is blocked from reaching LinkedIn, starting from the
employer's own page - which, for a job that came from LinkedIn, you paste in
yourself.

LinkedIn **Easy Apply is never automated** in either mode.

Safe mode lowers the risk to your account. It does not make reading public
pages automatically permitted everywhere, and it does not change your responsibility for how
you use the tool.

## Applications are sent in your name

- **You are responsible for everything submitted.** Review filled forms before
  they are sent. To make the tool fill forms but never submit them, set
  `policies.never_submit_without_review: true` in your `profile.yaml`.
- The applier answers only from your own `profile.yaml` and never invents an
  answer. The CVs and cover letters it writes are, however, produced by an AI
  model and **can misstate facts**. Read them before they go out.
- If you allow it, the applier **creates accounts on employers' sites** in your
  name. Their passwords are stored unencrypted on your machine, in
  `CVS_DIR/ats_accounts.yaml`.

## Your data leaves your machine

To score jobs and write documents, the tool sends your career dossier, your CV
text, your profile answers and job descriptions to **the AI providers you
configure**: Infomaniak, Anthropic (Claude), Google (Gemini) or Groq. Their own terms and privacy
policies apply. A question in a job's **Ask about this job** chat is sent the
same way, with that job's notes, history and the documents written for it. If you configure Adzuna, your search keywords and locations are
sent to its API, and its terms apply to the jobs it returns. If you enable Job-Room (`JOBROOM_ENABLED`, only with SECO's permission), your search keywords are sent to its job service. Employer job feeds
(`companies.yaml`) are read anonymously; nothing about you is sent to them,
and neither is anything to the sites of job links you queue or of the listing
pages you watch, which are read only as far as their robots.txt allows. If you set
`DECLINE_FOLDER`, the text of the emails you file there is sent to Infomaniak
or Anthropic (whichever you configure; never Gemini or Groq) to be read. Job-alert emails are marked read only if you set
`IMAP_MARK_READ`; no email is ever moved or deleted. Screenshots, generated documents and the database stay local.
Summary emails go through the SMTP server you configure.

## Everything else

Scores are an AI model's opinion and will sometimes be wrong in both
directions. Laws on automated access, data protection and job applications
vary by country. Nothing here is legal advice. Check what applies to you.
