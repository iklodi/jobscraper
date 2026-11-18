"""Job alerts that employers send from their own careers sites.

Joining an employer's "talent community" or setting an alert on its careers
site brings an email of its new jobs every week or so. Those emails come from
the applicant-tracking system the employer runs, not the employer itself, so
one parser per system covers every employer on it:

* SAP SuccessFactors (sent from ...@...jobs2web.com): "Title - City, CC"
  linked to careers.<employer>/job/<slug>/<id>/.
* Teamtailor (sent from ...teamtailor-mail.com): each title linked to
  <careers site>/jobs/<id>-<slug>.

The candidate files these emails under a mail label (EMPLOYER_ALERT_FOLDER;
empty = off). Only links of a known system's job-page shape are taken, and
each is cut back to that page: the emails' links carry tracking parameters
and an id tied to the recipient (SuccessFactors' `eid`). Everything else
filed there - sign-in links, receipts, welcome mail - is skipped, never
followed. The jobs are queued like links the candidate collected
(link_queue): read in a fresh browser, scored, and filed on To Do or
Discarded. The advert is the employer's own page, so it is also where the
applier starts (`apply_url`).

Mail is read as alerts.py reads it (BODY.PEEK; marked read only with
IMAP_MARK_READ, once its jobs are stored); processed messages are kept in
`employer_alert_emails`. Settings: EMPLOYER_ALERT_FOLDER,
EMPLOYER_ALERT_LOOKBACK_DAYS (default 60, first run only).
"""

import datetime
import html
import os
import re
import urllib.parse
from html.parser import HTMLParser

import alerts
import db
import generate_from_url as by_link
from dedupe import already_listed

SOURCE = 'employer alert'


class _Links(HTMLParser):
    """(href, text) for every link in an HTML body."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links, self._href, self._text = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == 'a':
            self._href, self._text = dict(attrs).get('href'), []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag == 'a' and self._href is not None:
            self.links.append((self._href, ' '.join(' '.join(self._text).split())))
            self._href = None


# Links in a plain-text body: "[text](url)" (Markdown-like) or "text (url)".
PLAIN_LINK = re.compile(r'\[([^\]\n]+)\]\((https?://[^\s)]+)\)|^[ \t]*([^\n(\[]+?)[ \t]*\((https?://[^\s)]+)\)', re.M)


def links(message):
    """(url, text) pairs from an email: its HTML part's links, else the
    plain text's. In order, once per url."""
    plain = rich = None
    for part in message.walk():
        if part.get_content_maintype() == 'multipart':
            continue
        payload = part.get_payload(decode=True)
        if payload is None:
            continue
        body = payload.decode(part.get_content_charset() or 'utf-8', errors='replace')
        if part.get_content_type() == 'text/html' and rich is None:
            rich = body
        elif part.get_content_type() == 'text/plain' and plain is None:
            plain = body
    found = []
    if rich:
        parser = _Links()
        parser.feed(rich)
        found = [(html.unescape(href or ''), text) for href, text in parser.links]
    if not found and plain:
        for m in PLAIN_LINK.finditer(plain):
            text, url = (m.group(1), m.group(2)) if m.group(2) else (m.group(3), m.group(4))
            found.append((url, ' '.join(text.split())))
    seen, out = set(), []
    for url, text in found:
        if url and url not in seen:
            seen.add(url)
            out.append((url, text))
    return out


def _bare(url):
    """The link without its query or fragment: the job page itself."""
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit(('https', parts.netloc.lower(), parts.path, '', ''))


def _successfactors(sender, subject, body_text, pairs):
    """Jobs in a SuccessFactors (jobs2web) alert. Titles read "Role - City, CC"."""
    jobs = []
    for url, text in pairs:
        path = urllib.parse.urlsplit(url).path
        if not re.search(r'/job/[^/]+/\d+/?$', path) or not text:
            continue
        # The place follows the last " - " and has a comma in it ("Zurich
        # (Opfikon), CH", "Prilly, Switzerland"); a dash inside the role
        # ("Manager - Business Technology") is not a place.
        title, location = text, ''
        head, sep, tail = text.rpartition(' - ')
        if sep and ',' in tail and head.strip():
            title, location = head.strip(), tail.strip()
        jobs.append({'url': _bare(url), 'title': title, 'location': location})
    m = re.search(r'joined (?:the )?(.+?) Talent Community', body_text, re.I) \
        or re.search(r'communaut[ée] de talents (.+?) le ', body_text, re.I) \
        or re.search(r'Talent Community (?:von|de|di) (.+?) (?:am|le|il) ', body_text, re.I)
    employer = m.group(1).strip() if m else ''
    return employer, jobs


def _teamtailor(sender, subject, body_text, pairs):
    """Jobs in a Teamtailor alert: each title links to /jobs/<id>-<slug>."""
    jobs = [{'url': _bare(url), 'title': text, 'location': ''}
            for url, text in pairs
            if re.search(r'/jobs/\d+(?:-[\w-]*)?/?$', urllib.parse.urlsplit(url).path) and text]
    # The subject starts with the employer: "Example Group : 2 new jobs ...".
    m = re.match(r'^\s*(.+?)\s*[:\-–]\s', subject or '')
    return (m.group(1) if m else ''), jobs


# (sender's domain, the alert sender's own name, system, parser). Only the
# address a system sends alerts from counts: Teamtailor also mails receipts
# from a recruiter's address, linking the job applied for - not a new job.
SYSTEMS = (
    (re.compile(r'jobs2web\.com$', re.I), re.compile(r'job(notification|alert)', re.I),
     'SuccessFactors', _successfactors),
    (re.compile(r'teamtailor-mail\.com$', re.I), re.compile(r'^no-?reply$', re.I),
     'Teamtailor', _teamtailor),
)


def parse(message):
    """(system, employer, [job, ...]) for an employer alert, or (None, '', [])
    for any other email. A job is {'url', 'title', 'location'}."""
    sender = (email_address(message.get('From')) or '').lower()
    local, _, domain = sender.rpartition('@')
    subject = alerts._decode(message.get('Subject'))
    for pattern, alert_sender, system, parser in SYSTEMS:
        if pattern.search(domain) and alert_sender.search(local):
            body_text = alerts.message_text(message)
            employer, jobs = parser(sender, subject, body_text, links(message))
            return system, employer, jobs
    return None, '', []


def email_address(value):
    import email.utils
    return email.utils.parseaddr(value or '')[1]


def store(employer, jobs, system, source=None):
    """Queue the jobs not yet on the board. Returns how many were added.
    `source` labels them on the board (default "employer alert: <employer>")."""
    added = 0
    for job in jobs:
        url = job['url']
        if by_link.existing_job(url):
            continue
        if employer and already_listed(job['title'], employer):
            continue
        job_id = by_link.job_id_for(url)
        if db.add_job(job_id, job['title'] or 'Unknown role', employer or 'Unknown',
                      job['location'] or '', '', url):
            conn = db.get_connection()
            conn.execute('UPDATE jobs SET source = ?, apply_url = ? WHERE job_id = ?',
                         (source or f'{SOURCE}: {employer or system}', url, job_id))
            conn.commit()
            conn.close()
            added += 1
    return added


def folder():
    return os.environ.get('EMPLOYER_ALERT_FOLDER', '').strip().strip('"')


def configured():
    return bool(folder()) and alerts.configured()


def ingest(imap_factory=None):
    """Read new emails in EMPLOYER_ALERT_FOLDER and queue their jobs.
    Returns {employer: jobs added}; emails that are not alerts count nowhere."""
    db.init_db()
    stats = {}
    lookback = int(os.environ.get('EMPLOYER_ALERT_LOOKBACK_DAYS', '60'))
    for message_id, message in alerts.read_mail(None, 'employer_alert_emails', imap_factory,
                                                mark_read=alerts.mark_read_enabled(),
                                                folder=folder(), lookback_days=lookback):
        system, employer, jobs = parse(message)
        added = store(employer, jobs, system) if jobs else 0
        if system and jobs:
            key = employer or system
            stats[key] = stats.get(key, 0) + added
            print(f'  {key} ({system}): {len(jobs)} listed, {added} new')
        conn = db.get_connection()
        conn.execute('INSERT OR IGNORE INTO employer_alert_emails '
                     '(message_id, received_at, employer, system, jobs_listed, jobs_added, processed_at) '
                     'VALUES (?, ?, ?, ?, ?, ?, ?)',
                     (message_id, alerts.received_at(message), employer, system, len(jobs), added,
                      datetime.datetime.now().isoformat(sep=' ', timespec='seconds')))
        conn.commit()
        conn.close()
    return stats


if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(override=True)
    if not configured():
        raise SystemExit('Set IMAP_HOST, IMAP_USER, IMAP_PASSWORD and EMPLOYER_ALERT_FOLDER in .env first.')
    print(ingest())
