"""The dashboard's export: the applications sent in a period, as a CSV.

Three formats. `orp` is the unemployment office's (`orp_export.py`, written
under `CVS_DIR/orp` with its instructions). `full` has every field of the
job plus what is worked out for it (the date applied, the employer's address
from the letter, the workload, the contact in the advert). `custom` has the
fields the candidate picks from that same list. Which jobs: the applications
of a period (a month, a year, or two dates, both included; an application
belongs to the day the job first moved to Applied), or a list of jobs the
dashboard sends - the board's chosen columns, or what its filters show -
which a period may narrow to those applied to in it.
"""
import csv
import datetime
import os
import re
import sqlite3

import orp_export

FORMATS = ('orp', 'full', 'custom')

# Worked out per job, after the job's own columns.
DERIVED = ('applied_date', 'interviewed', 'street', 'street_no', 'po_box', 'postcode', 'town',
           'contact_email', 'contact_phone', 'workload', 'result', 'rejection_reason')
FIRST = ('applied_date', 'job_id', 'title', 'company', 'location', 'status', 'score')
LAST = ('snippet', 'factor_scores', 'reasoning', 'description')      # the long ones
DEFAULT_CUSTOM = ('applied_date', 'title', 'company', 'location', 'status', 'score', 'link')


def out_dir():
    return os.path.join(orp_export.cvs_dir(), 'exports')


def period(spec):
    """(start, end, label) of a period: ISO dates, `end` the day after its
    last day. `spec` is {'type': 'month', 'month': 'YYYY-MM'},
    {'type': 'year', 'year': YYYY} or {'type': 'dates', 'start': ..., 'end': ...}.
    ValueError when it does not describe one."""
    spec = spec or {}
    kind = spec.get('type')
    if kind == 'month':
        month = str(spec.get('month') or '')
        start, end = orp_export.month_bounds(month)
        return start, end, month
    if kind == 'year':
        year = int(spec.get('year') or 0)
        if not 1990 <= year <= 2200:
            raise ValueError('year')
        return f'{year}-01-01', f'{year + 1}-01-01', str(year)
    if kind == 'dates':
        first = datetime.date.fromisoformat(str(spec.get('start') or ''))
        last = datetime.date.fromisoformat(str(spec.get('end') or ''))
        if last < first:
            raise ValueError('the end is before the start')
        end = last + datetime.timedelta(days=1)
        return first.isoformat(), end.isoformat(), f'{first.isoformat()}_{last.isoformat()}'
    raise ValueError('period')


def selection(spec, db_file=orp_export.DB_FILE):
    """(jobs, label, period label) for what is to be exported: a period's
    applications, or {'type': 'jobs', 'ids': [...], 'label': 'applied',
    'period': {...}} - the jobs named, in whatever status (the dashboard
    names its chosen columns', or the ones its filters show), and with a
    `period` only those applied to in it. The period label is None when no
    period limits the jobs. ValueError when `spec` describes neither."""
    if (spec or {}).get('type') == 'jobs':
        ids = spec.get('ids')
        if not isinstance(ids, list) or not ids:
            raise ValueError('no jobs to export')
        label = re.sub(r'[^a-z0-9]+', '-', str(spec.get('label') or 'jobs').lower()).strip('-') or 'jobs'
        label = label[:60]
        jobs = orp_export.jobs_by_ids(ids, db_file)
        if not spec.get('period'):
            return jobs, label, None
        start, end, when = period(spec['period'])
        jobs = [j for j in jobs if j['applied_at'] and start <= str(j['applied_at'])[:10] < end]
        return jobs, f'{label}_{when}', when
    start, end, label = period(spec)
    return orp_export.applications(start, end, db_file), label, label


def job_columns(db_file=orp_export.DB_FILE):
    conn = sqlite3.connect(db_file, timeout=30)
    try:
        return [r[1] for r in conn.execute('PRAGMA table_info(jobs)')]
    finally:
        conn.close()


def fields(db_file=orp_export.DB_FILE):
    """Every field of the full format, in its order: the main ones, the
    job's other columns, what is worked out, then the long texts."""
    columns = job_columns(db_file)
    known = set(columns) | set(DERIVED)
    middle = [c for c in columns if c not in FIRST and c not in LAST] + \
             [d for d in DERIVED if d not in FIRST]
    return [f for f in FIRST if f in known] + middle + [f for f in LAST if f in columns]


def years(db_file=orp_export.DB_FILE):
    """The years with an application, newest first (this year always)."""
    conn = sqlite3.connect(db_file, timeout=30)
    try:
        found = {int(r[0]) for r in conn.execute(
            "SELECT DISTINCT substr(created_at, 1, 4) FROM job_history WHERE new_status = 'applied'")
            if str(r[0]).isdigit()}
    finally:
        conn.close()
    return sorted(found | {datetime.date.today().year}, reverse=True)


def full_row(job):
    place = orp_export.address(job['job_id'], job.get('location'), job.get('country'))
    email, phone = orp_export.contact_details(job.get('description'))
    status = job.get('status') or ''
    row = {k: ('' if v is None else v) for k, v in job.items() if k != 'applied_at'}
    row.update({
        'applied_date': str(job.get('applied_at') or '')[:10],
        'interviewed': 1 if job.get('interviewed') or status == 'interviewing' else 0,
        'street': place['street'], 'street_no': place['street_no'], 'po_box': place['po_box'],
        'postcode': place['postcode'], 'town': place['town'],
        'contact_email': email, 'contact_phone': phone,
        'workload': orp_export.workload(job.get('title'), job.get('description')),
        'result': orp_export.RESULTS.get(status, orp_export.PENDING),
        'rejection_reason': orp_export.rejection_reason(job) if status == 'declined' else '',
    })
    return row


def export(fmt, spec, chosen=None, db_file=orp_export.DB_FILE):
    """Write the jobs `spec` selects (`selection`) in the format; returns a
    summary ({path, rows, format, period, ...}). ValueError on a bad format,
    selection or field list."""
    if fmt not in FORMATS:
        raise ValueError('format')
    jobs, label, when = selection(spec, db_file)
    if fmt == 'orp':
        # One file per period, whatever columns were chosen: the marks of
        # what was already entered are kept in it.
        summary = orp_export.export_jobs(jobs, when or label)
        return {**summary, 'format': fmt, 'period': label}
    available = fields(db_file)
    if fmt == 'custom':
        columns = [f for f in available if f in set(chosen or ())]
        if not columns:
            raise ValueError('no fields chosen')
    else:
        columns = available
    rows = [full_row(job) for job in jobs]
    os.makedirs(out_dir(), exist_ok=True)
    path = os.path.join(out_dir(), f'{label}_{fmt}.csv')
    with open(path, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction='ignore')
        writer.writeheader()
        writer.writerows(rows)
    return {'path': os.path.abspath(path), 'rows': len(rows), 'format': fmt, 'period': label,
            'fields': len(columns)}


if __name__ == '__main__':
    import sys
    args = sys.argv[1:]
    fmt = args[0] if args else 'full'
    when = args[1] if len(args) > 1 else \
        (datetime.date.today().replace(day=1) - datetime.timedelta(days=1)).strftime('%Y-%m')
    spec = {'type': 'year', 'year': when} if len(when) == 4 else {'type': 'month', 'month': when}
    print(export(fmt, spec, args[2].split(',') if len(args) > 2 else None))
