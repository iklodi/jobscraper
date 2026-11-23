"""Is this advert already on the board? Shared by every source of jobs.

The same advert often arrives from several places - LinkedIn, Adzuna, an
employer's own feed, a board that re-lists it - under slightly different
titles. Two titles are the same role when they match once gender markers,
workload and bracketed asides are removed; the company must match too, unless
one copy comes from a board that re-lists other employers' adverts.
"""
import os
import re

import db

# Boards that re-list other employers' adverts under their own name. Job-Room
# is the Swiss public employment service's portal; much of what it lists is
# also on Adzuna under the real employer, and what jobup.ch, jobs.ch and
# JobScout24 pass on to it keeps the board's name as the company.
RELISTERS = {'job room', 'jobup', 'jobup ch', 'jobs ch', 'jobscout24', 'jobscout24 ch'}

# Parts of a title that vary between copies of one advert: gender markers
# ("(m/w/d)", "all genders"), workload ("80 - 100 %") and anything in brackets.
TITLE_NOISE = re.compile(r'\([^)]*\)|\b[mwfdxa](?:\s*/\s*[mwfdxa])+\b|\ball genders\b'
                         r'|\d+\s*(?:[-–]\s*\d+\s*)?%', re.I)


def _norm(text):
    return re.sub(r'\W+', ' ', (text or '').lower()).strip()


def title_key(title):
    return _norm(TITLE_NOISE.sub(' ', title or ''))


# What differs between one employer's names on different boards: legal forms
# and the country of the local entity ("Example Switzerland", "Example AG",
# "Example"). The country is HOME_COUNTRY, in its own spellings (locales.py).
LEGAL_FORMS = ('ag', 'sa', 'gmbh', 'sarl', 's a r l', 's a', 'ltd', 'limited', 'inc', 'llc', 'plc',
               'se', 'nv', 'bv', 'spa', 'srl', 'co', 'kg', 'holding', 'group', 'groupe', 'gruppe',
               'international')
_noise = {}


def company_noise():
    import locales
    home = locales.home_country()
    if home not in _noise:
        words = LEGAL_FORMS + tuple(_norm(w) for w in locales.country_words(home))
        _noise[home] = re.compile(r'\b(?:' + '|'.join(re.escape(w) for w in words) + r')\b')
    return _noise[home]

def company_aliases():
    """One firm under two names, where a board shows one and LinkedIn the other.

    COMPANY_ALIASES in .env: "long name=short name" pairs, comma-separated.
    """
    pairs = {}
    for item in os.environ.get('COMPANY_ALIASES', '').split(','):
        if '=' in item:
            long, short = item.split('=', 1)
            pairs[_norm(long)] = _norm(short)
    return pairs


def company_key(company):
    """The employer, with legal forms and country names left out."""
    text = _norm(company).replace('&', ' ')
    text = re.sub(r'\s+', ' ', company_noise().sub(' ', text)).strip() or _norm(company)
    return company_aliases().get(text, text)


# A company named with its short form beside it: "Long Name (ABC)",
# "ABC (Long Name)", "ABC - Long Name", "ABC | Long Name".
NAME_PARTS = re.compile(r'\(([^)]*)\)|\s+[-–|]\s+')


def company_names(company):
    """The keys a company is known by: the whole name, and when it gives its
    short form beside it, each part on its own (at least 3 letters, so a
    stray bracket does not match everything)."""
    whole = company_key(company)
    names = {whole} if whole else set()
    parts = [p for p in NAME_PARTS.split(company or '') if p and p.strip()]
    if len(parts) > 1:
        names |= {k for k in map(company_key, parts) if len(k.replace(' ', '')) >= 3}
    return names


def same_company(a, b):
    """The same employer, however the two names are written: "International
    Example Federation (IEF)" is "IEF (International Example Federation)"
    and "IEF". Job-Room re-lists every employer's adverts."""
    ka, kb = company_key(a), company_key(b)
    if not ka:
        return False
    if ka == kb or ka in RELISTERS or kb in RELISTERS:
        return True
    return bool(company_names(a) & company_names(b))


def already_listed(title, company):
    """True when the same role is already in the database, from LinkedIn or an
    earlier search - the same advert is often on several boards. The company
    must match too, unless either copy comes from a board that re-lists."""
    return duplicate_of(title, company) is not None


def duplicate_of(title, company, exclude=None):
    """The id of a job already in the database that is the same advert, or None."""
    key = title_key(title)
    conn = db.get_connection()
    rows = conn.execute('SELECT job_id, title, company FROM jobs').fetchall()
    conn.close()
    for job_id, other_title, other_company in rows:
        if job_id != exclude and title_key(other_title) == key and same_company(company, other_company):
            return job_id
    return None


# Which copy of a duplicated advert to keep: the one furthest along.
KEEP_ORDER = ('offer', 'interviewing', 'declined', 'applied', 'ready_to_submit', 'easy_apply', 'approved',
              'generated', 'to_apply', 'failed', 'new', 'scored', 'rejected')
APPLIED = {'applied', 'interviewing', 'offer', 'declined'}
SWEEPABLE = {'new', 'to_apply', 'generated'}


def sweep(dry_run=False):
    """Retire the extra copies of adverts that arrived from several sources.

    In each group of copies the one furthest along is kept. Another copy is
    moved to Rejected, with a note naming the one kept, when it is still
    waiting (New, To Do), or when it is approved or ready but the advert has
    already been applied to through the copy kept. Any other copy that records
    a decision is left alone. Returns [(job_id, kept_id)] for every copy moved.
    """
    conn = db.get_connection()
    rows = conn.execute("SELECT job_id, title, company, status, created_at FROM jobs").fetchall()
    groups = {}
    for job_id, title, company, status, created in rows:
        key = (title_key(title), company_key(company))
        if all(key):
            groups.setdefault(key, []).append((job_id, status, str(created or '')))
    # A copy under a re-lister's name ("Jobup") belongs with the employer's
    # own copy of that title - when exactly one employer has it; with two,
    # there is no telling whose advert the board passed on.
    employers = {}
    for title, company in groups:
        if company not in RELISTERS:
            employers.setdefault(title, []).append(company)
    for title, company in [key for key in groups if key[1] in RELISTERS]:
        if len(employers.get(title, ())) == 1:
            groups[(title, employers[title][0])] += groups.pop((title, company))
    rank = {s: i for i, s in enumerate(KEEP_ORDER)}
    moved = []
    for copies in groups.values():
        if len(copies) < 2:
            continue
        copies.sort(key=lambda c: (rank.get(c[1], len(rank)), c[2]))
        kept, kept_status = copies[0][0], copies[0][1]
        for job_id, status, _ in copies[1:]:
            if status in SWEEPABLE or (status in db.PROTECTED_STATUSES and status not in APPLIED
                                       and kept_status in APPLIED):
                moved.append((job_id, kept, status))
    if not dry_run:
        import datetime
        now = datetime.datetime.now()
        for job_id, kept, status in moved:
            conn.execute("UPDATE jobs SET status = 'rejected' WHERE job_id = ?", (job_id,))
            conn.execute("INSERT INTO job_history (job_id, event_type, old_status, new_status, note, created_at) "
                         "VALUES (?, 'status_change', ?, 'rejected', ?, ?)",
                         (job_id, status, f'Duplicate of #{kept}', now))
        conn.commit()
    conn.close()
    return [(job_id, kept) for job_id, kept, _ in moved]


# One client's mandate offered through several agencies: the same title in
# the same place, each copy posted by a recruiter. Short titles ("Project
# Manager") are too common to go on, and a mandate re-advertised months later
# is another one.
MANDATE_MIN_WORDS = 3
MANDATE_DAYS = 30
MANDATE_NOTE = 'Same mandate via another recruiter: #{kept}'


def place_key(location):
    """The town of a location: "Bern (BE)", "Bern, Switzerland" and "Bern"."""
    return _norm(re.split(r'[,(/|]', location or '')[0])


def _day(created):
    import datetime
    try:
        return datetime.date.fromisoformat(str(created)[:10])
    except ValueError:
        return None


def sweep_recruiters(dry_run=False):
    """Retire the extra copies of a mandate that several recruiters advertise.

    Applying to one client through two agencies usually costs both
    submissions, so only one copy stays: the one furthest along, then the
    best scored. The rest move to Rejected under the rule sweep() uses, with
    a note naming the copy kept. Only jobs the scorer flagged as posted by a
    recruiter count, so this runs after scoring. Returns [(job_id, kept_id)].
    """
    conn = db.get_connection()
    rows = conn.execute("SELECT job_id, title, company, location, status, score, created_at FROM jobs "
                        "WHERE is_recruiter = 1").fetchall()
    groups = {}
    for job_id, title, company, location, status, score, created in rows:
        key = (title_key(title), place_key(location))
        if all(key) and len(key[0].split()) >= MANDATE_MIN_WORDS and _day(created):
            groups.setdefault(key, []).append((job_id, company, status, score or 0, _day(created)))
    rank = {s: i for i, s in enumerate(KEEP_ORDER)}
    moved = []
    for copies in groups.values():
        copies.sort(key=lambda c: (rank.get(c[2], len(rank)), -c[3], c[4]))
        kept_id, kept_company, kept_status, _, kept_day = copies[0]
        for job_id, company, status, _, day in copies[1:]:
            if same_company(company, kept_company) or abs((day - kept_day).days) > MANDATE_DAYS:
                continue
            if status in SWEEPABLE or (status in db.PROTECTED_STATUSES and status not in APPLIED
                                       and kept_status in APPLIED):
                moved.append((job_id, kept_id, status))
    if not dry_run:
        import datetime
        now = datetime.datetime.now()
        for job_id, kept, status in moved:
            conn.execute("UPDATE jobs SET status = 'rejected' WHERE job_id = ?", (job_id,))
            conn.execute("INSERT INTO job_history (job_id, event_type, old_status, new_status, note, created_at) "
                         "VALUES (?, 'status_change', ?, 'rejected', ?, ?)",
                         (job_id, status, MANDATE_NOTE.format(kept=kept), now))
        conn.commit()
    conn.close()
    return [(job_id, kept) for job_id, kept, _ in moved]
