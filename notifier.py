import os
import email.utils
import re
import smtplib
from email.message import EmailMessage
import markdown
import db
import urllib.parse

def _score(score):
    """A composite score to two decimals, as the board shows it."""
    try:
        return f'{float(score):.2f}'
    except (TypeError, ValueError):
        return str(score)


def dashboard_url():
    """Base URL for links that have to work from another device."""
    return os.environ.get('DASHBOARD_URL', 'http://localhost:5050').rstrip('/')


def remote_dashboard_url():
    """A second address for the dashboard - e.g. over Tailscale - for when the
    local one does not resolve (away from home). Empty when not configured."""
    return os.environ.get('DASHBOARD_REMOTE_URL', '').strip().rstrip('/')


def dashboard_links(path='', label='Open the dashboard'):
    """Markdown link(s) to a dashboard page: the local address, plus the remote
    one when DASHBOARD_REMOTE_URL is set."""
    links = [f"[{label}]({dashboard_url()}/{path})"]
    if remote_dashboard_url():
        links.append(f"[remote]({remote_dashboard_url()}/{path})")
    return " | ".join(links)


def _job_links(job_id):
    """The ' - [View Details] | [Site]' suffix for a job line.

    No Adzuna links: its tracking redirects (/land/ad/) got whole summaries
    silently dropped on the way to Gmail - the same email arrived once they
    were removed. The dashboard link reaches every job anyway.
    """
    if not job_id:
        return ""
    links = [dashboard_links(f'#job={job_id}', 'View Details')]
    try:
        link = db.get_job_links(job_id).get('linkedin') or ''
        host = urllib.parse.urlparse(link).netloc.lower()
        if host and not re.search(r'(^|\.)adzuna\.', host):
            label = 'LinkedIn' if host.endswith('linkedin.com') else host.removeprefix('www.')
            links.append(f"[{label}]({link})")
    except Exception:
        pass
    return " - " + " | ".join(links)


# --- the nightly summary -----------------------------------------------------
# HTML built here, not from Markdown: tables and bar charts, styled inline
# (mail clients drop <style> blocks and scripts; Gmail keeps inline styles).

SEARCH_SOURCES = (                     # keyword_stats key -> (source, search name)
    (re.compile(r'^LinkedIn alert: (.+)$'), 'LinkedIn alert'),
    (re.compile(r'^Employer alert: (.+)$'), 'Employer alert'),
    (re.compile(r'^Listing page: (.+)$'), 'Watched page'),
    (re.compile(r'^(.+) \(Adzuna\)$'), 'Adzuna'),
    (re.compile(r'^(.+) \(Job-Room\)$'), 'Job-Room'),
    (re.compile(r'^(.+) \(ATS\)$'), 'Employer feed'),
)
SOURCE_LABELS = {'linkedin': 'LinkedIn search', 'alert': 'LinkedIn alerts', 'adzuna': 'Adzuna',
                 'jobroom': 'Job-Room', 'feed': 'Employer feeds', 'employer_alert': 'Employer alerts',
                 'watched': 'Watched pages', 'added': 'Added by you'}
COLUMN_LABELS = (('new', 'Pending'), ('to_apply', 'To Do'), ('approved', 'Approved'),
                 ('applied', 'Applied'), ('interviewing', 'Interviewing'), ('declined', 'Declined'),
                 ('failed', 'Failed'))
CAPPED = re.compile(r"^⚠️ \*(.+?)\*: \d+ email\(s\) listed LinkedIn's maximum")

FONT = "font-family:-apple-system,'Segoe UI',Roboto,Helvetica,Arial,sans-serif;"
MUTED = '#6b7280'
LINE = '#e5e7eb'
PASS_COLOUR, NEAR_COLOUR, LOW_COLOUR = '#16a34a', '#f59e0b', '#cbd5e1'


def _esc(text):
    import html
    return html.escape(str(text if text is not None else ''))


def split_search(key):
    """'AI Manager (Adzuna)' -> ('Adzuna', 'AI Manager'); a bare key is a LinkedIn search."""
    for pattern, source in SEARCH_SOURCES:
        m = pattern.match(key)
        if m:
            return source, m.group(1)
    return 'LinkedIn search', key


def _jobs_info(job_ids):
    """Place, salary, track and link of each job, read from the database."""
    if not job_ids:
        return {}
    conn = db.get_connection()
    marks = ','.join('?' * len(job_ids))
    rows = conn.execute(f'SELECT job_id, location, estimated_salary, track, link, work_arrangement '
                        f'FROM jobs WHERE job_id IN ({marks})', list(job_ids)).fetchall()
    conn.close()
    return {r[0]: {'location': r[1], 'salary': r[2], 'track': r[3], 'link': r[4], 'arrangement': r[5]}
            for r in rows}


def column_of(status):
    """The board column a status is shown in."""
    if status in ('generated', 'synced', 'backlog', 'to_apply'):
        return 'to_apply'
    if status == 'scored':
        return 'rejected'
    if status in ('ready_to_submit', 'easy_apply', 'applying'):
        return 'approved'
    return status if status in ('new', 'to_apply', 'approved', 'applied', 'interviewing', 'declined',
                                 'failed', 'rejected') else 'new'


def source_of(job_id, source):
    """The card's source label, as a key (search.SOURCES lists them)."""
    job_id, source = str(job_id or ''), (source or '').lower()
    if job_id.startswith('adzuna-'):
        return 'adzuna'
    if job_id.startswith('jobroom-'):
        return 'jobroom'
    if job_id.startswith('ats-'):
        return 'feed'
    if source.startswith('employer alert'):
        return 'employer_alert'
    if source.startswith('listing page'):
        return 'watched'
    if source.startswith('alert'):
        return 'alert'
    if source in ('link', 'text', 'pdf') or job_id.startswith(('url-', 'text-')):
        return 'added'
    return 'linkedin'


def run_sources(run_started):
    """{source: {'new', 'scored', 'passed', 'near', 'best'}} for the jobs added
    since the run started, by where they came from."""
    if not run_started:
        return {}
    pass_mark = db.min_pass_score()
    near_mark = float(os.environ.get('NEAR_MISS_SCORE', 6))
    conn = db.get_connection()
    rows = conn.execute("SELECT job_id, source, status, score FROM jobs WHERE created_at >= ?",
                        (run_started,)).fetchall()
    conn.close()
    out = {}
    for job_id, source, status, score in rows:
        s = out.setdefault(source_of(job_id, source), {'new': 0, 'scored': 0, 'passed': 0, 'near': 0, 'best': None})
        s['new'] += 1
        if status != 'new' and score is not None:
            s['scored'] += 1
            s['passed'] += score >= pass_mark
            s['near'] += near_mark <= score < pass_mark
            s['best'] = score if s['best'] is None else max(s['best'], score)
    return out


def _site_link(link):
    host = urllib.parse.urlparse(link or '').netloc.lower()
    if not host or re.search(r'(^|\.)adzuna\.', host):     # see _job_links
        return ''
    label = 'LinkedIn' if host.endswith('linkedin.com') else host.removeprefix('www.')
    return f'<a href="{_esc(link)}" style="color:{MUTED};">{_esc(label)}</a>'


def _dashboard_html(path, label):
    links = [f'<a href="{_esc(dashboard_url())}/{path}" style="color:#2563eb;">{_esc(label)}</a>']
    if remote_dashboard_url():
        links.append(f'<a href="{_esc(remote_dashboard_url())}/{path}" style="color:{MUTED};">remote</a>')
    return ' · '.join(links)


def _h2(text, note=''):
    note = f' <span style="font-weight:400;color:{MUTED};font-size:13px;">{_esc(note)}</span>' if note else ''
    return (f'<h2 style="font-size:17px;margin:28px 0 8px;padding-bottom:4px;'
            f'border-bottom:2px solid {LINE};">{_esc(text)}{note}</h2>')


def _table(headers, rows, align=None):
    """rows are lists of cell HTML (already escaped)."""
    align = align or ['left'] * len(headers)
    th = ''.join(f'<th style="text-align:{a};padding:6px 8px;font-size:12px;color:{MUTED};'
                 f'font-weight:600;border-bottom:1px solid {LINE};white-space:nowrap;">{_esc(h)}</th>'
                 for h, a in zip(headers, align))
    body = ''.join('<tr>' + ''.join(
        f'<td style="text-align:{a};padding:6px 8px;border-bottom:1px solid {LINE};vertical-align:top;">{c}</td>'
        for c, a in zip(row, align)) + '</tr>' for row in rows)
    return (f'<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;width:100%;'
            f'font-size:14px;">\n<tr>{th}</tr>{body}</table>')


def _bar(value, maximum, colour, width=220):
    px = 0 if not maximum else max(2 if value else 0, round(width * value / maximum))
    return (f'<table cellpadding="0" cellspacing="0" style="border-collapse:collapse;"><tr>'
            f'<td style="width:{px}px;height:14px;background:{colour};border-radius:2px;"></td>'
            f'<td style="padding-left:6px;font-size:13px;">{value}</td></tr></table>')


def _kpis(items):
    cells = ''.join(
        f'<td style="padding:10px 14px;border:1px solid {LINE};border-radius:6px;text-align:center;">'
        f'<div style="font-size:22px;font-weight:700;color:{colour};">{_esc(value)}</div>'
        f'<div style="font-size:12px;color:{MUTED};white-space:nowrap;">{_esc(label)}</div></td>'
        f'<td style="width:8px;"></td>'
        for label, value, colour in items)
    return f'<table cellpadding="0" cellspacing="0" style="border-collapse:separate;margin:8px 0;"><tr>{cells}</tr></table>'


def _job_table(jobs, info):
    rows = []
    for job in jobs:
        i = info.get(job.get('job_id'), {})
        place = i.get('location') or ''
        arrangement = i.get('arrangement') or ''
        if arrangement and arrangement != 'unknown' \
                and arrangement.replace('-', '') not in place.lower().replace('-', ''):
            place = f"{place} · {i['arrangement']}" if place else i['arrangement']
        role = (f'<b>{_esc(job["title"])}</b><br><span style="color:{MUTED};">{_esc(job["company"])}</span>'
                + (f'<br><span style="color:{MUTED};font-size:12px;">{_esc(i["track"])}</span>' if i.get('track') else ''))
        links = _dashboard_html(f'#job={job.get("job_id")}', 'Details')
        site = _site_link(i.get('link'))
        rows.append([f'<b>{_score(job["score"])}</b>', role,
                     _esc(place) + (f'<br><span style="color:{MUTED};font-size:12px;">{_esc(i["salary"])}</span>'
                                    if i.get('salary') else ''),
                     links + (f'<br>{site}' if site else '')])
    return _table(['Score', 'Role', 'Place · pay', ''], rows, ['left', 'left', 'left', 'right'])


def _score_rows(scores, pass_mark, near_mark):
    """(label, jobs, colour) per line of the score chart, best first, cut at
    the configured marks: the pass mark and up (the jobs put on To Do), from
    NEAR_MISS_SCORE to just under it (worth a look), and everything lower
    ("8.5–10", "8–8.49", "1–7.99")."""
    near_mark = min(near_mark, pass_mark)
    rows = [(f'{pass_mark:g}–10', sum(s >= pass_mark for s in scores), PASS_COLOUR)]
    if near_mark < pass_mark:
        rows.append((f'{near_mark:g}–{round(pass_mark - 0.01, 2):g}',
                     sum(near_mark <= s < pass_mark for s in scores), NEAR_COLOUR))
    if near_mark > 1:
        rows.append((f'1–{round(near_mark - 0.01, 2):g}', sum(s < near_mark for s in scores), LOW_COLOUR))
    return rows


def grand_average_line(optimizer):
    """(text, html) of the opening statement: this run's grand average and
    its change since the last run; None without one."""
    if not optimizer or optimizer.get('grand_avg') is None:
        return None
    grand, previous = optimizer['grand_avg'], optimizer.get('previous')
    jobs = optimizer.get('jobs_scored') or 0
    if previous is None:
        change_t, change_h = 'the first run recorded', f'<span style="color:{MUTED};">the first run recorded</span>'
    else:
        delta = grand - previous
        colour = PASS_COLOUR if delta > 0.005 else '#dc2626' if delta < -0.005 else MUTED
        arrow = '▲' if delta > 0.005 else '▼' if delta < -0.005 else '='
        change_t = f'{delta:+.2f} since the last run ({previous:.2f})'
        change_h = (f'<span style="color:{colour};font-weight:600;">{arrow} {delta:+.2f}</span> '
                    f'<span style="color:{MUTED};">since the last run ({previous:.2f})</span>')
    text = f'Grand average of this run: {grand:.2f} over {jobs} jobs scored, {change_t}.'
    html_line = (f'Grand average of this run: <b style="font-size:20px;">{grand:.2f}</b> '
                 f'<span style="color:{MUTED};">over {jobs} jobs scored</span>, {change_h}')
    return text, html_line


def optimizer_state_text(optimizer):
    from search_optimizer import STATES
    state = optimizer.get('state') or ''
    if state == 'changes':
        text = (f"{len(optimizer['changes'])} change(s) will be applied at the start of the next run "
                f"(edit search_criteria.md before then to override; a line ending in '# keep' is never dropped).")
    else:
        text = STATES.get(state, state)
    if optimizer.get('note'):
        text += f" ({optimizer['note']})"
    if optimizer.get('threshold') is not None:
        text += (f" {optimizer.get('terms', 0)} terms; drop threshold {optimizer['threshold']:.2f} "
                 f"(window average {optimizer.get('window_avg', 0):.2f}).")
    return text


def optimizer_html(optimizer):
    parts = []
    changes = optimizer.get('changes') or []
    if changes:
        rows = []
        for c in changes:
            add = c['action'] == 'add'
            badge = (f'<b style="color:{PASS_COLOUR if add else "#dc2626"};">{"Add" if add else "Drop"}</b>')
            where = ' / '.join(c.get('locations') or []) or 'default locations'
            rows.append([badge, f'<b>{_esc(c["term"])}</b><br><span style="color:{MUTED};font-size:12px;">'
                                f'{_esc(where)}</span>', _esc(c['reason'])])
        parts.append(_table(['', 'Term', 'Why'], rows))
        if any(c['action'] == 'drop' for c in changes):
            parts.append(f'<p style="color:{MUTED};font-size:13px;">LinkedIn job alerts are not changed '
                         f'automatically: remove the alerts for dropped terms by hand.</p>')
    applied = optimizer.get('applied') or []
    if applied:
        parts.append(f'<p style="font-size:13px;">Applied in this run: '
                     + _esc(', '.join(f"{'+' if c['action'] == 'add' else '−'}{c['term']}" for c in applied))
                     + '</p>')
    parts.append(f'<p style="font-size:13px;color:#374151;">{_esc(optimizer_state_text(optimizer))}</p>')
    return '\n'.join(parts)


def format_summary(duration, keyword_stats, eval_stats, status_counts, source_notes=None, run_started=None,
                   optimizer=None, decline_notes=None):
    """(plain text, HTML) of the nightly summary: the results first - scores,
    the new jobs on To Do and the near misses - then where the jobs came
    from, the board, and the run's notes and warnings."""
    import declines
    filed = [n for n in (decline_notes or []) if declines.resolved(n)]
    unresolved = [n for n in (decline_notes or []) if not declines.resolved(n)]
    pass_mark = db.min_pass_score()
    near_mark = float(os.environ.get('NEAR_MISS_SCORE', 6))
    score_counts = {int(k): v for k, v in (eval_stats.get('score_counts') or {}).items()}
    evaluated = sum(score_counts.values())
    # The scores themselves; a run that kept only the per-point counts is
    # charted from those (each job at the bottom of its point).
    scores = [score for _, score in eval_stats.get('scores') or []] or \
        [float(point) for point, n in score_counts.items() for _ in range(n)]
    todo = sorted(eval_stats.get('recent_backlog') or [], key=lambda j: -j['score'])
    near = sorted(eval_stats.get('near_misses') or [], key=lambda j: -j['score'])[:10]
    sources = run_sources(run_started)
    new_total = sum(s['new'] for s in sources.values()) if sources else sum((keyword_stats or {}).values())
    info = _jobs_info({j.get('job_id') for j in todo + near if j.get('job_id')})
    notes = [n for n in (source_notes or []) if not n.startswith('Mode:')]
    mode = next((n.split('**')[1] for n in (source_notes or []) if n.startswith('Mode:') and '**' in n), '')

    # Capped LinkedIn alerts: one line, not one per alert.
    capped = [CAPPED.match(n).group(1) for n in notes if CAPPED.match(n)]
    notes = [n for n in notes if not CAPPED.match(n)]
    if capped:
        notes.insert(0, f"⚠️ {len(capped)} LinkedIn alert(s) listed the 6-job maximum, so some matches were "
                        f"probably left out - narrow them: {', '.join(capped)}")
    warnings = [n for n in notes if n.startswith('⚠️')]
    infos = [n for n in notes if not n.startswith('⚠️')]

    h = [f'<div style="{FONT}color:#111827;max-width:760px;font-size:14px;line-height:1.45;">']
    h.append(f'<h1 style="font-size:21px;margin:0 0 4px;">Job search summary</h1>')
    headline = grand_average_line(optimizer)
    if headline:
        h.append(f'<p style="font-size:16px;margin:6px 0 4px;">{headline[1]}</p>')
    h.append(_kpis([('new jobs', new_total, '#111827'), ('scored', evaluated, '#111827'),
                    (f'new on To Do', len(todo), PASS_COLOUR),
                    ('worth a look', len(eval_stats.get('near_misses') or []), NEAR_COLOUR)]
                   + ([('warnings', len(warnings), '#dc2626')] if warnings else [])))

    # 1. Evaluation stats: the scores as a bar chart.
    h.append(_h2('Evaluation stats', f'{evaluated} scored · pass mark {pass_mark:g}'))
    if evaluated:
        rows = _score_rows(scores, pass_mark, near_mark)
        top = max(n for _, n, _ in rows)
        h.append(_table(['Score', 'Jobs'], [[label, _bar(n, top, colour)] for label, n, colour in rows]))
    else:
        h.append(f'<p style="color:{MUTED};">Nothing was scored in this run.</p>')

    # 2. New on To Do, 3. Worth a look.
    h.append(_h2('New on To Do', f'scored {pass_mark:g}+'))
    h.append(_job_table(todo, info) if todo else f'<p style="color:{MUTED};">No new job cleared the bar.</p>')
    if near:
        h.append(_h2('Worth a look', f'scored {near_mark:g} to just under {pass_mark:g}'
                     + (f' · best {len(near)} of {len(eval_stats["near_misses"])}'
                        if len(eval_stats['near_misses']) > len(near) else '')))
        h.append(_job_table(near, info))

    # 4. Where the new jobs came from.
    if sources:
        h.append(_h2('Where the new jobs came from'))
        top = max(s['new'] for s in sources.values())
        rows = [[_esc(SOURCE_LABELS.get(k, k)), _bar(s['new'], top, '#60a5fa', 160), str(s['scored']),
                 f'<b style="color:{PASS_COLOUR};">{s["passed"]}</b>' if s['passed'] else '0',
                 str(s['near']), _score(s['best']) if s['best'] is not None else '–']
                for k, s in sorted(sources.items(), key=lambda kv: -kv[1]['new'])]
        h.append(_table(['Source', 'New', 'Scored', 'To Do', 'Worth a look', 'Best'], rows,
                        ['left', 'left', 'right', 'right', 'right', 'right']))
    if keyword_stats:
        found = sorted(((n, *split_search(k)) for k, n in keyword_stats.items() if n), key=lambda x: -x[0])
        empty = sorted({split_search(k)[1] for k, n in keyword_stats.items() if not n}
                       - {name for _, _, name in found})
        if found:
            h.append(_h2('Searches that found new jobs'))
            top = found[0][0]
            h.append(_table(['Search', 'Source', 'New'],
                            [[_esc(name), _esc(source), _bar(n, top, '#93c5fd', 140)] for n, source, name in found[:15]]))
            if len(found) > 15:
                h.append(f'<p style="color:{MUTED};font-size:13px;">…and {len(found) - 15} more with fewer.</p>')
        if empty:
            h.append(f'<p style="color:{MUTED};font-size:13px;margin-top:8px;"><b>Nothing new from:</b> '
                     f'{_esc(", ".join(empty))}</p>')

    # 5. The board.
    if status_counts:
        columns = {}
        for status, n in status_counts.items():
            columns[column_of(status)] = columns.get(column_of(status), 0) + n
        h.append(_h2('The board'))
        h.append(_table([label for _, label in COLUMN_LABELS],
                        [[str(columns.get(key, 0)) for key, _ in COLUMN_LABELS]],
                        ['center'] * len(COLUMN_LABELS)))

    # 6. Notes and warnings.
    if warnings or infos:
        h.append(_h2('Run notes'))
        items = [f'<li style="margin:3px 0;color:#b91c1c;">{_md_inline(n)}</li>' for n in warnings]
        items += [f'<li style="margin:3px 0;color:#374151;">{_md_inline(n)}</li>' for n in infos]
        h.append(f'<ul style="padding-left:18px;margin:4px 0;font-size:13px;">{"".join(items)}</ul>')

    if optimizer and optimizer.get('enabled'):
        h.append(_h2('Search terms for the next run'))
        h.append(optimizer_html(optimizer))

    # Last: the declines, and the decline emails no application was found for.
    for heading, lines, colour in (('Declined', filed, '#374151'),
                                   ('Decline emails not resolved', unresolved, '#b91c1c')):
        if lines:
            h.append(_h2(f'{heading} ({len(lines)})'))
            items = ''.join(f'<li style="margin:3px 0;color:{colour};">{_md_inline(n)}</li>' for n in lines)
            h.append(f'<ul style="padding-left:18px;margin:4px 0;font-size:13px;">{items}</ul>')

    h.append(f'<p style="margin-top:24px;font-size:13px;color:{MUTED};">'
             f'{_esc(duration)}{" · " + _esc(mode) + " mode" if mode else ""} · {_dashboard_html("", "Open the dashboard")}</p>')
    h.append('</div>')

    # Plain text, for clients that show no HTML.
    t = ['Job search summary', ''] + ([grand_average_line(optimizer)[0], ''] if grand_average_line(optimizer) else []) + [
         f'{new_total} new jobs, {evaluated} scored, {len(todo)} new on To Do, '
         f'{len(eval_stats.get("near_misses") or [])} worth a look.', '']
    if evaluated:
        t.append(f'Scores (pass mark {pass_mark:g}):')
        t += [f'  {label:>7}: {"#" * min(40, n)} {n}'
              for label, n, _ in _score_rows(scores, pass_mark, near_mark)]
        t.append('')
    for heading, jobs in ((f'New on To Do ({pass_mark:g}+)', todo), ('Worth a look', near)):
        if jobs:
            t.append(heading + ':')
            t += [f'  {_score(j["score"])}  {j["title"]} - {j["company"]}'
                  + (f' ({info[j["job_id"]]["location"]})' if info.get(j.get('job_id'), {}).get('location') else '')
                  + f'  {dashboard_url()}/#job={j.get("job_id")}'
                  for j in jobs]
            t.append('')
    if sources:
        t.append('Sources: ' + ', '.join(f'{SOURCE_LABELS.get(k, k)} {s["new"]} new / {s["passed"]} To Do'
                                         for k, s in sorted(sources.items(), key=lambda kv: -kv[1]['new'])))
        t.append('')
    if warnings or infos:
        t.append('Run notes:')
        t += [f'  - {re.sub(r"[*]", "", n)}' for n in warnings + infos]
        t.append('')
    if optimizer and optimizer.get('enabled'):
        t.append('Search terms for the next run:')
        t += [f"  {'+' if c['action'] == 'add' else '-'} {c['term']}: {c['reason']}" for c in optimizer.get('changes') or []]
        t.append('  ' + optimizer_state_text(optimizer))
        t.append('')
    for heading, lines in (('Declined', filed), ('Decline emails not resolved', unresolved)):
        if lines:
            t.append(f'{heading} ({len(lines)}):')
            t += [f'  - {n}' for n in lines]
            t.append('')
    t.append(f'{duration} · {dashboard_url()}/')
    return '\n'.join(t), '\n'.join(h)


def _md_inline(text):
    """A note's **bold** and *italic* as HTML, the rest escaped."""
    out = _esc(text)
    out = re.sub(r'\*\*(.+?)\*\*', r'<b>\1</b>', out)
    return re.sub(r'\*(.+?)\*', r'<i>\1</i>', out)


def send_email(subject, md_body, html_body=None):
    """Send an email using the SMTP settings from .env: `md_body` as the plain
    text, and as HTML (converted from Markdown) unless `html_body` is given."""
    smtp_host = os.environ.get('SMTP_HOST')
    smtp_port = os.environ.get('SMTP_PORT', 465)
    smtp_user = os.environ.get('SMTP_USER')
    smtp_pass = os.environ.get('SMTP_PASS')
    smtp_from = os.environ.get('SMTP_FROM')
    smtp_to = os.environ.get('SMTP_TO')
    
    if not all([smtp_host, smtp_user, smtp_pass, smtp_from, smtp_to]):
        print("Note: Email notification skipped due to missing SMTP configuration in .env.")
        return
        
    if smtp_user in ["your-email@gmail.com", "your-email@infomaniak.com"] and (not smtp_pass or smtp_pass == "your-email-password" or smtp_pass == "your-app-password"):
        print("Note: Email notification skipped because SMTP credentials are still the default placeholders.")
        return

    try:
        msg = EmailMessage()
        msg['Subject'] = subject
        msg['From'] = smtp_from
        msg['To'] = smtp_to
        # A message with no Date or Message-ID looks like spam to receiving
        # servers; two nightly summaries accepted by SMTP never reached Gmail.
        msg['Date'] = email.utils.formatdate(localtime=True)
        msg['Message-ID'] = email.utils.make_msgid(domain=(smtp_from.rsplit('@', 1)[-1] or None))

        msg.set_content(md_body)
        msg.add_alternative(html_body or markdown.markdown(md_body), subtype='html')
        
        # Use SSL since default is port 465 usually
        if int(smtp_port) == 465:
            server = smtplib.SMTP_SSL(smtp_host, int(smtp_port))
        else:
            server = smtplib.SMTP(smtp_host, int(smtp_port))
            server.starttls()
            
        server.login(smtp_user, smtp_pass)
        server.send_message(msg)
        server.quit()
        print(f"Successfully sent email: {subject}")
    except Exception as e:
        print(f"Failed to send email '{subject}': {e}")


def send_email_summary(duration, keyword_stats, eval_stats, status_counts, source_notes=None,
                       run_started=None, optimizer=None, decline_notes=None):
    text, html_body = format_summary(duration, keyword_stats, eval_stats, status_counts, source_notes,
                                     run_started=run_started, optimizer=optimizer,
                                     decline_notes=decline_notes)
    print("\n" + text + "\n")
    send_email('AI Job Scraper - Daily Summary', text, html_body)
