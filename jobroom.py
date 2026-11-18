"""New jobs from Job-Room (job-room.ch), Switzerland's public job portal.

Job-Room is run by SECO, the State Secretariat for Economic Affairs. Every
employer subject to the Stellenmeldepflicht posts there, and jobs.ch, jobup.ch
and JobScout24 pass their adverts on to it, so it covers much of the Swiss
market in one place. Its job service answers the same searches its website
makes. That service is not published for other programs and robots.txt asks
crawlers to keep off the adverts. **Switch this on only with SECO's permission**
(jobroom-api@seco.admin.ch), and keep to whatever limits it sets.

The searches are the keywords in CVS_DIR/search_criteria.md, all of
Switzerland; a keyword pinned only to other countries is skipped. The service
matches a keyword anywhere in the advert, so only titles that match a keyword
(`ats_feeds.title_matches`) are kept. A search result carries a 300-character
excerpt; the full advert is one more request per new job, made in
fetch_descriptions, at most JOBROOM_FETCH_MAX_PER_RUN a run.

Jobs get ids `jobroom-<advert id>`, their Job-Room page as the link, and the
advert's own application link (often the employer's form, or the board that
passed the advert on) as `apply_url`.

Settings (.env): JOBROOM_ENABLED (off by default), JOBROOM_MAX_DAYS_OLD
(default 3; the first run looks back 14), JOBROOM_MAX_PAGES (default 1),
JOBROOM_MAX_CALLS_PER_RUN (default 60), JOBROOM_FETCH_MAX_PER_RUN (default 60).
"""

import os
import random
import time

import requests

import db
from ats_feeds import html_text, title_matches
from dedupe import already_listed

BASE = 'https://www.job-room.ch'
SEARCH = BASE + '/jobadservice/api/jobAdvertisements/_search'
ADVERT = BASE + '/jobadservice/api/jobAdvertisements/{id}'
PAGE = BASE + '/job-search/{id}'           # the advert's page, for a person to open
ID_PREFIX = 'jobroom-'
RESULTS_PER_PAGE = 50
FIRST_RUN_DAYS = 14
CALL_GAP = (3.0, 6.0)                     # seconds between requests
USER_AGENT = 'personal job search (job-room.ch, with permission)'
REFUSED_STATUS = {401, 403, 429}
GONE_STATUS = {404, 410}
# Locations that mean Switzerland, or include it.
SWISS = {'switzerland', 'schweiz', 'suisse', 'svizzera', 'ch', 'worldwide', 'europe', 'emea',
         'remote', 'anywhere', 'dach'}
LANGUAGE_ORDER = ('en', 'fr', 'de', 'it')


class Refused(RuntimeError):
    """Job-Room refused the request: stop the run, never retry around it."""


def configured():
    return os.environ.get('JOBROOM_ENABLED', '').strip().lower() in ('1', 'true', 'yes', 'on')


def _foreign(location):
    """True for a location that is a country other than Switzerland."""
    from adzuna import COUNTRIES
    code = COUNTRIES.get(location.strip().lower())
    return bool(code) and code != 'ch'


def plan_searches(keywords, locations):
    """The keywords to search, and those skipped as only for other countries.
    A city counts as Swiss: the scorer's location rules judge the rest."""
    searches, skipped = [], []
    for keyword, pinned in keywords:
        places = pinned or locations or ['Switzerland']
        if all(_foreign(p) for p in places):
            skipped.append(keyword)
        elif keyword not in searches:
            searches.append(keyword)
    return searches, skipped


def _max_days_old():
    conn = db.get_connection()
    seen = conn.execute('SELECT 1 FROM jobs WHERE job_id LIKE ? LIMIT 1', (ID_PREFIX + '%',)).fetchone()
    conn.close()
    return int(os.environ.get('JOBROOM_MAX_DAYS_OLD', '3')) if seen else FIRST_RUN_DAYS


def _check(response):
    if response.status_code in REFUSED_STATUS:
        raise Refused(f'HTTP {response.status_code}')
    if not response.ok:
        raise RuntimeError(f'HTTP {response.status_code}')


def search(keyword, page, days, session):
    body = {'keywords': [keyword], 'cantonCodes': [], 'professionCodes': [], 'communalCodes': [],
            'permanent': None, 'workloadPercentageMin': 0, 'workloadPercentageMax': 100,
            'companyName': None, 'onlineSince': days, 'displayRestricted': False}
    response = session.post(SEARCH, params={'page': page, 'size': RESULTS_PER_PAGE, 'sort': 'date_desc'},
                            json=body, headers={'Accept': 'application/json', 'User-Agent': USER_AGENT},
                            timeout=30)
    _check(response)
    return response.json()


def _content(advert):
    return (advert.get('jobAdvertisement') or advert).get('jobContent') or {}


def _description(content):
    """The advert's text in the first language of LANGUAGE_ORDER it has."""
    texts = content.get('jobDescriptions') or []
    for lang in LANGUAGE_ORDER:
        for t in texts:
            if (t.get('languageIsoCode') or '').lower() == lang:
                return t
    return texts[0] if texts else {}


def summary(advert):
    """{'id', 'title', 'company', 'location', 'apply_url', 'excerpt'} for a search result."""
    ad = advert.get('jobAdvertisement') or advert
    content = _content(advert)
    text = _description(content)
    place = content.get('location') or {}
    location = place.get('city') or ''
    if place.get('cantonCode'):
        location = f"{location} ({place['cantonCode']})".strip()
    apply = content.get('applyChannel') or {}
    apply_url = (apply.get('formUrl') or content.get('externalUrl') or '').strip()
    if apply_url and '://' not in apply_url:
        apply_url = 'https://' + apply_url        # some adverts give "www.example.ch/..."
    # Search results mark the words that matched with <em>: plain text only.
    return {'id': ad.get('id'), 'title': ' '.join(html_text(text.get('title') or '').split()),
            'company': ((content.get('company') or {}).get('name') or '').strip(),
            'location': location,
            'apply_url': apply_url,
            'excerpt': html_text(text.get('description') or '')}


def store(job, keyword):
    """Add a search result as a 'new' job, its description to come. True if added."""
    job_id = ID_PREFIX + str(job['id'])
    title = job['title'] or 'Unknown role'
    company = job['company'] or 'Unknown'
    if db.job_exists(job_id) or already_listed(title, company):
        return False
    if not db.add_job(job_id, title, company, job['location'], '', PAGE.format(id=job['id']), False):
        return False
    conn = db.get_connection()
    conn.execute('UPDATE jobs SET source = ?, apply_url = ?, snippet = ? WHERE job_id = ?',
                 (f'job-room: {keyword}', job['apply_url'] or None, job['excerpt'] or None, job_id))
    conn.commit()
    conn.close()
    return True


def ingest(criteria=None, session=None, sleep=time.sleep, days=None):
    """Run the keyword searches and add matching titles. Returns
    ({'<keyword> (Job-Room)': added}, [notes for the summary])."""
    db.init_db()
    if criteria is None:
        from scraper import get_search_criteria
        criteria = get_search_criteria()
    keywords, locations, _ = criteria
    searches, skipped = plan_searches(keywords, locations)
    notes = []
    if skipped:
        notes.append(f"Job-Room: skipped {', '.join(skipped)} (only for countries other than Switzerland)")
    all_keywords = [k for k, _ in keywords]
    days = days or _max_days_old()
    max_pages = int(os.environ.get('JOBROOM_MAX_PAGES', '1'))
    budget = int(os.environ.get('JOBROOM_MAX_CALLS_PER_RUN', '60'))
    session = session or requests.Session()

    stats, calls = {}, 0
    for keyword in searches:
        key = f'{keyword} (Job-Room)'
        stats.setdefault(key, 0)
        for page in range(max_pages):
            if calls >= budget:
                notes.append(f'Job-Room: stopped at {budget} searches (JOBROOM_MAX_CALLS_PER_RUN)')
                return stats, notes
            if calls:
                sleep(random.uniform(*CALL_GAP))
            calls += 1
            try:
                results = search(keyword, page, days, session)
            except Refused as e:
                notes.append(f'⚠️ Job-Room refused a search ({e}); stopped for this run')
                return stats, notes
            except Exception as e:
                print(f"Job-Room: '{keyword}' failed ({e}).")
                break
            jobs = [summary(r) for r in results or []]
            wanted = [j for j in jobs if j['id'] and title_matches(j['title'], [keyword] + all_keywords)]
            added = sum(store(j, keyword) for j in wanted)
            stats[key] += added
            print(f"Job-Room: '{keyword}' page {page + 1}: {len(jobs)} found, "
                  f"{len(wanted)} with a matching title, {added} new")
            if len(jobs) < RESULTS_PER_PAGE:
                break
    return stats, notes


def pending_jobs(limit):
    conn = db.get_connection()
    rows = conn.execute(
        "SELECT job_id, snippet FROM jobs WHERE job_id LIKE ? AND status = 'new' "
        "AND COALESCE(TRIM(description), '') = '' AND COALESCE(fetch_attempts, 0) < ? "
        "ORDER BY created_at DESC LIMIT ?",
        (ID_PREFIX + '%', int(os.environ.get('SAFE_FETCH_MAX_ATTEMPTS', '3')), limit)).fetchall()
    conn.close()
    return rows


def _save(job_id, **columns):
    conn = db.get_connection()
    sets = ', '.join(f'{k} = ?' for k in columns)
    conn.execute(f'UPDATE jobs SET {sets} WHERE job_id = ?', (*columns.values(), job_id))
    conn.commit()
    conn.close()


def fetch_descriptions(max_jobs=None, session=None, sleep=time.sleep):
    """Read the full advert of each new Job-Room job. Returns
    {'fetched', 'closed', 'failed', 'blocked', 'pending'}."""
    db.init_db()
    jobs = pending_jobs(max_jobs or int(os.environ.get('JOBROOM_FETCH_MAX_PER_RUN', '60')))
    session = session or requests.Session()
    stats = {'fetched': 0, 'closed': 0, 'failed': 0, 'blocked': False, 'pending': 0}
    for n, (job_id, snippet) in enumerate(jobs):
        if n:
            sleep(random.uniform(*CALL_GAP))
        advert_id = job_id[len(ID_PREFIX):]
        try:
            response = session.get(ADVERT.format(id=advert_id), timeout=30,
                                   headers={'Accept': 'application/json', 'User-Agent': USER_AGENT})
            if response.status_code in GONE_STATUS:
                _save(job_id, status='scored', score=0,
                      reasoning='Listing closed - the advert is no longer on Job-Room.')
                stats['closed'] += 1
                continue
            _check(response)
            text = html_text(_description(_content(response.json())).get('description') or '')
        except Refused as e:
            print(f'  -> Job-Room refused an advert ({e}). Stopping; the rest stay pending.')
            stats['blocked'] = True
            break
        except Exception as e:
            print(f'  -> {job_id}: could not load ({type(e).__name__})')
            text = ''
        if len(text) >= 200:
            _save(job_id, description=text)
            stats['fetched'] += 1
        else:
            conn = db.get_connection()
            conn.execute('UPDATE jobs SET fetch_attempts = COALESCE(fetch_attempts, 0) + 1 '
                         'WHERE job_id = ?', (job_id,))
            conn.commit()
            conn.close()
            stats['failed'] += 1
    stats['pending'] = len(pending_jobs(10_000))
    return stats


if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(override=True)
    if not configured():
        raise SystemExit('Set JOBROOM_ENABLED=1 in .env first (only with SECO\'s permission).')
    print(ingest())
    print(fetch_descriptions())
