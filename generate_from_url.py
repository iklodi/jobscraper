"""Generate a tailored CV and cover letter from a single job URL.

Point it at a LinkedIn posting or any employer's job page; it reads the advert,
records the job, and produces the same documents the nightly pipeline does:

    python generate_from_url.py "https://www.linkedin.com/jobs/view/4448054855/"
    python generate_from_url.py "https://careers.example.com/job/123" -i "stress the cloud work"

In full mode, LinkedIn pages are read in the logged-in browser profile the
scraper uses; if the page comes back as a login wall, run once with --headed
and sign in. In safe mode every page is read in a fresh browser with no
profile, and a LinkedIn link is first reduced to its bare public posting
(issue #16).
"""
import argparse
import asyncio
import hashlib
import os
import re
import sys

from dotenv import load_dotenv
from playwright.async_api import async_playwright

load_dotenv()

import db
from generator import generate_for_job
from evaluate import evaluate_single_job
import llm
import mode
import public_jobs

CHROME_PROFILE_DIR = mode.PROFILE_DIR

# Pull the readable advert out of a page: prefer the containers employers
# actually use, and fall back to the biggest block of text on the page.
EXTRACT_JS = """
() => {
    const pick = (sel) => {
        const el = document.querySelector(sel);
        return el ? el.innerText.trim() : '';
    };
    const linkedin = pick('#job-details') || pick('.jobs-description__content')
        || pick('.show-more-less-html__markup');       // the public, logged-out page
    let best = '';
    if (!linkedin) {
        const candidates = Array.from(document.querySelectorAll(
            'main, article, [role=main], #content, .content, ' +
            '[class*="job-description" i], [class*="jobDescription" i], [id*="description" i]'
        ));
        for (const el of candidates) {
            const t = (el.innerText || '').trim();
            if (t.length > best.length) best = t;
        }
        if (best.length < 400) best = (document.body ? document.body.innerText : '').trim();
    }
    // Most job pages publish schema.org JobPosting - far more reliable than
    // guessing the employer from prose, especially on anonymised adverts.
    let ld = {};
    for (const node of document.querySelectorAll('script[type="application/ld+json"]')) {
        try {
            let data = JSON.parse(node.textContent);
            const items = Array.isArray(data) ? data : (data['@graph'] || [data]);
            for (const item of items) {
                if (!item || item['@type'] !== 'JobPosting') continue;
                const org = item.hiringOrganization;
                const loc = item.jobLocation;
                const addr = (Array.isArray(loc) ? loc[0] : loc || {}).address || {};
                ld = {
                    title: item.title || '',
                    company: (typeof org === 'string' ? org : (org || {}).name) || '',
                    location: [addr.addressLocality, addr.addressCountry]
                        .filter(Boolean).join(', '),
                };
                break;
            }
        } catch (e) { /* malformed block, ignore */ }
        if (ld.title) break;
    }
    const meta = (n) => {
        const el = document.querySelector(`meta[property="${n}"], meta[name="${n}"]`);
        return el ? (el.getAttribute('content') || '').trim() : '';
    };
    return {
        description: linkedin || best,
        title: pick('h1') || document.title || '',
        ld: ld,
        og_title: meta('og:title'),
        og_site: meta('og:site_name'),
        page_text: (document.body ? document.body.innerText : '').slice(0, 4000),
        url: location.href,
    };
}
"""

META_PROMPT = """Read this job advert and return facts about it. JSON only:
{{
  "title": "the job title as advertised",
  "company": "the hiring company (not the job board or recruiter, if the real employer is named)",
  "location": "City, Country as advertised, or 'Remote'",
  "jd_language": "the language the advert is written in, e.g. English, French, German",
  "hiring_manager_name": "the named hiring manager or recruiter if the advert names one, else null"
}}

Use only what the advert says. Where something is not stated, use null.

ADVERT:
{text}
"""

LOGIN_WALL = re.compile(r'sign in to (view|continue)|join linkedin|new to linkedin|'
                        r'log in to continue|please log in', re.I)


def canonical_url(url):
    """A LinkedIn job link reduced to its bare posting; anything else unchanged.

    Links copied from LinkedIn or its emails carry tracking and sign-in
    parameters (otpToken, midToken). Only the job id is kept.
    """
    m = re.search(r'linkedin\.com/(?:comm/)?jobs/view/(?:[^/?#]*?-)?(\d+)', url) \
        or (re.search(r'currentJobId=(\d+)', url) if 'linkedin.com' in url else None)
    return f'https://www.linkedin.com/jobs/view/{m.group(1)}/' if m else url


def job_id_for(url):
    """LinkedIn's own id where there is one, otherwise a stable id for the URL."""
    m = re.search(r'/jobs/view/(\d+)', url) or re.search(r'currentJobId=(\d+)', url)
    if m:
        return m.group(1)
    return 'url-' + hashlib.sha1(url.encode()).hexdigest()[:12]


def existing_job(url):
    """The job a pasted link is for, if it is already in the database; else None.

    Matched on the id the link would get, or on the stored link itself (a job
    found by another source keeps that source's id).
    """
    url = canonical_url(url)
    conn = db.get_connection()
    row = conn.execute('SELECT job_id, title, company, status FROM jobs WHERE job_id = ? OR link = ? '
                       'ORDER BY job_id = ? DESC LIMIT 1',
                       (job_id_for(url), url, job_id_for(url))).fetchone()
    conn.close()
    return dict(zip(('job_id', 'title', 'company', 'status'), row)) if row else None


PDF_TIMEOUT = 60
PDF_MAX_BYTES = 20 * 1024 * 1024


def pdf_text(data):
    """The text of a PDF (bytes), page by page."""
    import io
    import PyPDF2
    reader = PyPDF2.PdfReader(io.BytesIO(data))
    return '\n'.join((page.extract_text() or '') for page in reader.pages).strip()


def is_pdf_link(url):
    """A link that serves a PDF: by its path, else by what the server says it is."""
    import urllib.parse
    if urllib.parse.urlparse(url).path.lower().endswith('.pdf'):
        return True
    import requests
    try:
        head = requests.head(url, allow_redirects=True, timeout=15)
        return 'application/pdf' in (head.headers.get('content-type') or '').lower()
    except Exception:
        return False


def read_pdf_link(url):
    """An advert published as a PDF: downloaded over plain HTTP and its text
    read - a browser only offers to save it ("Download is starting")."""
    import requests
    import urllib.parse
    res = requests.get(url, timeout=PDF_TIMEOUT, stream=True)
    res.raise_for_status()
    data = res.raw.read(PDF_MAX_BYTES + 1, decode_content=True)
    if len(data) > PDF_MAX_BYTES:
        raise ValueError('the PDF is over 20 MB')
    name = os.path.basename(urllib.parse.urlparse(res.url).path)
    return {'description': pdf_text(data), 'title': os.path.splitext(name)[0].replace('-', ' '),
            'final_url': res.url, 'status': res.status_code, 'page_text': '', 'pdf': data}


async def _read_page(page, url):
    """Load a job page and pull the advert out of it."""
    response = await page.goto(url, timeout=60000)
    await page.wait_for_timeout(5000)
    # LinkedIn hides most of the advert behind a "see more" toggle.
    for label in ('See more', 'Show more', 'Voir plus'):
        try:
            btn = page.get_by_role('button', name=re.compile(f'^{label}', re.I)).first
            await btn.click(timeout=2000)
            await page.wait_for_timeout(1000)
            break
        except Exception:
            continue
    data = await page.evaluate(EXTRACT_JS)
    data['final_url'] = page.url
    data['status'] = response.status if response else None
    return data


async def fetch_job_page(url, headed=False):
    if 'linkedin.com' not in url and is_pdf_link(url):
        return read_pdf_link(url)
    async with async_playwright() as p:
        if mode.safe_mode():
            # A throwaway browser: no profile, no cookies, nothing tied to the
            # candidate's LinkedIn account - the same rule as public_jobs.py.
            browser = await p.chromium.launch(headless=not headed)
            try:
                context = await browser.new_context(locale='en-US', viewport={'width': 1440, 'height': 900})
                page = await context.new_page()
                data = await _read_page(page, url)
                if 'linkedin.com' in url:
                    data['walled'] = (data['status'] in public_jobs.BLOCKED_STATUS
                                      or bool(public_jobs.WALL_URL.search(data['final_url'])))
                    if not data['walled']:
                        info = await page.evaluate(public_jobs.READ_PAGE_JS,
                                                   list(public_jobs.DESCRIPTION_SELECTORS))
                        data['apply_type'] = info.get('applyType')
                return data
            finally:
                await browser.close()

        os.makedirs(CHROME_PROFILE_DIR, exist_ok=True)
        browser = await mode.open_linkedin_session(p,
            headless=not headed,
            viewport={'width': 1440, 'height': 900},
        )
        page = browser.pages[0] if browser.pages else await browser.new_page()
        try:
            return await _read_page(page, url)
        finally:
            await browser.close()


META_SCHEMA = {
    'type': 'object',
    'properties': {key: {'type': ['string', 'null']} for key in
                   ('title', 'company', 'location', 'jd_language', 'hiring_manager_name')},
    'required': ['title', 'company', 'location', 'jd_language', 'hiring_manager_name'],
}


def extract_metadata(text, fallback_title):
    """Ask the model for the advert's title/company/location/language - the
    configured providers, in LLM_PROVIDERS order (llm.py)."""
    meta = llm.chat_json(META_PROMPT.format(text=text[:12000]), META_SCHEMA, task='scoring')
    if meta:
        return meta
    print('Could not read the advert automatically; falling back to the page title.')
    return {'title': fallback_title, 'company': 'Unknown', 'location': '',
            'jd_language': None, 'hiring_manager_name': None}


def record_job(job_id, meta, description, url):
    """Insert or refresh the job so the generator (and dashboard) can see it."""
    db.init_db()
    added = db.add_job(
        job_id, meta.get('title') or 'Unknown role', meta.get('company') or 'Unknown',
        meta.get('location') or '', description, url, False,
    )
    conn = db.get_connection()
    conn.execute(
        'UPDATE jobs SET title = ?, company = ?, location = ?, description = ?, link = ?,'
        ' hiring_manager_name = ?, jd_language = ? WHERE job_id = ?',
        (meta.get('title') or 'Unknown role', meta.get('company') or 'Unknown',
         meta.get('location') or '', description, url,
         meta.get('hiring_manager_name'), meta.get('jd_language'), job_id),
    )
    # A job found by a search keeps that source; one first seen here is 'link'.
    conn.execute("UPDATE jobs SET source = 'link' WHERE job_id = ? AND source IS NULL", (job_id,))
    conn.commit()
    conn.close()
    return added


async def run_for_url(url, instructions=None, headed=False, on_progress=None,
                      generate=False):
    """Read a job advert, score it, and put it on the To Do board.

    A URL pasted by hand is a job the candidate already wants to look at, so it
    lands in To Do whatever it scores - the score is there to inform, not to
    filter something deliberately chosen. Documents are written when it is
    approved, not here; pass generate=True to write them straight away.

    Shared by the CLI and the dashboard. Returns a dict describing what happened
    so the caller can report it however it likes.
    """
    def step(message):
        print(message, flush=True)
        if on_progress:
            on_progress(message)

    url = canonical_url(url)
    step(f'Reading {url} ...')
    page = await fetch_job_page(url, headed=headed)
    description = (page.get('description') or '').strip()

    if page.get('walled'):
        return {'ok': False, 'error': (
            f'LinkedIn showed its sign-in wall instead of the public posting at {url}. '
            'Safe mode does not sign in to get past it: try again later, or paste the '
            "employer's own job page instead.")}
    if len(description) < 200 or LOGIN_WALL.search(page.get('page_text', '')):
        if 'linkedin.com' in url and mode.safe_mode():
            hint = ("LinkedIn did not show it to a logged-out visitor; paste the employer's "
                    'own job page instead.')
        elif 'linkedin.com' in url:
            hint = 'Sign in to LinkedIn in the browser on this machine, then try again.'
        else:
            hint = 'The page may need JavaScript, a login, or be region-blocked.'
        return {'ok': False, 'error': f'Could not read the advert at {url}. {hint}'}

    return await score_advert(description, page, url, instructions, step, generate)


def keep_advert_pdf(job_id, data):
    """Keep an advert that came as a PDF with the job's adverts (CVS_DIR/jobs)."""
    folder = os.path.join(os.environ.get('CVS_DIR', 'cvs'), 'jobs')
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f'{job_id}_advert.pdf')
    with open(path, 'wb') as f:
        f.write(data)
    return path


async def run_for_text(text, instructions=None, on_progress=None, source='text', pdf=None, url=None,
                       generate=False):
    """An advert given as its text - pasted, or read from an uploaded PDF -
    scored onto To Do like a link. Its id comes from the text, so the same
    advert pasted twice is one job."""
    def step(message):
        print(message, flush=True)
        if on_progress:
            on_progress(message)
    text = (text or '').strip()
    if len(text) < 200:
        return {'ok': False, 'error': 'That is too short to be a job advert: paste the whole text.'}
    page = {'title': '', 'final_url': url or '', 'pdf': pdf, 'source': source}
    return await score_advert(text, page, url or '', instructions, step, generate)


async def score_advert(description, page, url, instructions, step, generate=False):
    """The advert's text, read: identify the role, record the job, score it and
    put it on To Do. `page` carries what the reader found besides the text."""
    step(f'Read {len(description)} characters. Identifying the role ...')
    meta = extract_metadata(description, page.get('title', ''))

    # Structured data beats the model's reading of the prose, and rescues
    # anonymised adverts ("our client is...") where no employer is named.
    ld = page.get('ld') or {}
    for key in ('title', 'company', 'location'):
        if ld.get(key) and not meta.get(key):
            meta[key] = ld[key]
    if not meta.get('company'):
        # LinkedIn's og:title reads "Company hiring Role in Place"; the site
        # name works for employer career pages.
        og = page.get('og_title') or ''
        m = re.match(r'^(.*?)\s+hiring\s', og, re.I)
        meta['company'] = (m.group(1).strip() if m
                           else page.get('og_site') or '').strip() or None
    if not meta.get('company'):
        # The logged-in LinkedIn app ships no JSON-LD or og: tags, but its page
        # title reads "Role | Company | LinkedIn".
        m = re.match(r'^(?P<title>.+?)\s*\|\s*(?P<company>.+?)\s*\|\s*LinkedIn\s*$',
                     page.get('title') or '')
        if m:
            meta['company'] = m.group('company').strip()
            if not meta.get('title'):
                meta['title'] = m.group('title').strip()

    final_url = canonical_url(page.get('final_url') or url) if (page.get('final_url') or url) else ''
    if final_url:
        job_id = job_id_for(final_url)
    else:
        # Pasted or uploaded: no link, so the text itself names the job.
        job_id = 'text-' + hashlib.sha1(' '.join(description.split()).encode()).hexdigest()[:12]
    record_job(job_id, meta, description, final_url or None)
    if page.get('source') and not final_url:
        conn = db.get_connection()
        conn.execute("UPDATE jobs SET source = ? WHERE job_id = ?", (page['source'], job_id))
        conn.commit()
        conn.close()
    if page.get('pdf'):
        keep_advert_pdf(job_id, page['pdf'])
    if page.get('apply_type'):
        conn = db.get_connection()
        conn.execute('UPDATE jobs SET apply_type = ? WHERE job_id = ?', (page['apply_type'], job_id))
        conn.commit()
        conn.close()

    step(f"Scoring {meta.get('company') or 'Unknown'}: "
         f"{meta.get('title') or 'the role'} ...")
    score = reasoning = None
    prior_status = db.get_job_status(job_id)
    try:
        evaluate_single_job(job_id, instructions)
        row = db.get_connection().execute(
            'SELECT score, reasoning FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
        if row:
            score, reasoning = row[0], row[1]
    except Exception as e:
        step(f'Scoring failed ({e}); the job is on the board without a score.')

    # Whatever it scored, it stays in To Do: evaluate_single_job files a job
    # below the bar as 'scored', which would drop a hand-picked URL into
    # Rejected the moment it was added. Unless the link is for a job already
    # approved or applied to - then it goes back exactly where it was.
    db.update_job_status(job_id, prior_status if prior_status in db.PROTECTED_STATUSES
                         else 'to_apply')

    folder = None
    if generate:
        step('Generating documents ...')
        if await generate_for_job(job_id, instructions, final_status='to_apply'):
            apps = os.path.join(os.environ.get('CVS_DIR', 'cvs'), 'applications')
            made = ([d for d in os.listdir(apps) if d.endswith(f'_{job_id}')]
                    if os.path.isdir(apps) else [])
            folder = os.path.join(apps, made[0]) if made else None

    return {
        'ok': True,
        'job_id': job_id,
        'company': meta.get('company'),
        'title': meta.get('title'),
        'location': meta.get('location'),
        'language': meta.get('jd_language'),
        'hiring_manager': meta.get('hiring_manager_name'),
        'score': score,
        'reasoning': reasoning,
        'folder': folder,
        'company_identified': bool(meta.get('company')),
    }


async def main():
    parser = argparse.ArgumentParser(
        description='Generate a tailored CV and cover letter from a job URL.')
    parser.add_argument('url', help='LinkedIn job URL, or any employer job page')
    parser.add_argument('-i', '--instructions',
                        help='Extra instructions for the AI, e.g. "the company is Microsoft"')
    parser.add_argument('--headed', action='store_true',
                        help='Show the browser (use once to log in to LinkedIn)')
    parser.add_argument('--generate', action='store_true',
                        help='Also write the CV and cover letter now')
    args = parser.parse_args()

    result = await run_for_url(args.url, args.instructions, headed=args.headed,
                               generate=args.generate)
    if not result['ok']:
        print('\n' + result['error'])
        return 1

    if not result['company_identified']:
        print('  ! Could not identify the employer - documents say "Unknown".')
        print('    Re-run with  -i "the company is X"  to set it.')
    print(f"  {result['title']} at {result['company']} "
          f"({result.get('location') or 'location not stated'}, "
          f"{result.get('language') or 'language unknown'})")
    if result.get('score') is not None:
        print(f"  Scored {result['score']}/10 - on the To Do board.")
        if result.get('reasoning'):
            print(f"  {result['reasoning']}")
    else:
        print('  Not scored - on the To Do board anyway.')
    if result.get('folder'):
        print(f"\nDocuments are in: {result['folder']}")
        for f in sorted(os.listdir(result['folder'])):
            print(f'  {f}')
    return 0


if __name__ == '__main__':
    sys.exit(asyncio.run(main()))
