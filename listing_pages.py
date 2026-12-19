"""Employers' job-listing pages, watched nightly.

The candidate lists careers pages to watch in CVS_DIR/listing_pages.txt, one
per line, with whatever filters the site's own address carries
(https://careers.example.com/jobs/switzerland). Each night every page is read
in a fresh browser, its job links are found, its titles are matched against
the search keywords, and the matches are queued like collected links
(link_queue): read, scored and filed on To Do or Discarded, with the
employer's page as the place to apply.

    https://careers.example.com/en/jobs/switzerland
    https://jobs.example.org/search?location=Geneva | Example Org
    https://careers.example.net/openings | Example Net | all

A line may name the company after a "|" (else the site's own name is used)
and end with "all" to queue every job, not only titles matching a keyword.

What is found on a page, in this order:
* Job links: the largest group of same-shaped links that look like postings
  (/job/..., /vacancy/..., /stellen/...), or the page's schema.org
  JobPosting data; if neither, the model picks them from the page's links.
* The next page: a rel="next" link, a "Next" control, or a page number in
  the address (page=, p=, start=...), followed up to LISTING_MAX_PAGES.
* A search box: a GET form's text field or a q= / query= / keyword= in the
  address. When the listing is longer than LISTING_MAX_PAGES, the keywords
  are searched there instead, one page each, up to LISTING_MAX_SEARCHES.

Every address is checked against the site's robots.txt first, and one it
disallows is not fetched - a site that closes its paging or search to
programs (many do: "Disallow: /*?page*") is read as far as it allows, and
the nightly summary says so. No disguise, no retries in a loop, pages 5-10 s
apart. Where a site keeps most of its jobs closed, its own job alerts
(employer_alerts.py) are the way in.

Settings (.env): LISTING_MAX_PAGES (default 5), LISTING_MAX_SEARCHES (8).
"""

import asyncio
import os
import random
import re
import sys
import urllib.parse
import urllib.robotparser

import requests

import db
import employer_alerts
from ats_feeds import USER_AGENT, title_matches

CVS_DIR = os.environ.get('CVS_DIR', './cvs')
WATCH_FILE = 'listing_pages.txt'
SOURCE = 'listing page'
PAUSE = (5.0, 10.0)
JOBISH = re.compile(r'(^|[/_.-])(jobs?|vacanc\w*|positions?|openings?|offres?|offers?|stellen\w*|career\w*|'
                    r'karriere|emplois?|postes?|requisitions?|req|annonces?|opportunit\w*|posting)([/_.-]|$)', re.I)
NEXT_WORDS = re.compile(r'^\s*(next|next page|suivant|page suivante|weiter|nächste( seite)?|siguiente|'
                        r'successivo|volgende|[›»>]|→)\s*$', re.I)
PAGE_PARAMS = ('page', 'p', 'pg', 'pagenumber', 'page_number', 'pageno', 'currentpage')
OFFSET_PARAMS = ('start', 'offset', 'from', 'startrow', 'skip')
SEARCH_PARAMS = ('q', 'query', 'keyword', 'keywords', 'search', 'k', 'term', 'text', 'searchterm', 'kw')


# --- the watch list ---------------------------------------------------------

def watch_path():
    """CVS_DIR/listing_pages.txt, or LISTING_PAGES_FILE when set (tests)."""
    return os.environ.get('LISTING_PAGES_FILE') or os.path.join(os.environ.get('CVS_DIR', CVS_DIR), WATCH_FILE)


def load_watch_list(path=None):
    """[{'url', 'company', 'all'}] from listing_pages.txt; [] if absent."""
    try:
        lines = open(path or watch_path(), encoding='utf-8').read().splitlines()
    except FileNotFoundError:
        return []
    pages = []
    for line in lines:
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        parts = [p.strip() for p in line.split('|')]
        if not parts[0].startswith(('http://', 'https://')):
            continue
        rest = parts[1:]
        everything = bool(rest) and rest[-1].lower() == 'all'
        if everything:
            rest = rest[:-1]
        pages.append({'url': parts[0], 'company': rest[0] if rest else '', 'all': everything})
    return pages


def configured():
    return bool(load_watch_list())


# --- robots.txt -------------------------------------------------------------

class Robots:
    """robots.txt per site, fetched once a run. A site without one allows
    everything; one that cannot be read (a 5xx, a timeout) allows nothing."""

    def __init__(self, get=None):
        self.get = get or (lambda url: requests.get(url, headers={'User-Agent': USER_AGENT}, timeout=20))
        self.sites = {}

    def allowed(self, url):
        parts = urllib.parse.urlsplit(url)
        root = f'{parts.scheme}://{parts.netloc}'
        if root not in self.sites:
            parser = urllib.robotparser.RobotFileParser()
            try:
                res = self.get(root + '/robots.txt')
                if res.status_code >= 500:
                    parser.disallow_all = True
                elif res.status_code >= 400:
                    parser.allow_all = True
                else:
                    parser.parse(res.text.splitlines())
            except Exception:
                parser.disallow_all = True
            self.sites[root] = parser
        return self.sites[root].can_fetch(USER_AGENT, url)


# --- what a page offers -----------------------------------------------------

def _template(path):
    """A link's shape: its path with the last segment and any number-bearing
    segment wildcarded ("/en/vacancy/x-123" -> "/en/vacancy/*")."""
    segments = [s for s in path.split('/') if s]
    if not segments:
        return '/'
    shaped = ['*' if re.search(r'\d', s) else s for s in segments[:-1]] + ['*']
    # "/job/Geneva-Business-Analyst/1234567/": the title slug before a
    # numeric id varies by posting too.
    if len(segments) >= 2 and segments[-1].isdigit():
        shaped[-2] = '*'
    return '/' + '/'.join(shaped)


def job_links(page_url, anchors):
    """The anchors that are job postings: [{'url', 'title'}], or [] when no
    group of links looks like postings. `anchors`: [{'href', 'text'}]."""
    base = urllib.parse.urlsplit(page_url)
    # Links shaped like the listing itself (/jobs/switzerland -> /jobs/spain,
    # /jobs/business-analyst) are its other filters, not postings.
    own_shape = _template(base.path)
    groups = {}
    for a in anchors:
        url = urllib.parse.urljoin(page_url, a.get('href') or '')
        parts = urllib.parse.urlsplit(url)
        text = ' '.join((a.get('text') or '').split())
        if parts.scheme not in ('http', 'https') or not text or len(text) < 4 or len(text) > 160:
            continue
        if parts.path.rstrip('/') == base.path.rstrip('/'):
            continue                      # the listing itself, or its other pages
        key = (parts.netloc, _template(parts.path))
        groups.setdefault(key, {})
        bare = urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ''))
        groups[key].setdefault(bare, text)
    best, best_score = None, 0
    for (host, template), members in groups.items():
        if len(members) < 2 or (host == base.netloc and template == own_shape):
            continue
        last = [urllib.parse.urlsplit(u).path.rstrip('/').rsplit('/', 1)[-1] for u in members]
        jobish = bool(JOBISH.search(template))
        sluggy = sum(bool(re.search(r'[-_]', x)) for x in last) / len(members)
        # A posting's address usually carries its id: digits, or a long token.
        with_id = sum(bool(re.search(r'\d|[a-z0-9]{12,}', x, re.I)) for x in last) / len(members)
        if not jobish and sluggy < 0.8:
            continue
        score = len(members) * (2 if jobish else 1) * (1 + 2 * with_id)
        if score > best_score:
            best, best_score = members, score
    return [{'url': url, 'title': title} for url, title in (best or {}).items()]


def next_page(page_url, anchors, rel_next=None, found=0):
    """The address of the next page of results, or None."""
    if rel_next:
        return urllib.parse.urljoin(page_url, rel_next)
    for a in anchors:
        label = ' '.join(((a.get('text') or '') + ' ' + (a.get('label') or '')).split())
        if a.get('href') and NEXT_WORDS.match(label or ''):
            url = urllib.parse.urljoin(page_url, a['href'])
            if url.split('#')[0] != page_url.split('#')[0]:
                return url
    parts = urllib.parse.urlsplit(page_url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    for i, (name, value) in enumerate(query):
        if value.isdigit() and name.lower() in PAGE_PARAMS + OFFSET_PARAMS:
            step = 1 if name.lower() in PAGE_PARAMS else max(found, 1)
            query[i] = (name, str(int(value) + step))
            return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))
    # A numbered link one past this page ("?page=2" from a page with none).
    for a in anchors:
        url = urllib.parse.urljoin(page_url, a.get('href') or '')
        other = urllib.parse.urlsplit(url)
        if other.path == parts.path and (a.get('text') or '').strip() == '2':
            return url
    return None


def search_url(page_url, forms):
    """A template for searching the site ("...?q={keyword}"), or None: a GET
    form's text field, or a search parameter already in the address."""
    parts = urllib.parse.urlsplit(page_url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    for i, (name, _) in enumerate(query):
        if name.lower() in SEARCH_PARAMS:
            query[i] = (name, '{keyword}')
            return urllib.parse.unquote(urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query))))
    for form in forms or []:
        if (form.get('method') or 'get').lower() != 'get':
            continue
        names = [f for f in form.get('fields', []) if f.lower() in SEARCH_PARAMS] or \
                [f for f in form.get('text_fields', [])][:1]
        if names:
            action = urllib.parse.urljoin(page_url, form.get('action') or page_url)
            sep = '&' if '?' in action else '?'
            return f'{action}{sep}{names[0]}={{keyword}}'
    return None


READ_PAGE = '''() => {
  const anchors = [...document.querySelectorAll('a[href]')].map(a => ({
      href: a.getAttribute('href'), text: (a.innerText || a.textContent || '').trim().slice(0, 200),
      label: a.getAttribute('aria-label') || a.getAttribute('title') || ''}));
  const next = document.querySelector('link[rel="next"], a[rel="next"]');
  const forms = [...document.querySelectorAll('form')].map(f => ({
      method: f.getAttribute('method') || 'get', action: f.getAttribute('action') || '',
      fields: [...f.querySelectorAll('input[name]')].map(i => i.name),
      text_fields: [...f.querySelectorAll('input[type=search][name], input[type=text][name], input:not([type])[name]')].map(i => i.name)}));
  const site = (document.querySelector('meta[property="og:site_name"]') || {}).content || '';
  const ld = [...document.querySelectorAll('script[type="application/ld+json"]')].map(s => s.textContent);
  const embedded = [...document.querySelectorAll('script[type="application/json"], script#__NEXT_DATA__, script#__NUXT_DATA__')]
      .map(s => s.textContent).filter(t => t && t.length < 5000000);
  return {anchors, next: next ? next.getAttribute('href') : null, forms, site, ld, embedded};
}'''


def ld_postings(page_url, blocks):
    """[{'url', 'title', 'location'}] from schema.org JobPosting data."""
    import json
    out = []

    def walk(item):
        if isinstance(item, list):
            for x in item:
                walk(x)
        elif isinstance(item, dict):
            kind = item.get('@type')
            if kind == 'JobPosting' or (isinstance(kind, list) and 'JobPosting' in kind):
                url = item.get('url') or item.get('sameAs')
                if url and item.get('title'):
                    place = item.get('jobLocation') or {}
                    place = place[0] if isinstance(place, list) and place else place
                    address = (place.get('address') or {}) if isinstance(place, dict) else {}
                    city = address.get('addressLocality', '') if isinstance(address, dict) else ''
                    out.append({'url': urllib.parse.urljoin(page_url, url), 'title': item['title'],
                                'location': city})
            for value in item.values():
                if isinstance(value, (list, dict)):
                    walk(value)
    for block in blocks or []:
        try:
            walk(json.loads(block))
        except ValueError:
            continue
    return out


TITLE_KEYS = ('title', 'name', 'jobtitle', 'job_title', 'position', 'positiontitle', 'label')
URL_KEYS = ('url', 'href', 'link', 'path', 'permalink', 'joburl', 'job_url', 'detailurl', 'applyurl', 'slug')


def embedded_links(blocks):
    """[{'href', 'text'}] from the JSON a page embeds for its scripts
    (__NEXT_DATA__ and the like): every object with a title and, among its
    strings, an address. job_links then picks the postings among them, as
    among the page's links - for sites that draw their list with scripts."""
    import json
    out = []

    def strings(item, depth=0):
        if depth > 3:
            return
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            for v in item.values():
                yield from strings(v, depth + 1)
        elif isinstance(item, list):
            for v in item[:20]:
                yield from strings(v, depth + 1)

    def walk(item):
        if isinstance(item, list):
            for x in item:
                walk(x)
        elif isinstance(item, dict):
            lowered = {k.lower(): v for k, v in item.items() if isinstance(k, str)}
            title = next((lowered[k] for k in TITLE_KEYS if isinstance(lowered.get(k), str)), None)
            if title and 3 < len(title) < 160:
                address = next((lowered[k] for k in URL_KEYS if isinstance(lowered.get(k), str)
                                and lowered[k].startswith(('/', 'http'))), None) or \
                    next((x for x in strings(item) if x.startswith(('/', 'http')) and JOBISH.search(x)
                          and ' ' not in x and len(x) < 400), None)
                if address:
                    out.append({'href': address, 'text': title})
            for value in item.values():
                if isinstance(value, (list, dict)):
                    walk(value)
    for block in blocks or []:
        try:
            walk(json.loads(block))
        except ValueError:
            continue
    return out


def ask_model_for_jobs(page_url, anchors):
    """When no group of links looks like postings: the model picks them."""
    import llm
    listed = [a for a in anchors if (a.get('text') or '').strip()][:200]
    if not listed:
        return []
    lines = '\n'.join(f'{i}: {a["text"][:100]} -> {a["href"][:150]}' for i, a in enumerate(listed))
    prompt = ('These are the links on an employer\'s job-listing page (' + page_url + '). Which are links to '
              'individual job postings? Ignore navigation, filters, pages, social and legal links.\n\n'
              + lines + '\n\nAnswer with the numbers of the posting links.')
    schema = {'type': 'object', 'properties': {'postings': {'type': 'array', 'items': {'type': 'integer'}}},
              'required': ['postings']}
    answer = llm.chat_json(prompt, schema, task='scoring') or {}
    picked = [listed[i] for i in answer.get('postings', []) if isinstance(i, int) and 0 <= i < len(listed)]
    return [{'url': urllib.parse.urljoin(page_url, a['href']), 'title': ' '.join(a['text'].split())}
            for a in picked]


# --- one site ---------------------------------------------------------------

def numbered(url, number):
    """`url` with page=<number> (or its own page parameter set to it)."""
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    names = [k for k, _ in query if k.lower() in PAGE_PARAMS]
    name = names[0] if names else 'page'
    query = [(k, v) for k, v in query if k != name] + [(name, str(number))]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def first_page(url):
    """The listing's first page: a page number of 1 (or an offset of 0) in the
    address dropped - it is the same page as the plain address, which is
    also the one sites leave open to programs when they close paging."""
    parts = urllib.parse.urlsplit(url)
    query = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
             if not ((k.lower() in PAGE_PARAMS and v == '1') or (k.lower() in OFFSET_PARAMS and v == '0'))]
    return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))


def _is_place(text):
    import locales
    try:
        return bool(locales.country_of(text))
    except Exception:
        return False


def company_for(entry, site_name):
    if entry.get('company'):
        return entry['company']
    if site_name:
        # "Offres d'emploi pour X", "Careers at X", "X Jobs", "Place - X Jobs".
        name = re.sub(r'^.*?\b(?:offres d.emploi|emplois?|jobs?|careers?|stellen(?:angebote)?|karriere)\s+'
                      r'(?:pour|chez|at|bei|with|von)\s+', '', site_name, flags=re.I)
        name = re.sub(r'\s*[|\-–]?\s*\b(careers?|jobs?|karriere|emplois?)\b.*$', '', name, flags=re.I).strip()
        head, sep, tail = name.partition(' - ')
        if sep and tail and _is_place(head):
            name = tail.strip()
        if name:
            return name
    host = urllib.parse.urlsplit(entry['url']).hostname or ''
    labels = [l for l in host.split('.') if l not in ('www', 'careers', 'career', 'jobs', 'karriere', 'emplois')]
    return (labels[-2] if len(labels) >= 2 else labels[0]).capitalize() if labels else host


MORE_BUTTON = re.compile(r'^(next|next page|suivant|page suivante|weiter|nächste( seite)?|siguiente|'
                         r'successivo|volgende|[›»>]|→|(show|load|see|view) more( (jobs|results))?|more (jobs|results)|'
                         r'plus d.offres|voir plus|afficher plus|(résultats|resultats) (de recherche )?supplémentaires|'
                         r'mehr( (anzeigen|laden|jobs|stellen|ergebnisse))?|weitere (stellen|jobs|ergebnisse)|ver más|'
                         r'mostra (altro|di più))$', re.I)

CLICK_MORE = '''(pattern) => {
  const re = new RegExp(pattern, 'i');
  const button = [...document.querySelectorAll('button, [role=button], a:not([href]), a[href="#"]')].find(b =>
      re.test(((b.getAttribute('aria-label') || b.innerText || b.textContent || '') + '').trim().replace(/\\s+/g, ' '))
      && !b.disabled && b.getAttribute('aria-disabled') !== 'true' && b.offsetParent !== null);
  if (!button) return false;
  button.scrollIntoView(); button.click(); return true;
}'''


def _closed_note(url, what):
    parts = urllib.parse.urlsplit(url)
    names = sorted({k for k, _ in urllib.parse.parse_qsl(parts.query)})[:3]
    return f'robots.txt closes {what} to programs ({parts.path}{"?" + "&".join(names) + "=..." if names else ""})'


def _same_site(address, listing):
    """Whether `address` is on the listing's own site (its host or a
    subdomain of the same registered name, roughly: the last two labels)."""
    tail = lambda u: '.'.join((urllib.parse.urlsplit(u).hostname or '').lower().split('.')[-2:])
    return bool(tail(address)) and tail(address) == tail(listing)


async def read_site(context, entry, keywords, robots, max_pages, max_searches, pause=PAUSE, ask=None):
    """Read one watched page and as many of its next pages as robots.txt
    allows: by next-page address, or by pressing the page's own Next or
    "more results" button, whose requests are checked like any address.
    Returns (company, jobs, notes, jobs listed, pages read)."""
    notes, found, blocked, shapes = [], {}, [], set()
    url, pages, company, search = first_page(entry['url']), 0, entry.get('company') or '', None
    ask = ask or ask_model_for_jobs

    async def guard(route):
        request = route.request
        if request.resource_type in ('document', 'xhr', 'fetch') and \
                not await asyncio.to_thread(robots.allowed, request.url):
            # Only the site's own closed addresses end the paging: an advert
            # network's refused request says nothing about the listing.
            if _same_site(request.url, url):
                blocked.append(request.url)
            await route.abort()
        else:
            await route.continue_()

    async def settle(page):
        try:
            await page.wait_for_load_state('networkidle', timeout=15000)
        except Exception:
            pass

    def take(address, data):
        jobs = ld_postings(address, data.get('ld')) or \
            job_links(address, data['anchors'] + embedded_links(data.get('embedded')))
        # Postings keep the shape the first page gave them: a page past the
        # last result lists only the site's other links (its categories).
        shape = lambda u: (urllib.parse.urlsplit(u).netloc, _template(urllib.parse.urlsplit(u).path))
        if jobs and not shapes:
            shapes.update(shape(j['url']) for j in jobs)
        new = [j for j in jobs if j['url'] not in found and shape(j['url']) in shapes]
        for job in new:
            found[job['url']] = job
        return new

    if not robots.allowed(url):
        notes.append(_closed_note(url, 'the page'))
        return company or company_for(entry, None), [], notes, 0, 0
    page = await context.new_page()
    await page.route('**/*', guard)
    try:
        try:
            response = await page.goto(url, wait_until='domcontentloaded', timeout=45000)
        except Exception as e:
            notes.append(f'could not load {url} ({type(e).__name__})')
            return company or company_for(entry, None), [], notes, 0, 0
        if response and response.status >= 400:
            notes.append(f'{url} answered HTTP {response.status}')
            return company or company_for(entry, None), [], notes, 0, 0
        # What the page arrives with, before its scripts run: a site whose
        # scripts fetch from an address closed to programs still lists the
        # jobs its HTML carries.
        try:
            take(url, await page.evaluate(READ_PAGE))
        except Exception:
            pass
        await settle(page)
        data = await page.evaluate(READ_PAGE)
        pages = 1
        company = company or company_for(entry, data.get('site') or await page.title())
        search = search_url(url, data.get('forms'))
        if not take(url, data) and not found:
            for job in ask(url, data['anchors']):
                found.setdefault(job['url'], job)
        while pages < max_pages:
            address = next_page(page.url, data['anchors'], data.get('next'), found=len(found))
            before = len(blocked)
            await asyncio.sleep(random.uniform(*pause))
            if address and address.split('#')[0] != page.url.split('#')[0]:
                if not robots.allowed(address):
                    notes.append(_closed_note(address, f'page {pages + 1}') + '; read as far as it allows')
                    break
                try:
                    await page.goto(address, wait_until='domcontentloaded', timeout=45000)
                except Exception:
                    break
            elif not await page.evaluate(CLICK_MORE, MORE_BUTTON.pattern):
                break                     # no next page, no button: all read
            else:
                await page.wait_for_timeout(1500)   # the button's request starts after the click
            await settle(page)
            if len(blocked) > before:
                notes.append(_closed_note(blocked[before], f'page {pages + 1}') + '; read as far as it allows')
                break
            data = await page.evaluate(READ_PAGE)
            if not take(page.url, data):
                break
            pages += 1
        else:
            notes.append(f'stopped after {max_pages} pages (LISTING_MAX_PAGES)')
            if search:
                notes.append('searched the keywords instead')
                for keyword in keywords[:max_searches]:
                    address = search.replace('{keyword}', urllib.parse.quote(keyword))
                    if not robots.allowed(address):
                        notes.append(_closed_note(address, 'the site search'))
                        break
                    await asyncio.sleep(random.uniform(*pause))
                    try:
                        await page.goto(address, wait_until='domcontentloaded', timeout=45000)
                        await settle(page)
                        take(address, await page.evaluate(READ_PAGE))
                    except Exception:
                        continue
    finally:
        await page.close()
    jobs = list(found.values())
    if not entry.get('all'):
        jobs = [j for j in jobs if title_matches(j['title'], keywords)]
    allowed = [j for j in jobs if robots.allowed(j['url'])]
    if len(allowed) < len(jobs):
        notes.append(f'{len(jobs) - len(allowed)} posting(s) closed by robots.txt, not queued')
    for job in allowed:
        job.setdefault('location', '')
    return company, allowed, notes, len(found), pages


async def ingest(entries=None, keywords=None, robots=None, pause=PAUSE, ask=None):
    """Read every watched page; queue matching jobs. Returns (stats, notes):
    {company: jobs added}, and summary lines."""
    from playwright.async_api import async_playwright
    db.init_db()
    entries = load_watch_list() if entries is None else entries
    if keywords is None:
        import scraper
        keywords = [k for k, _ in scraper.get_search_criteria()[0]]
    robots = robots or Robots()
    max_pages = int(os.environ.get('LISTING_MAX_PAGES', '5'))
    max_searches = int(os.environ.get('LISTING_MAX_SEARCHES', '8'))
    stats, lines = {}, []
    if not entries:
        return stats, lines
    async with async_playwright() as p:
        # A fresh browser, never the LinkedIn profile: these are employers' sites.
        browser = await p.chromium.launch(headless=True)
        context = await browser.new_context(user_agent=USER_AGENT, locale='en-US',
                                            viewport={'width': 1440, 'height': 900})
        try:
            for index, entry in enumerate(entries):
                if index:
                    await asyncio.sleep(random.uniform(*pause))
                company, jobs, notes, listed, pages = await read_site(
                    context, entry, keywords, robots, max_pages, max_searches, pause, ask)
                added = employer_alerts.store(company, jobs, 'listing page',
                                              source=f'{SOURCE}: {company}') if jobs else 0
                stats[company] = stats.get(company, 0) + added
                line = (f'{company}: {pages} page(s), {listed} job(s) listed, {len(jobs)} '
                        f'{"queued" if entry.get("all") else "matching a keyword"}, {added} new')
                if notes:
                    line += ' - ' + '; '.join(notes)
                print('  ' + line)
                lines.append(line)
        finally:
            await browser.close()
    return stats, lines


if __name__ == '__main__':
    from dotenv import load_dotenv
    load_dotenv(override=True)
    if len(sys.argv) > 2 and sys.argv[1] == 'add':
        path = watch_path()
        with open(path, 'a', encoding='utf-8') as f:
            for url in sys.argv[2:]:
                f.write(url.strip() + '\n')
        print(f'Added {len(sys.argv) - 2} page(s) to {path}.')
    elif not configured():
        raise SystemExit(f'No pages to watch: add them to {watch_path()}, one address per line.')
    else:
        print(asyncio.run(ingest()))
