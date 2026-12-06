"""A period's applications, as the unemployment office (ORP/RAV) asks for them.

The ORP format of the dashboard's export (`exports.py`). `export(month)`
writes `CVS_DIR/orp/<YYYY-MM>.csv` (`export_range` any other period), one row
per job that moved to Applied in it, laid out as the proof-of-search form in Job-Room
asks ("Preuves de recherches personnelles d'emploi"), and `INSTRUCTIONS.md`
beside it: how an assistant (Claude Cowork) enters the rows in the form. The
assistant writes its progress into the `orp_status` column, and a new export
of the same period keeps it, so nothing is entered twice.

The employer's address is read from the cover letter's header when it has
one (street and postcode only appear when the advert gave them), else the
town from the job's location.
"""
import csv
import datetime
import glob
import os
import re
import sqlite3

from dotenv import load_dotenv

import locales

load_dotenv(override=True)

DB_FILE = 'jobs.db'
FIELD_LIMIT = 100           # the form's fields take 100 characters

COLUMNS = ('job_id', 'date', 'method', 'company', 'street', 'street_no', 'po_box', 'country',
           'postcode', 'town', 'contact_person', 'email', 'phone', 'position', 'link',
           'orp_assignment', 'workload', 'interview', 'result', 'rejection_reason', 'notes', 'orp_status')

METHOD = 'Par voie électronique'
FULL_TIME, PART_TIME = 'A plein temps', 'A temps partiel'
PENDING, HIRED, NEGATIVE = 'En suspens', 'Engagement', 'Réponse négative'

RESULTS = {'applied': PENDING, 'interviewing': PENDING, 'offer': HIRED, 'declined': NEGATIVE}


def cvs_dir():
    return os.environ.get('CVS_DIR', 'cvs')


def out_dir():
    return os.path.join(cvs_dir(), 'orp')


def month_bounds(month):
    """'2026-11' -> ('2026-11-01', '2026-12-01')."""
    start = datetime.datetime.strptime(month, '%Y-%m').date()
    end = (start.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
    return start.isoformat(), end.isoformat()


def short(text, limit=FIELD_LIMIT):
    text = re.sub(r'\s+', ' ', str(text or '')).strip()
    return text if len(text) <= limit else text[:limit - 1].rstrip() + '…'


# --- the employer's address -------------------------------------------------

POSTCODE_LINE = re.compile(r'^(?:[A-Z]{1,2}-)?(\d{4,5})\s+(\S.*)$')
DATE_LINE = re.compile(r'\b20\d{2}\.?$')      # a year ends the line; "2000 Neuchâtel" is a postcode


def letter_header(job_id):
    """The address lines at the top of the newest cover letter written for
    the job (its text copy), up to the date line; [] when there is none."""
    folders = glob.glob(os.path.join(cvs_dir(), 'applications', f'*_{glob.escape(job_id)}'))
    letters = [p for f in folders for p in glob.glob(os.path.join(f, '*.md'))
               if re.search(r'cover|letter|lettre|anschreiben', os.path.basename(p), re.I)]
    if not letters:
        return []
    try:
        with open(max(letters, key=os.path.getmtime), encoding='utf-8') as f:
            text = f.read()
    except OSError:
        return []
    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if DATE_LINE.search(line):
            break
        lines.append(line)
        if len(lines) > 8:          # no date line: not a header
            return []
    return lines


def split_street(street):
    """'Avenue de la Gare 46' -> ('Avenue de la Gare', '46');
    '12 rue du Lac' -> ('rue du Lac', '12')."""
    street = (street or '').strip().rstrip(',')
    m = re.match(r'^(.*\D)\s+(\d+\s?[a-zA-Z]?)$', street)
    if m:
        return m.group(1).strip().rstrip(','), m.group(2).replace(' ', '')
    m = re.match(r'^(\d+\s?[a-zA-Z]?),?\s+(\D.*)$', street)
    if m:
        return m.group(2).strip(), m.group(1).replace(' ', '')
    return street, ''


def address(job_id, location, country):
    """{street, street_no, po_box, postcode, town, country_key} for the job:
    from the letter's header, else the town from the location."""
    found = {'street': '', 'street_no': '', 'po_box': '', 'postcode': '', 'town': ''}
    header = letter_header(job_id)
    for i, line in enumerate(header):
        m = POSTCODE_LINE.match(line)
        if m:
            found['postcode'], found['town'] = m.group(1), m.group(2).strip()
            before = header[i - 1] if i else ''
            box = re.match(r'^(?:case postale|postfach|cp|c\.p\.|p\.?o\.? box)\s*(\d+)$', before, re.I)
            if box:
                found['po_box'] = box.group(1)
                before = header[i - 2] if i > 1 else ''
            if re.search(r'\d', before) and not POSTCODE_LINE.match(before):
                found['street'], found['street_no'] = split_street(before)
            break
    if not found['town'] and header:
        last = header[-1]
        if ',' in last and locales.country_of(last.rsplit(',', 1)[1]):
            found['town'] = last.rsplit(',', 1)[0].strip()       # "Sion, Switzerland"
            country = country or locales.country_of(last.rsplit(',', 1)[1])
        elif len(header) >= 3 and not re.search(r'\d', last):
            found['town'] = last                                  # a bare town: "Sion"
    if not found['town']:
        place = re.sub(r'\(.*?\)', '', (location or '').split(',')[0]).strip()
        if place and not re.search(r'remote|hybrid|on-?site|emea|europe|worldwide', place, re.I) \
                and not locales.country_of(place):
            found['town'] = place
    key = country or locales.country_of(found['town'], location or '')
    found['country_key'] = key
    return found


def country_fr(key):
    """The country as the form's list names it (French): 'Suisse'."""
    code = locales.ISO_CODES.get((key or '').lower())
    if not code:
        return ''
    try:
        from babel import Locale
        return Locale('fr').territories.get(code, '')
    except Exception:
        return ''


# --- the advert -------------------------------------------------------------

PERCENT = re.compile(r'(\d{2,3})\s*%?\s*(?:-|–|à|a|bis|to)\s*(\d{2,3})\s*%|(\d{2,3})\s*%')
WORKLOAD_WORDS = re.compile(r'taux|pensum|workload|occupation|beschäftigungsgrad|arbeitspensum|'
                            r'temps partiel|teilzeit|part[- ]time', re.I)


def percentages(text):
    out = []
    for m in PERCENT.finditer(text or ''):
        values = [int(v) for v in m.groups() if v]
        if all(10 <= v <= 100 for v in values):
            out.append(max(values))
    return out


def workload(title, description):
    """Full or part time: a percentage in the title, else one beside a
    workload word in the advert; full time when nothing says otherwise
    (an "80-100%" range counts as full time)."""
    found = percentages(title)
    text = description or ''
    if not found:
        for m in WORKLOAD_WORDS.finditer(text):
            found = percentages(text[max(0, m.start() - 60): m.end() + 60])
            if found:
                break
    if found:
        return PART_TIME if max(found) < 100 else FULL_TIME
    if re.search(r'temps partiel|teilzeit|part[- ]time', title or '', re.I):
        return PART_TIME
    return FULL_TIME


EMAIL = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')
PHONE = re.compile(r'(?:\+41|0041|\b0)\s?\(?0?\)?\s?[1-9]\d[\s.]?\d{3}[\s.]?\d{2}[\s.]?\d{2}\b')


def contact_details(description):
    """An email address and a Swiss phone number the advert gives, if any."""
    text = description or ''
    emails = [e.rstrip('.') for e in EMAIL.findall(text)
              if not re.search(r'no-?reply|linkedin', e, re.I)]
    phones = PHONE.findall(text)
    return (emails[0] if emails else ''), (re.sub(r'\s+', ' ', phones[0]).strip() if phones else '')


# --- the rows ---------------------------------------------------------------

def applications(start, end, db_file=DB_FILE):
    """The jobs first moved to Applied from `start` to before `end` (ISO
    dates), oldest first, with the date of that move and whether the job
    ever reached Interviewing."""
    conn = sqlite3.connect(db_file, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = conn.execute('''
        SELECT j.*, h.applied_at,
               EXISTS (SELECT 1 FROM job_history i WHERE i.job_id = j.job_id
                       AND i.new_status = 'interviewing') AS interviewed
        FROM jobs j
        JOIN (SELECT job_id, MIN(created_at) AS applied_at FROM job_history
              WHERE new_status = 'applied' GROUP BY job_id) h ON h.job_id = j.job_id
        WHERE h.applied_at >= ? AND h.applied_at < ?
        ORDER BY h.applied_at''', (start, end)).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def jobs_by_ids(job_ids, db_file=DB_FILE):
    """The given jobs, whatever their status, in the shape `applications`
    returns: applied ones first by the date they were applied to (None for
    a job never applied to), then by the date added."""
    ids = [str(i) for i in dict.fromkeys(job_ids or ())]
    conn = sqlite3.connect(db_file, timeout=30)
    conn.row_factory = sqlite3.Row
    rows = []
    for at in range(0, len(ids), 500):
        chunk = ids[at:at + 500]
        rows += conn.execute(f'''
            SELECT j.*, h.applied_at,
                   EXISTS (SELECT 1 FROM job_history i WHERE i.job_id = j.job_id
                           AND i.new_status = 'interviewing') AS interviewed
            FROM jobs j
            LEFT JOIN (SELECT job_id, MIN(created_at) AS applied_at FROM job_history
                       WHERE new_status = 'applied' GROUP BY job_id) h ON h.job_id = j.job_id
            WHERE j.job_id IN ({', '.join('?' * len(chunk))})''', chunk).fetchall()
    conn.close()
    jobs = [dict(r) for r in rows]
    jobs.sort(key=lambda j: (j['applied_at'] is None, str(j['applied_at'] or j.get('created_at') or '')))
    return jobs


def rejection_reason(job):
    """Why the employer declined, as recorded on the job (the decline email's
    reason, or the one typed on the dashboard); '' when none was given."""
    reason = short(job.get('application_notes'), 250)
    return '' if re.fullmatch(r'no reason( was)? given\.?', reason, re.I) else reason


def row_for(job):
    notes = []
    place = address(job['job_id'], job.get('location'), job.get('country'))
    if not place['town']:
        notes.append('no town known: look up the employer\'s office')
    email, phone = contact_details(job.get('description'))
    status = job.get('status') or ''
    result = RESULTS.get(status, PENDING)
    if status not in RESULTS:
        notes.append(f'board status is {status!r}; result left as {PENDING}')
    if job.get('is_recruiter'):
        notes.append('applied through a recruitment agency')
    applied = str(job['applied_at'])[:10]
    return {
        'job_id': job['job_id'],
        'date': datetime.date.fromisoformat(applied).strftime('%d.%m.%Y'),
        'method': METHOD,
        'company': short(job.get('company')),
        'street': short(place['street']),
        'street_no': place['street_no'],
        'po_box': place['po_box'],
        'country': country_fr(place['country_key']) or 'Suisse',
        'postcode': place['postcode'],
        'town': place['town'],
        'contact_person': short(job.get('hiring_manager_name')),
        'email': short(email),
        'phone': phone,
        'position': short(job.get('title')),
        'link': job.get('apply_url') or job.get('link') or '',
        'orp_assignment': 'Non',
        'workload': workload(job.get('title'), job.get('description')),
        'interview': 'oui' if job.get('interviewed') or status == 'interviewing' else '',
        'result': result,
        'rejection_reason': rejection_reason(job) if result == NEGATIVE else '',
        'notes': '; '.join(notes),
        'orp_status': '',
    }


def previous_status(path):
    """orp_status per job_id from an earlier export of the same period."""
    if not os.path.exists(path):
        return {}
    with open(path, encoding='utf-8-sig', newline='') as f:
        return {r.get('job_id'): r.get('orp_status', '') for r in csv.DictReader(f)}


def export(month, db_file=DB_FILE):
    """Write a month's CSV and the instructions; returns a summary."""
    start, end = month_bounds(month)
    return export_range(start, end, month, db_file)


def export_range(start, end, label, db_file=DB_FILE):
    """The applications from `start` to before `end`, as `<label>.csv`."""
    return export_jobs(applications(start, end, db_file), label)


def export_jobs(jobs, label):
    """The given jobs as `<label>.csv`. A proof needs the date applied: a
    job never applied to is left out and counted (`never_applied`)."""
    os.makedirs(out_dir(), exist_ok=True)
    path = os.path.join(out_dir(), f'{label}.csv')
    done = previous_status(path)
    sent = [job for job in jobs if job.get('applied_at')]
    rows = [row_for(job) for job in sent]
    for row in rows:
        row['orp_status'] = done.get(row['job_id'], '')
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    instructions = os.path.join(out_dir(), 'INSTRUCTIONS.md')
    with open(instructions, 'w', encoding='utf-8') as f:
        f.write(INSTRUCTIONS)
    return {'path': os.path.abspath(path), 'instructions': os.path.abspath(instructions),
            'rows': len(rows), 'already_entered': sum(1 for r in rows if r['orp_status']),
            'without_town': sum(1 for r in rows if not r['town']),
            'never_applied': len(jobs) - len(sent)}


INSTRUCTIONS = """# Entering job applications as ORP proofs

Each CSV in this folder lists the job applications sent in the period it is
named after (`YYYY-MM.csv` is a month), one row per application. Enter every row whose `orp_status` is empty into the
ORP proof-of-search form, **"Preuves de recherches personnelles d'emploi"**, in
Job-Room (job-room.ch). The user signs in themselves; never type a password.

## For each row with an empty `orp_status`

1. Go to https://www.job-room.ch/work-efforts/create. If the page asks to
   sign in, stop and wait for the user to do it, then carry on.
2. Fill the form from the row:

| Form field | Column | How |
|---|---|---|
| Quand avez-vous postulé ? / Date | `date` | DD.MM.YYYY |
| Comment avez-vous postulé ? | `method` | tick that box only |
| Entreprise | `company` | |
| Rue / N° | `street` / `street_no` | leave empty when empty |
| Numéro de case postale | `po_box` | leave empty when empty |
| Pays | `country` | pick it from the list |
| NPA / Lieu | `postcode`, `town` | type the postcode if there is one, else the town (the list may know it under its local name: Genève, Zürich), and pick the suggestion for that town |
| Personne contactée | `contact_person` | leave empty when empty |
| Courriel / Numéro de téléphone | `email` / `phone` | leave empty when empty |
| Désignation du poste | `position` | |
| Lien vers le formulaire en ligne | `link` | |
| Avez-vous postulé à la suite d'une assignation par l'ORP ? | `orp_assignment` | Non / Oui |
| Pour quel taux d'occupation avez-vous postulé ? | `workload` | |
| Entretien d'embauche (box) | `interview` | tick only when `oui` |
| Résultat (En suspens / Engagement / Réponse négative) | `result` | |
| Reason for the negative answer (the field that appears once Réponse négative is chosen) | `rejection_reason` | enter it in French, shortened if the field is too small; when the column is empty write "Aucun motif communiqué" |

3. Press **Sauvegarder**. A confirmation appears when the proof is saved.
4. Write the outcome into the row's `orp_status` in this CSV straight away,
   before the next row, so an interrupted session resumes where it stopped:
   `saved YYYY-MM-DD HH:MM`, or `error: <what the form said>`.
5. If rows with an empty `orp_status` remain, choose the confirmation's option
   to add another proof and continue with the next row; otherwise close it.

A row is entered once. If you are unsure whether an earlier session already
saved it (the CSV says nothing but the proof is in the user's list), write
`already present` instead of saving it again.

## When something does not fit

- **`town` is empty** (a remote job, or no office known): look up the
  employer's office in the country given (its website's contact or imprint
  page). If you cannot find it with confidence, do not save the proof: write
  `needs town` in `orp_status`.
- **The form rejects a value**: correct it if the fix is obvious (a field too
  long, a postcode the list does not offer: try the town), otherwise press
  Annuler and write `error: ...` in `orp_status`.
- `notes` explains anything unusual about a row; it is not entered in the form.
- Change no other column, and never edit or delete proofs already saved.
- At the end, report how many rows were saved, already present, and left with
  an error or `needs town`.
"""


if __name__ == '__main__':
    import sys
    month = sys.argv[1] if len(sys.argv) > 1 else \
        (datetime.date.today().replace(day=1) - datetime.timedelta(days=1)).strftime('%Y-%m')
    print(export(month))
