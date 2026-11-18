"""Job links collected by the candidate, queued on the board and read later.

A list of adverts - pasted links, a saved page of them - is queued as Pending
Eval jobs with only a link (`queue`). `fetch_pending` then reads each advert
the way the dashboard's + button does (generate_from_url), always in a fresh
browser with no profile, and stores its title, company, location and text;
the nightly scoring files it on To Do or Discarded like any other job.

These are single adverts the candidate chose, read once each, 5-10 s apart:
not a crawl of any site. A LinkedIn link is not read here - it is reduced to
its job id and left to public_jobs.py, which reads LinkedIn's public pages.

Settings (.env): LINK_FETCH_MAX_PER_RUN (default 60). A link that cannot be
read is tried on later runs; public_jobs.expire_stale retires it after
SAFE_FETCH_MAX_AGE_DAYS.
"""

import asyncio
import html
import os
import random
import re
import sys
import urllib.parse

from playwright.async_api import async_playwright

import db
import dedupe
import generate_from_url as by_link

SOURCE = 'link list'
PLACEHOLDER = '(to fetch) '
URL = re.compile(r'https?://[^\s"\'<>`]+')
# Links in a saved page that are not adverts: fonts, scripts, styles.
NOT_ADVERTS = re.compile(r'fonts\.(googleapis|gstatic)\.com|cdnjs\.|cdn\.jsdelivr|unpkg\.com|'
                         r'\.(css|js|png|jpe?g|svg|woff2?)(\?|$)', re.I)
PAUSE = (5.0, 10.0)


def urls_in(text):
    """The advert links in a pasted list or a saved HTML page, in order, once each."""
    found = (u.rstrip('.,);\'"') for u in URL.findall(html.unescape(text)))
    return list(dict.fromkeys(u for u in found if not NOT_ADVERTS.search(u)))


def queue(urls):
    """Add each link as a Pending Eval job with no description yet.
    Returns {'added': n, 'ids': [new job ids], 'known': [(url, job_id, status)]}."""
    db.init_db()
    added, ids, known = 0, [], []
    for url in urls:
        url = by_link.canonical_url(url)
        existing = by_link.existing_job(url)
        if existing:
            known.append((url, existing['job_id'], existing['status']))
            continue
        host = urllib.parse.urlparse(url).hostname or url
        host = re.sub(r'^www\.', '', host)
        if db.add_job(by_link.job_id_for(url), PLACEHOLDER + host, host, '', '', url):
            conn = db.get_connection()
            conn.execute('UPDATE jobs SET source = ? WHERE job_id = ?', (SOURCE, by_link.job_id_for(url)))
            conn.commit()
            conn.close()
            added += 1
            ids.append(by_link.job_id_for(url))
    return {'added': added, 'ids': ids, 'known': known}


def pending(limit, only=None):
    """Queued links not yet read: Pending Eval, no description, not LinkedIn.
    `only`: just these job ids."""
    conn = db.get_connection()
    rows = conn.execute(
        "SELECT job_id, link FROM jobs WHERE status = 'new' AND job_id LIKE 'url-%' "
        "AND COALESCE(TRIM(description), '') = '' AND COALESCE(fetch_attempts, 0) < ? "
        "ORDER BY created_at LIMIT ?",
        (int(os.environ.get('SAFE_FETCH_MAX_ATTEMPTS', '3')), limit)).fetchall()
    conn.close()
    return [row for row in rows if row[0] in only] if only is not None else rows


def failed(job_id):
    conn = db.get_connection()
    conn.execute('UPDATE jobs SET fetch_attempts = COALESCE(fetch_attempts, 0) + 1 WHERE job_id = ?', (job_id,))
    conn.commit()
    conn.close()


GONE = {404, 410}


def closed(job_id, status):
    """The advert is gone from its site: nothing to apply for, nothing to score."""
    conn = db.get_connection()
    conn.execute("UPDATE jobs SET status = 'scored', score = 0, reasoning = ? WHERE job_id = ?",
                 (f'Listing closed - the advert is no longer online (HTTP {status}).', job_id))
    conn.commit()
    conn.close()


def store(job_id, meta, description, final_url):
    """Fill in the queued job, or retire it when the advert is already on the
    board. Returns (summary line, whether it was a duplicate)."""
    conn = db.get_connection()
    known = conn.execute('SELECT title, company, location FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
    # What the job already has stands when the page gives nothing better: an
    # employer's alert email names the employer, the role and the place; a
    # bare queued link has only placeholders.
    kept = lambda value: value if value and not value.startswith(PLACEHOLDER) else ''
    old_title, old_company, old_location = (known or ('', '', ''))
    placeholder_company = bool(old_title and old_title.startswith(PLACEHOLDER))
    title = (meta.get('title') or '').strip() or kept(old_title) or 'Unknown role'
    company = ((meta.get('company') or '').strip()
               or ('' if placeholder_company else (old_company or '').strip()) or 'Unknown')
    location = (meta.get('location') or '').strip() or (old_location or '')
    conn.execute('UPDATE jobs SET title = ?, company = ?, location = ?, description = ?, link = ?, '
                 'hiring_manager_name = COALESCE(?, hiring_manager_name), jd_language = ? WHERE job_id = ?',
                 (title, company, location, description, final_url,
                  meta.get('hiring_manager_name'), meta.get('jd_language'), job_id))
    conn.commit()
    conn.close()
    copy = dedupe.duplicate_of(title, company, exclude=job_id)
    if copy:
        db.update_job_status(job_id, 'rejected')
        db.add_job_note(job_id, f'Duplicate of #{copy}')
        return f'{title} at {company}: already on the board as #{copy}', True
    return f'{title} at {company}', False


async def fetch_pending(max_jobs=None, pause=PAUSE, on_progress=None, only=None):
    """Read queued links. Returns {'read': n, 'duplicates': n, 'closed': n,
    'failed': n, 'pending': n}. A 404 or 410 closes the job; anything else that
    cannot be read (a 403 refusal, a login) is tried again on later runs."""
    db.init_db()
    max_jobs = max_jobs or int(os.environ.get('LINK_FETCH_MAX_PER_RUN', '60'))
    jobs = pending(10_000 if only is not None else max_jobs, only)[:max_jobs]
    stats = {'read': 0, 'duplicates': 0, 'closed': 0, 'failed': 0, 'pending': 0}
    if jobs:
        async with async_playwright() as p:
            # A fresh browser, never the LinkedIn profile: these are other sites.
            browser = await p.chromium.launch(headless=True)
            context = await browser.new_context(locale='en-US', viewport={'width': 1440, 'height': 900})
            try:
                for index, (job_id, url) in enumerate(jobs):
                    if index:
                        await asyncio.sleep(random.uniform(*pause))
                    if on_progress:
                        on_progress(f'Reading advert {index + 1} of {len(jobs)}...')
                    page = await context.new_page()
                    try:
                        # A PDF advert is downloaded and read; a browser
                        # would only offer to save it.
                        data = (by_link.read_pdf_link(url) if by_link.is_pdf_link(url)
                                else await by_link._read_page(page, url))
                    except Exception as e:
                        print(f'  -> {url}: could not load ({type(e).__name__})')
                        failed(job_id)
                        stats['failed'] += 1
                        continue
                    finally:
                        await page.close()
                    description = (data.get('description') or '').strip()
                    if data.get('status') in GONE:
                        print(f'  -> {url}: the advert is gone (HTTP {data["status"]})')
                        closed(job_id, data['status'])
                        stats['closed'] += 1
                        continue
                    if (data.get('status') or 200) >= 400 or len(description) < 200 \
                            or by_link.LOGIN_WALL.search(data.get('page_text', '')):
                        print(f'  -> {url}: no advert to read (HTTP {data.get("status")})')
                        failed(job_id)
                        stats['failed'] += 1
                        continue
                    meta = by_link.extract_metadata(description, data.get('title', ''))
                    ld = data.get('ld') or {}
                    for key in ('title', 'company', 'location'):
                        if ld.get(key) and not meta.get(key):
                            meta[key] = ld[key]
                    if not meta.get('company'):
                        meta['company'] = data.get('og_site') or None
                    line, duplicate = store(job_id, meta, description, data.get('final_url') or url)
                    stats['duplicates' if duplicate else 'read'] += 1
                    print(f'  -> {line}')
            finally:
                await browser.close()
    stats['pending'] = len(pending(10_000))
    return stats


def _job(job_id):
    conn = db.get_connection()
    row = conn.execute('SELECT title, company, status, score, COALESCE(TRIM(description), \'\') != \'\' '
                       'FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
    conn.close()
    return row


async def add_and_read(urls, instructions=None, on_progress=None, score=None):
    """The + button with several links: queue them, read the adverts now
    (LinkedIn ones logged out, through public_jobs) and score what was read,
    so they land on To Do or Discarded by score like any queued link. Links
    already on the board are reported, not read again. `score(job_id,
    instructions)` is for tests; by default evaluate.evaluate_single_job."""
    import evaluate
    import public_jobs
    progress = on_progress or (lambda message: None)
    score = score or (lambda job_id, extra: evaluate.evaluate_single_job(job_id, extra))
    queued = queue(urls)
    ids = queued['ids']
    if ids:
        progress(f'Queued {len(ids)} link(s); reading the adverts...')
        await fetch_pending(max_jobs=len(ids), on_progress=progress, only=set(ids))
        linkedin = [job_id for job_id in ids if not job_id.startswith('url-')]
        if linkedin:
            progress(f'Reading {len(linkedin)} LinkedIn advert(s), logged out...')
            await public_jobs.fetch_descriptions(max_jobs=len(linkedin))
    jobs = []
    readable = [job_id for job_id in ids if (row := _job(job_id)) and row[2] == 'new' and row[4]]
    for index, job_id in enumerate(readable):
        progress(f'Scoring {index + 1} of {len(readable)}...')
        score(job_id, instructions)
    for job_id in ids:
        row = _job(job_id)
        if row:
            title, company, status, job_score, _ = row
            jobs.append({'job_id': job_id, 'title': title, 'company': company,
                         'status': status, 'score': job_score})
    return {'ok': True, 'bulk': True, 'queued': len(ids), 'jobs': jobs,
            'known': [{'url': url, 'job_id': job_id, 'status': status}
                      for url, job_id, status in queued['known']]}


if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(override=True)
    usage = 'python link_queue.py add <file or URL>... | fetch'
    if len(sys.argv) < 2 or sys.argv[1] not in ('add', 'fetch'):
        raise SystemExit(usage)
    if sys.argv[1] == 'add':
        urls = []
        for arg in sys.argv[2:]:
            urls += urls_in(open(arg, encoding='utf-8', errors='replace').read()) if os.path.exists(arg) else [arg]
        result = queue(urls)
        print(f"Queued {result['added']} link(s); {len(result['known'])} already on the board.")
        for url, job_id, status in result['known']:
            print(f'  already known: {url} -> #{job_id} ({status})')
    else:
        print(asyncio.run(fetch_pending()))
