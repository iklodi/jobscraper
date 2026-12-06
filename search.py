"""Search across the whole board: free text, field prefixes and filters.

Text is compared folded: case, accents and ligatures are ignored ("Nestle"
finds "Nestlé", "Geneve" finds "Genève", "strasse" finds "Straße"), and a
German umlaut spelt out ("Zuerich") finds the plain letter too. A place
matches its other languages' names (`PLACES`: Geneva = Genève = Genf =
Ginevra), and a company its `COMPANY_ALIASES`. A word of five letters or more
that is spelt slightly differently in a title, company or place ("Nestle" ~
"Nestlè", "Lausane" ~ "Lausanne") matches too, and the answer says so.

Query language (`parse`):
    nestle geneva              both words, anywhere (AND)
    "solution architect"       the phrase
    architect OR consultant    either
    -recruiter                 not this
    company:elca  title:"product owner"  place:vaud  text:sap  notes:interview
A word matches at the start of a word in the text ("analyst" finds
"analysts", not "catalyst"), so short words like "AI" do not match "email".

Fields searched: title, company, place (location, country, region), the
advert (description and the search excerpt), the scoring reasoning, notes
(the job's notes and its history), and the rest (track, source, hiring
manager, salary estimate, work arrangement, language, id).

The folded text of every job is cached and rebuilt when the database changes.
"""

import datetime
import html
import os
import re
import threading

import db
from folding import fold
from notifier import column_of, source_of      # shared with the summary

# Field -> columns; the order is the order snippets are taken from.
FIELDS = {
    'title': ('title',),
    'company': ('company',),
    'place': ('location', 'country', 'region'),
    'advert': ('description', 'snippet'),
    'reasoning': ('reasoning',),
    'notes': ('application_notes',),      # plus the history's notes
    'other': ('track', 'source', 'hiring_manager_name', 'estimated_salary', 'work_arrangement',
              'jd_language', 'job_id'),
}
FIELD_NAMES = {          # what a prefix in the query may say
    'title': 'title', 'role': 'title',
    'company': 'company', 'employer': 'company', 'firm': 'company',
    'place': 'place', 'location': 'place', 'where': 'place', 'city': 'place', 'loc': 'place',
    'text': 'advert', 'advert': 'advert', 'description': 'advert', 'desc': 'advert', 'jd': 'advert',
    'reason': 'reasoning', 'reasoning': 'reasoning', 'why': 'reasoning',
    'notes': 'notes', 'note': 'notes', 'history': 'notes',
    'track': 'other', 'source': 'other', 'id': 'other',
}
LABELS = {'title': 'title', 'company': 'company', 'place': 'place', 'advert': 'advert',
          'reasoning': 'scoring reasoning', 'notes': 'notes', 'other': 'details'}
# Spelling differences are looked for in these (short) fields only.
FUZZY_FIELDS = ('title', 'company', 'place')
SNIPPETS = 400          # results given a snippet; the rest show their card only

# A place under its names in other languages. Folded, without accents.
PLACES = [
    ('switzerland', 'schweiz', 'suisse', 'svizzera', 'swiss'),
    ('geneva', 'geneve', 'genf', 'ginevra'),
    ('zurich', 'zuerich', 'zurigo'),
    ('basel', 'bale', 'basilea', 'basle'),
    ('bern', 'berne', 'berna'),
    ('lausanne', 'losanna'),
    ('lucerne', 'luzern', 'lucerna'),
    ('fribourg', 'freiburg', 'friburgo'),
    ('neuchatel', 'neuenburg'),
    ('biel', 'bienne'),
    ('sion', 'sitten'),
    ('solothurn', 'soleure', 'soletta'),
    ('st. gallen', 'st gallen', 'sankt gallen', 'saint-gall', 'st-gall', 'san gallo'),
    ('chur', 'coire', 'coira'),
    ('schaffhausen', 'schaffhouse', 'sciaffusa'),
    ('bellinzona', 'bellinzone'),
    ('zug', 'zoug', 'zugo'),
    ('schwyz', 'schwytz', 'svitto'),
    ('glarus', 'glaris', 'glarona'),
    ('valais', 'wallis', 'vallese'),
    ('vaud', 'waadt'),
    ('ticino', 'tessin'),
    ('graubunden', 'grisons', 'grigioni'),
    ('aargau', 'argovie', 'argovia'),
    ('thurgau', 'thurgovie', 'turgovia'),
    ('nidwalden', 'nidwald'),
    ('obwalden', 'obwald'),
    ('romandie', 'suisse romande', 'westschweiz', 'romandy'),
    ('germany', 'deutschland', 'allemagne', 'germania'),
    ('austria', 'osterreich', 'autriche'),
    ('france', 'frankreich', 'francia'),
    ('italy', 'italia', 'italien', 'italie'),
    ('netherlands', 'nederland', 'holland', 'pays-bas', 'niederlande'),
    ('belgium', 'belgique', 'belgie', 'belgien'),
    ('luxembourg', 'luxemburg'),
    ('united kingdom', 'uk', 'great britain', 'royaume-uni', 'grossbritannien'),
    ('spain', 'espana', 'espagne', 'spanien'),
    ('munich', 'munchen', 'muenchen', 'monaco di baviera'),
    ('vienna', 'wien', 'vienne'),
    ('milan', 'milano', 'mailand'),
    ('turin', 'torino'),
    ('rome', 'roma', 'rom'),
    ('brussels', 'bruxelles', 'brussel'),
    ('cologne', 'koln', 'koeln'),
    ('the hague', 'den haag', 'la haye'),
    ('antwerp', 'antwerpen', 'anvers'),
    ('lisbon', 'lisboa', 'lissabon'),
    ('copenhagen', 'kobenhavn', 'kopenhagen'),
    ('prague', 'praha', 'prag'),
    ('warsaw', 'warszawa', 'warschau'),
    ('strasbourg', 'strassburg'),
    ('florence', 'firenze', 'florenz'),
    ('venice', 'venezia', 'venedig'),
    ('naples', 'napoli', 'neapel'),
    ('frankfurt', 'francfort'),
]

# Board columns, as the dashboard groups statuses.
COLUMNS = ('new', 'to_apply', 'approved', 'applied', 'interviewing', 'declined', 'failed', 'rejected')
SOURCES = ('linkedin', 'alert', 'adzuna', 'jobroom', 'feed', 'employer_alert', 'watched', 'added')

def _umlauts(term):
    """"zuerich" -> "zurich": an umlaut spelt out finds the plain letter."""
    return re.sub(r'([aou])e', r'\1', term)


# --- the query ---------------------------------------------------------------

TOKEN = re.compile(r'(-?)(?:(\w+):)?(?:"([^"]*)"|(\S+))')


def parse(query):
    """[[term, ...], ...]: every group must match (AND), any term in a group
    (OR). A term is {'text', 'field', 'negate', 'phrase'}."""
    groups, pending_or = [], False
    for m in TOKEN.finditer(query or ''):
        negate, prefix, quoted, word = m.group(1) == '-', m.group(2), m.group(3), m.group(4)
        if quoted is None and word == 'OR' and not prefix:
            pending_or = bool(groups)
            continue
        field = FIELD_NAMES.get((prefix or '').lower())
        text = quoted if quoted is not None else word
        if prefix and not field:               # "http://..." or an unknown prefix: plain text
            text = f'{prefix}:{text}'
        text = fold(text).strip()
        if not text:
            continue
        term = {'text': text, 'field': field, 'negate': negate, 'phrase': quoted is not None}
        if pending_or and not negate and not groups[-1][0]['negate']:
            groups[-1].append(term)
        else:
            groups.append([term])
        pending_or = False
    return groups


# --- the index ---------------------------------------------------------------

_cache = {'key': None, 'jobs': None, 'vocab': None}
_lock = threading.Lock()


def _db_key():
    key = []
    for suffix in ('', '-wal'):
        try:
            st = os.stat(db.DB_FILE + suffix)
            key.append((st.st_mtime_ns, st.st_size))
        except OSError:
            key.append(None)
    return (db.DB_FILE, tuple(key))


def _index():
    """{job_id: {'row': dict, 'text': {field: folded}}} and the vocabulary of
    the short fields, rebuilt when the database file changes."""
    with _lock:
        key = _db_key()
        if _cache['key'] == key:
            return _cache['jobs'], _cache['vocab']
        conn = db.get_connection()
        conn.row_factory = __import__('sqlite3').Row
        columns = sorted({c for cols in FIELDS.values() for c in cols} | {
            'status', 'score', 'created_at', 'salary_annual', 'is_recruiter'})
        rows = conn.execute(f'SELECT {", ".join(columns)} FROM jobs').fetchall()
        notes, changed = {}, {}
        for job_id, note, at in conn.execute('SELECT job_id, note, created_at FROM job_history'):
            if note:
                notes.setdefault(job_id, []).append(note)
            if at and at > changed.get(job_id, ''):
                changed[job_id] = at
        conn.close()
        jobs, vocab = {}, set()
        for r in rows:
            row = dict(r)
            # The last time anything happened to it: Discarded shows a job
            # for REJECTED_BOARD_DAYS from then, as the board does.
            row['_changed'] = max(changed.get(row['job_id'], ''), row['created_at'] or '')
            text = {}
            for field, cols in FIELDS.items():
                parts = [str(row[c]) for c in cols if row.get(c) not in (None, '')]
                if field == 'notes':
                    row['_history'] = '\n'.join(notes.get(row['job_id'], []))
                    parts.append(row['_history'])
                text[field] = fold('\n'.join(parts))
            for field in FUZZY_FIELDS:
                vocab.update(w for w in re.findall(r'\w{4,}', text[field]))
            jobs[row['job_id']] = {'row': row, 'text': text}
        _cache.update(key=key, jobs=jobs, vocab=vocab)
        return jobs, vocab


def warm():
    """Build the index ahead of the first search; never raises."""
    try:
        _index()
    except Exception as e:
        print(f'Search index not built: {e}')


def forget():
    """Drop the cache (tests)."""
    with _lock:
        _cache.update(key=None, jobs=None, vocab=None)


# --- matching ----------------------------------------------------------------

def _distance(a, b, limit):
    """Edit distance (with swaps), or limit + 1 once it is clearly larger."""
    if abs(len(a) - len(b)) > limit:
        return limit + 1
    prev2, prev = None, list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b)
        for j, cb in enumerate(b, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            if i > 1 and j > 1 and ca == b[j - 2] and a[i - 2] == cb:
                cur[j] = min(cur[j], prev2[j - 2] + 1)
        if min(cur) > limit:
            return limit + 1
        prev2, prev = prev, cur
    return prev[-1]


def _similar(word, vocab):
    """Words of the titles, companies and places spelt nearly like `word`."""
    if len(word) < 5 or not word.isalpha():
        return set()
    limit = 1 if len(word) < 9 else 2
    return {v for v in vocab if v != word and v[0] == word[0] and _distance(word, v, limit) <= limit}


def _company_aliases(term):
    from dedupe import company_aliases
    out = set()
    for long, short in company_aliases().items():
        long, short = fold(long), fold(short)
        if term == long:
            out.add(short)
        elif term == short:
            out.add(long)
    return out


def expand(term, vocab):
    """{'typed': the term as typed (matched at the start of a word),
    'other': its other names (whole words only: "rom" must not find
    "Romandie"), 'similar': spelling neighbours (whole words)}."""
    text = term['text']
    typed = {text, _umlauts(text)} if len(text) >= 4 else {text}
    other = set()
    for group in PLACES:
        if typed & set(group):
            other.update(group)
    other |= _company_aliases(text)
    other -= typed
    similar = set()
    # Only for a word no title, company or place has: a typo ("Lausane"),
    # not a real name with a neighbour ("Geneva" is not "Genova").
    if not term['phrase'] and ' ' not in text and term['field'] in (None,) + FUZZY_FIELDS \
            and not (typed | other) & vocab:
        for form in typed:
            similar |= _similar(form, vocab)
        similar -= typed | other
    return {'typed': typed, 'other': other, 'similar': similar}


def _alternatives(forms):
    return '|'.join(re.escape(f) for f in sorted(forms, key=len, reverse=True))


def _pattern(prefix_forms, word_forms=()):
    parts = []
    if prefix_forms:
        parts.append(r'(?<![a-z0-9])(?:' + _alternatives(prefix_forms) + ')')
    if word_forms:
        parts.append(r'(?<![a-z0-9])(?:' + _alternatives(word_forms) + r')(?![a-z0-9])')
    return re.compile('|'.join(parts)) if parts else None


def compile_query(query, vocab):
    """The parsed query with each term's patterns, and the notes to show
    ("geneva: also genf, ginevra")."""
    groups, notes = parse(query), []
    for group in groups:
        for term in group:
            forms = expand(term, vocab)
            term['exact_re'] = _pattern(forms['typed'], forms['other'])
            fuzzy_fields = (term['field'],) if term['field'] else FUZZY_FIELDS
            term['similar_re'] = _pattern((), forms['similar'])
            term['similar_fields'] = fuzzy_fields
            others = sorted(forms['other'])
            if others and not term['negate']:
                notes.append(f"{term['text']}: also {', '.join(others[:6])}")
            if forms['similar'] and not term['negate']:
                notes.append(f"{term['text']}: similar spellings {', '.join(sorted(forms['similar'])[:6])}")
    return groups, notes


def _term_hits(term, text):
    """The fields the term is found in, and whether only by a spelling neighbour."""
    fields = (term['field'],) if term['field'] else tuple(FIELDS)
    hits = [f for f in fields if term['exact_re'] and term['exact_re'].search(text[f])]
    if hits:
        return hits, False
    if term['similar_re']:
        hits = [f for f in term['similar_fields'] if term['similar_re'].search(text[f])]
    return hits, bool(hits)


def matches(groups, text):
    """None if the job does not match; else {'fields': [...], 'similar': bool,
    'terms': [compiled terms that matched]}."""
    fields, similar, matched = [], False, []
    for group in groups:
        if group[0]['negate']:
            if any(_term_hits(t, text)[0] for t in group):
                return None
            continue
        found = False
        for term in group:
            hits, fuzzy = _term_hits(term, text)
            if hits:
                found = True
                matched.append(term)
                similar = similar or fuzzy
                fields += [f for f in hits if f not in fields]
        if not found:
            return None
    return {'fields': fields, 'similar': similar, 'terms': matched}


# --- snippets ----------------------------------------------------------------

def _fold_map(original):
    """The folded text and, for each of its characters, the original's index."""
    out, index = [], []
    for i, ch in enumerate(original):
        f = fold(ch)
        out.append(f)
        index.extend([i] * len(f))
    return ''.join(out), index


def snippet(original, terms, width=90):
    """Escaped HTML around the first match in `original`, matches in <mark>."""
    if not original:
        return ''
    folded, index = _fold_map(original)
    spans = []
    for term in terms:
        for pattern in (term.get('exact_re'), term.get('similar_re')):
            if pattern:
                spans += [(m.start(), m.end()) for m in pattern.finditer(folded)]
    if not spans:
        return ''
    spans.sort()
    first = index[spans[0][0]]
    start = max(0, first - width)
    end = min(len(original), first + width * 2)
    if start:
        space = original.find(' ', start)
        start = space + 1 if 0 <= space < first else start
    marks = sorted({(index[a], index[b - 1] + 1) for a, b in spans
                    if start <= index[a] and index[b - 1] < end})
    out, pos = [], start
    for a, b in marks:
        if a < pos:
            continue
        out.append(html.escape(original[pos:a]))
        out.append('<mark>' + html.escape(original[a:b]) + '</mark>')
        pos = b
    out.append(html.escape(original[pos:end]))
    text = ' '.join(''.join(out).split())
    return ('…' if start else '') + text + ('…' if end < len(original) else '')


# --- filters -----------------------------------------------------------------

def _number(value):
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def passes(row, filters, hidden_before):
    """True if the job passes the filters (a dict of the API's parameters)."""
    if not filters.get('archived') and row['status'] in ('rejected', 'scored') \
            and row.get('_changed', row['created_at'] or '') < hidden_before:
        return False
    columns = filters.get('columns')
    if columns and column_of(row['status']) not in columns:
        return False
    sources = filters.get('sources')
    if sources and source_of(row['job_id'], row['source']) not in sources:
        return False
    score = row['score'] or 0
    if filters.get('min_score') is not None and score < filters['min_score']:
        return False
    if filters.get('max_score') is not None and score > filters['max_score']:
        return False
    track = filters.get('track')
    if track and (row['track'] or '') != ('' if track == '__none__' else track):
        return False
    if filters.get('since') and (row['created_at'] or '') < filters['since']:
        return False
    if filters.get('min_salary') is not None and (row['salary_annual'] or 0) < filters['min_salary']:
        return False
    arrangement = filters.get('arrangement')
    if arrangement and fold(row['work_arrangement'] or '').replace('-', '') != arrangement.replace('-', ''):
        return False
    recruiter = filters.get('recruiter')
    if recruiter == 'direct' and row['is_recruiter'] != 0:
        return False
    if recruiter == 'recruiter' and not row['is_recruiter']:
        return False
    language = filters.get('language')
    if language and fold(row['jd_language'] or '') != fold(language):
        return False
    return True


def read_filters(args):
    """The filters from the API's query parameters (a dict-like of strings)."""
    def listed(name, allowed):
        return {v for v in (args.get(name) or '').split(',') if v in allowed}
    days = _number(args.get('days'))
    since = None
    if days:
        since = (datetime.datetime.now() - datetime.timedelta(days=days)).isoformat(sep=' ')
    return {
        'columns': listed('columns', COLUMNS), 'sources': listed('sources', SOURCES),
        'min_score': _number(args.get('min_score')), 'max_score': _number(args.get('max_score')),
        'track': args.get('track') or '', 'since': since,
        'min_salary': _number(args.get('min_salary')),
        'arrangement': fold(args.get('arrangement') or ''),
        'recruiter': args.get('recruiter') or '', 'language': args.get('language') or '',
        'archived': args.get('archived') in ('1', 'true', 'on'),
    }


def search(query, filters, hidden_days=7, limit=2000):
    """{'ids': [(job_id, match)], 'total', 'notes'}: the jobs passing the
    filters and matching the query, best first (more fields, exact before
    similar, higher score). `match` is {'fields', 'similar', 'snippet'}."""
    jobs, vocab = _index()
    groups, notes = compile_query(query, vocab)
    hidden_before = (datetime.datetime.now() - datetime.timedelta(days=hidden_days)).isoformat(sep=' ')
    found = []
    # A job asked for by its id is found even once Discarded no longer shows it.
    named = (query or '').strip().lstrip('#')
    if named in jobs and passes(jobs[named]['row'], {**filters, 'archived': True}, hidden_before):
        found.append((named, {'fields': ['other'], 'similar': False, 'terms': []}))
    for job_id, job in jobs.items():
        row = job['row']
        if job_id == named or not passes(row, filters, hidden_before):
            continue
        hit = matches(groups, job['text']) if groups else {'fields': [], 'similar': False, 'terms': []}
        if hit is None:
            continue
        found.append((job_id, hit))
    found.sort(key=lambda x: (x[1]['similar'], -('title' in x[1]['fields'] or 'company' in x[1]['fields']),
                              -(jobs[x[0]]['row']['score'] or 0)))
    out = []
    for n, (job_id, hit) in enumerate(found[:limit]):
        row = jobs[job_id]['row']
        text = ''
        if n >= SNIPPETS:
            out.append((job_id, {'fields': [LABELS[f] for f in hit['fields']],
                                 'similar': hit['similar'], 'snippet': ''}))
            continue
        # The card shows title, company and place: a snippet only for the rest.
        for field in hit['fields']:
            if field in ('title', 'company', 'place'):
                continue
            for column in FIELDS[field]:
                text = snippet(str(row.get(column) or ''), hit['terms'])
                if text:
                    break
            if field == 'notes' and not text:
                text = snippet(row['_history'], hit['terms'])
            if text:
                text = f'<b>{LABELS[field]}:</b> {text}'
                break
        out.append((job_id, {'fields': [LABELS[f] for f in hit['fields']],
                             'similar': hit['similar'], 'snippet': text}))
    return {'ids': out, 'total': len(found), 'notes': notes}

