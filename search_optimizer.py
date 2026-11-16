"""Tunes the search terms between runs (SEARCH_OPTIMIZER; off by default).

Every run's **grand average** - the mean of all the scores it gave - is
recorded, whether or not the optimiser is on; the summary email opens with it.

With the optimiser on, the end of each run scores every search term in
`search_criteria.md` from the jobs it found (the `source` each source records:
`search:`, `adzuna:`, `job-room:`, and LinkedIn alerts named "<term> in
<place>"), over SEARCH_OPT_WINDOW_DAYS, recent jobs weighing more
(SEARCH_OPT_HALF_LIFE_DAYS):

* **quality** - the term's weighted mean score, pulled towards the window's
  grand average while it has few jobs (SEARCH_OPT_PRIOR_WEIGHT), so three bad
  jobs do not condemn a term;
* **hits** - its jobs at or above the pass mark in SEARCH_OPT_HIT_DAYS.

A term is dropped when its quality is below the threshold (SEARCH_OPT_DROP_BELOW,
by default the window's grand average minus SEARCH_OPT_DROP_MARGIN) on at least
SEARCH_OPT_MIN_JOBS jobs **and it found nothing at the pass mark lately** - a
broad term with a low mean that still finds the best jobs is worth its noise -
or when it has found no job at all in SEARCH_OPT_DEAD_DAYS. At most
SEARCH_OPT_MAX_DROPS a run. If that leaves fewer than SEARCH_OPT_MIN_TERMS
terms, the writing model (llm.chat_json task='writing') suggests new ones, each
with its reason, never a term dropped in the last SEARCH_OPT_READD_DAYS. A line
ending in "  # keep" is never dropped.

The changes are recorded as pending and written to the file at the start of
the next run (`apply_pending`; the old file is kept as .bak), so the email can
show them first and the candidate can still edit the file in between.

**Knowing when to stop.** After a set of changes is applied, the optimiser
waits SEARCH_OPT_SETTLE_RUNS runs and then measures its gain: the grand
average over those runs minus the one over as many runs before. When
SEARCH_OPT_MARGINAL_SETS sets in a row gained less than SEARCH_OPT_MIN_GAIN,
the terms are considered optimal and nothing more is suggested - until the
grand average falls SEARCH_OPT_DRIFT below its level then, or the list falls
under the minimum.

Why the terms are not moved into the database: the file is what the dashboard
edits and what every source reads, and a person can still change it by hand.
The database keeps what a file cannot: every run's grand average, each term's
history and every change with its reason (`search_runs`, `search_terms`,
`search_term_stats`, `search_term_changes`).
"""

import datetime
import json
import os
import re

import db
from folding import fold

STATES = {
    'off': 'The search optimiser is off.',
    'pending': 'Changes are waiting to be applied at the start of the next run.',
    'settling': 'Waiting for the last changes to show their effect.',
    'optimising': 'Looking for terms to change.',
    'steady': 'No term is below the threshold: nothing to change.',
    'optimal': 'Gains from changing the terms have become marginal: the terms are considered optimal.',
}


def enabled():
    return os.environ.get('SEARCH_OPTIMIZER', '').strip().lower() in ('1', 'true', 'yes', 'on')


def _num(name, default):
    try:
        return float(os.environ.get(name, '') or default)
    except ValueError:
        return float(default)


def settings():
    return {
        'min_terms': int(_num('SEARCH_OPT_MIN_TERMS', 20)),
        'drop_below': os.environ.get('SEARCH_OPT_DROP_BELOW', '').strip(),
        'drop_margin': _num('SEARCH_OPT_DROP_MARGIN', 1.0),
        'min_jobs': int(_num('SEARCH_OPT_MIN_JOBS', 10)),
        'window_days': _num('SEARCH_OPT_WINDOW_DAYS', 60),
        'half_life_days': _num('SEARCH_OPT_HALF_LIFE_DAYS', 14),
        'prior_weight': _num('SEARCH_OPT_PRIOR_WEIGHT', 5),
        'hit_days': _num('SEARCH_OPT_HIT_DAYS', 30),
        'dead_days': _num('SEARCH_OPT_DEAD_DAYS', 21),
        'max_drops': int(_num('SEARCH_OPT_MAX_DROPS', 3)),
        'max_adds': int(_num('SEARCH_OPT_MAX_ADDS', 5)),
        'readd_days': _num('SEARCH_OPT_READD_DAYS', 90),
        'settle_runs': int(_num('SEARCH_OPT_SETTLE_RUNS', 3)),
        'min_gain': _num('SEARCH_OPT_MIN_GAIN', 0.1),
        'marginal_sets': int(_num('SEARCH_OPT_MARGINAL_SETS', 2)),
        'drift': _num('SEARCH_OPT_DRIFT', 0.5),
    }


def key(term):
    return ' '.join(fold(term).split())


def _now():
    return datetime.datetime.now().isoformat(sep=' ', timespec='seconds')


# --- the file ----------------------------------------------------------------

def criteria_path():
    return os.path.join(os.environ.get('CVS_DIR', 'cvs'), 'search_criteria.md')


def read_terms(path=None):
    """[{'term', 'locations' (list or None), 'keep', 'line'}] of the
    '# Search Keywords' section, in file order."""
    path = path or criteria_path()
    if not os.path.exists(path):
        return []
    terms, inside = [], False
    with open(path, encoding='utf-8') as f:
        for n, raw in enumerate(f):
            line = raw.strip()
            if line.startswith('# Search Keywords'):
                inside = True
            elif line.startswith('# ') and re.match(r'# (Search Locations|Job Types|Tracks)', line):
                inside = False
            elif inside and line.startswith('- '):
                entry, _, comment = line[2:].partition(' # ')
                term, _, where = entry.strip().partition(' @ ')
                terms.append({'term': term.strip(),
                              'locations': [w.strip() for w in where.split('/') if w.strip()] or None,
                              'keep': 'keep' in comment.lower(), 'line': n})
    return terms


def _line(term, locations):
    return f"- {term}" + (f" @ {' / '.join(locations)}" if locations else '')


def write_changes(changes, path=None):
    """Drop and add terms in the file, keeping a .bak. Returns the changes
    made (a drop whose term is gone, or an add already there, is skipped)."""
    path = path or criteria_path()
    with open(path, encoding='utf-8') as f:
        lines = f.read().split('\n')
    terms = read_terms(path)
    by_key = {key(t['term']): t for t in terms}
    done, drop_lines, adds = [], set(), []
    for change in changes:
        k = key(change['term'])
        if change['action'] == 'drop' and k in by_key and not by_key[k]['keep']:
            drop_lines.add(by_key[k]['line'])
            done.append(change)
        elif change['action'] == 'add' and k not in by_key:
            adds.append(_line(change['term'], change.get('locations')))
            by_key[k] = {'keep': False}
            done.append(change)
    if not done:
        return []
    out = [l for n, l in enumerate(lines) if n not in drop_lines]
    if adds:
        # After the keywords section's last term, under one heading.
        last = max((t['line'] for t in read_terms(path) if t['line'] not in drop_lines), default=None)
        if last is None:
            at = next((i for i, l in enumerate(out) if l.strip().startswith('# Search Keywords')), -1) + 1
        else:
            at = last + 1 - sum(1 for n in drop_lines if n < last)
        heading = '# Added by the search optimiser'
        block = ([] if heading in out else [heading]) + adds
        if heading in out:
            at = out.index(heading) + 1
            while at < len(out) and out[at].strip().startswith('- '):
                at += 1
        out[at:at] = block
    with open(path + '.bak', 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))
    with open(path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(out))
    return done


# --- terms in the database ---------------------------------------------------

def sync_terms(conn):
    """Bring search_terms in line with the file: new lines are active terms
    (the candidate's own, or the first run's), removed ones inactive."""
    file_terms = {key(t['term']): t for t in read_terms()}
    known = {r[0]: r[1] for r in conn.execute('SELECT term_key, status FROM search_terms')}
    first = not known
    for k, t in file_terms.items():
        locations = json.dumps(t['locations']) if t['locations'] else None
        if k not in known:
            conn.execute('INSERT INTO search_terms (term_key, term, locations, status, origin, added_at) '
                         'VALUES (?, ?, ?, ?, ?, ?)',
                         (k, t['term'], locations, 'active', 'initial' if first else 'you', _now()))
        elif known[k] != 'active':
            conn.execute("UPDATE search_terms SET status = 'active', origin = 'you', added_at = ?, "
                         "removed_at = NULL, removed_reason = NULL, term = ?, locations = ? WHERE term_key = ?",
                         (_now(), t['term'], locations, k))
        else:
            conn.execute('UPDATE search_terms SET term = ?, locations = ? WHERE term_key = ?',
                         (t['term'], locations, k))
    for k, status in known.items():
        if status == 'active' and k not in file_terms:
            conn.execute("UPDATE search_terms SET status = 'removed', removed_at = ?, "
                         "removed_reason = 'Removed from the file by hand' WHERE term_key = ?", (_now(), k))
    return file_terms


def attribute(source, term_keys):
    """The term a job's source names, or None. LinkedIn alerts are named
    "<term> in <place>": the longest term the name starts with."""
    m = re.match(r'(search|adzuna|job-room|alert): (.+)$', source or '')
    if not m:
        return None
    name = key(m.group(2))
    if m.group(1) != 'alert':
        return name
    best = None
    for k in term_keys:
        if (name == k or name.startswith(k + ' in ')) and (best is None or len(k) > len(best)):
            best = k
    return best


# --- runs --------------------------------------------------------------------

def start_run(run_started):
    """A row for this run; its id."""
    db.init_db()
    conn = db.get_connection()
    run_id = conn.execute('INSERT INTO search_runs (started_at, state) VALUES (?, ?)',
                          (run_started, 'running')).lastrowid
    conn.commit()
    conn.close()
    return run_id


def apply_pending(run_id):
    """Write the changes decided at the end of the last run into the file.
    Returns the changes applied."""
    if not enabled():
        return []
    conn = db.get_connection()
    rows = conn.execute("SELECT change_id, action, term, locations, reason FROM search_term_changes "
                        "WHERE status = 'pending' ORDER BY change_id").fetchall()
    if not rows:
        conn.close()
        return []
    changes = [{'id': r[0], 'action': r[1], 'term': r[2],
                'locations': json.loads(r[3]) if r[3] else None, 'reason': r[4]} for r in rows]
    done = write_changes(changes) if os.path.exists(criteria_path()) else []
    done_ids = {c['id'] for c in done}
    for c in changes:
        conn.execute('UPDATE search_term_changes SET status = ?, applied_run = ?, applied_at = ? WHERE change_id = ?',
                     ('applied' if c['id'] in done_ids else 'skipped', run_id, _now(), c['id']))
        if c['id'] in done_ids and c['action'] == 'drop':
            conn.execute("UPDATE search_terms SET status = 'dropped', removed_at = ?, removed_reason = ? "
                         "WHERE term_key = ?", (_now(), c['reason'], key(c['term'])))
        elif c['id'] in done_ids:
            conn.execute('INSERT OR REPLACE INTO search_terms (term_key, term, locations, status, origin, added_at) '
                         "VALUES (?, ?, ?, 'active', 'optimiser', ?)",
                         (key(c['term']), c['term'], json.dumps(c['locations']) if c['locations'] else None, _now()))
    conn.commit()
    conn.close()
    return done


def _grand_avgs(conn, before_run=None):
    q = 'SELECT run_id, grand_avg FROM search_runs WHERE grand_avg IS NOT NULL'
    args = ()
    if before_run is not None:
        q += ' AND run_id < ?'
        args = (before_run,)
    return conn.execute(q + ' ORDER BY run_id', args).fetchall()


def term_stats(conn, terms, run_scores, cfg, now=None):
    """{term_key: {...}} for the active terms."""
    from db import min_pass_score
    now = now or datetime.datetime.now()
    since = (now - datetime.timedelta(days=cfg['window_days'])).isoformat(sep=' ')
    hit_since = (now - datetime.timedelta(days=cfg['hit_days'])).isoformat(sep=' ')
    dead_since = (now - datetime.timedelta(days=cfg['dead_days'])).isoformat(sep=' ')
    pass_mark = min_pass_score()
    keys = list(terms)
    rows = conn.execute("SELECT job_id, source, score, status, created_at FROM jobs WHERE created_at >= ?",
                        (since,)).fetchall()
    scored_all = [r[2] for r in rows if r[2] is not None and r[3] != 'new']
    prior = sum(scored_all) / len(scored_all) if scored_all else 5.0
    stats = {k: {'jobs': 0, 'wsum': 0.0, 'w': 0.0, 'hits': 0, 'last': None, 'run': []} for k in keys}
    source_of = {}
    for job_id, source, score, status, created in rows:
        k = attribute(source, keys)
        source_of[job_id] = k
        if k not in stats:
            continue
        s = stats[k]
        s['last'] = max(s['last'] or '', created or '')
        if score is None or status == 'new':
            continue
        try:
            age = (now - datetime.datetime.fromisoformat(str(created))).total_seconds() / 86400
        except ValueError:
            age = cfg['window_days']
        w = 0.5 ** (max(0.0, age) / cfg['half_life_days'])
        s['jobs'] += 1
        s['wsum'] += w * score
        s['w'] += w
        if score >= pass_mark and (created or '') >= hit_since:
            s['hits'] += 1
    for job_id, score in run_scores:
        k = source_of.get(job_id)
        if k in stats:
            stats[k]['run'].append(score)
    for k, s in stats.items():
        k_prior = cfg['prior_weight']
        s['quality'] = (s['wsum'] + k_prior * prior) / (s['w'] + k_prior)
        s['mean'] = s['wsum'] / s['w'] if s['w'] else None
        s['dead'] = (s['last'] or '') < dead_since
        s['run_avg'] = sum(s['run']) / len(s['run']) if s['run'] else None
    return stats, prior


def threshold(cfg, prior):
    if cfg['drop_below']:
        try:
            return float(cfg['drop_below'])
        except ValueError:
            pass
    return prior - cfg['drop_margin']


def state_now(conn, run_id, active_count, cfg):
    """(state, note) before deciding on changes this run."""
    if conn.execute("SELECT 1 FROM search_term_changes WHERE status = 'pending' LIMIT 1").fetchone():
        return 'pending', ''
    runs = _grand_avgs(conn)
    ids = [r for r, _ in runs]
    avg = dict(runs)
    sets = [r[0] for r in conn.execute(
        "SELECT DISTINCT applied_run FROM search_term_changes WHERE status = 'applied' "
        "AND applied_run IS NOT NULL ORDER BY applied_run")]
    reopened = conn.execute("SELECT MAX(run_id) FROM search_runs WHERE state = 'reopened'").fetchone()[0] or 0
    sets = [s for s in sets if s > reopened]
    s_runs = cfg['settle_runs']
    if sets:
        since_last = [r for r in ids if r >= sets[-1]]
        if len(since_last) < s_runs:
            return 'settling', f'{len(since_last)} of {s_runs} runs since the last changes'

    def gain(applied):
        before = [avg[r] for r in ids if r < applied][-s_runs:]
        after = [avg[r] for r in ids if r >= applied][:s_runs]
        if len(before) < 1 or len(after) < s_runs:
            return None
        return sum(after) / len(after) - sum(before) / len(before)

    gains = [g for g in (gain(s) for s in sets) if g is not None]
    recent = [avg[r] for r in ids][-s_runs:]
    optimal_since = conn.execute("SELECT MAX(run_id) FROM search_runs WHERE state = 'optimal' AND run_id > ?",
                                 (reopened,)).fetchone()[0]
    if len(gains) >= cfg['marginal_sets'] and all(g < cfg['min_gain'] for g in gains[-cfg['marginal_sets']:]):
        level_runs = [avg[r] for r in ids if optimal_since and r <= optimal_since][-s_runs:] or recent
        level = sum(level_runs) / len(level_runs)
        current = sum(recent) / len(recent) if recent else level
        if current < level - cfg['drift']:
            return 'reopened', f'the grand average fell from {level:.2f} to {current:.2f}'
        if active_count < cfg['min_terms']:
            return 'reopened', f'only {active_count} terms, under the minimum of {cfg["min_terms"]}'
        shown = ', '.join(f'{g:+.2f}' for g in gains[-cfg['marginal_sets']:])
        return 'optimal', f'the last {cfg["marginal_sets"]} changes gained {shown} (under {cfg["min_gain"]:g})'
    return 'optimising', ''


def suggest_additions(count, active, stats, removed, cfg, locations):
    """[{'term', 'locations', 'reason'}] from the writing model, checked."""
    import llm
    from scraper import get_tracks
    from db import min_pass_score
    conn = db.get_connection()
    since = (datetime.datetime.now() - datetime.timedelta(days=cfg['hit_days'])).isoformat(sep=' ')
    best = conn.execute("SELECT title, company, score, track FROM jobs WHERE score >= ? AND created_at >= ? "
                        "AND status != 'new' ORDER BY score DESC LIMIT 30", (min_pass_score() - 1, since)).fetchall()
    conn.close()
    tracks = '\n'.join(f'- {n}: {d}' for n, d in get_tracks()) or '(none)'
    term_lines = '\n'.join(
        (f"- {t['term']}: quality {stats[k]['quality']:.1f}, {stats[k]['jobs']} jobs, {stats[k]['hits']} at the pass mark"
         if stats[k]['jobs'] else f"- {t['term']}: no data yet (too new to judge - not a sign it finds nothing)")
        for k, t in active.items() if k in stats)
    removed_lines = ', '.join(sorted(removed)) or '(none)'
    best_lines = '\n'.join(f'- {s:.1f} {t} ({c}){" - " + tr if tr else ""}' for t, c, s, tr in best) or '(none)'
    prompt = f"""You tune the search terms of a job search. Each term is searched on job boards
(LinkedIn, Adzuna, Job-Room) and every job found is scored 0-10 for fit with the
candidate. Suggest exactly {count} NEW search terms that would find more jobs like the
best-scoring ones and fewer poor fits.

The candidate's tracks (the kinds of role they want):
{tracks}

Current terms, with quality (weighted mean score of their jobs) and hits:
{term_lines}

Terms removed recently - do not suggest them again: {removed_lines}

The best-scoring jobs of the last {int(cfg['hit_days'])} days:
{best_lines}

Rules:
- A term is a job title or a short title phrase (2-4 words) that employers put in
  their advert titles; no boolean operators, no quotes.
- Not a near-duplicate of a current term, and not a term from the removed list.
- Prefer titles that recur among the best-scoring jobs but that no current term
  would match.
- Use the advert language where the jobs are (French or German titles are fine
  for Switzerland).
- locations: pick from {', '.join(locations) or 'Switzerland'}; an empty list
  means every default location.
- reason: one sentence on the evidence (which jobs, which gap).
"""
    schema = {'type': 'object', 'properties': {'additions': {'type': 'array', 'items': {
        'type': 'object', 'properties': {'term': {'type': 'string'},
                                         'locations': {'type': 'array', 'items': {'type': 'string'}},
                                         'reason': {'type': 'string'}},
        'required': ['term', 'locations', 'reason']}}}, 'required': ['additions']}
    answer = llm.chat_json(prompt, schema, task='writing') or {}
    allowed = {key(l): l for l in locations}
    out, taken = [], set(active) | set(removed_keys(removed))
    for a in answer.get('additions') or []:
        term = ' '.join(str(a.get('term') or '').replace('"', '').split())
        k = key(term)
        if not term or k in taken or len(term) > 60 or not a.get('reason'):
            continue
        if any((k in t or t in k) and abs(len(k) - len(t)) <= 3 for t in active):
            continue                                  # "AI Manager" vs "AI Managers"
        places = [allowed[key(l)] for l in a.get('locations') or [] if key(l) in allowed]
        out.append({'action': 'add', 'term': term, 'locations': places or None,
                    'reason': ' '.join(str(a['reason']).split())})
        taken.add(k)
        if len(out) >= count:
            break
    return out


def removed_keys(removed):
    return {key(t) for t in removed}


def finish_run(run_id, eval_stats, run_started=None):
    """Record the run's grand average; with the optimiser on, score the terms
    and decide the changes for the next run. Returns the report the summary
    email shows."""
    scores = [s for _, s in eval_stats.get('scores') or [] if s is not None]
    grand = sum(scores) / len(scores) if scores else None
    conn = db.get_connection()
    previous = conn.execute('SELECT grand_avg FROM search_runs WHERE grand_avg IS NOT NULL AND run_id < ? '
                            'ORDER BY run_id DESC LIMIT 1', (run_id,)).fetchone()
    report = {'enabled': enabled(), 'grand_avg': grand, 'jobs_scored': len(scores),
              'previous': previous[0] if previous else None, 'changes': [], 'applied': [],
              'state': 'off', 'note': '', 'terms': 0}
    conn.execute('UPDATE search_runs SET finished_at = ?, grand_avg = ?, jobs_scored = ? WHERE run_id = ?',
                 (_now(), grand, len(scores), run_id))
    applied = conn.execute("SELECT action, term, reason FROM search_term_changes WHERE applied_run = ? "
                           "AND status = 'applied'", (run_id,)).fetchall()
    report['applied'] = [{'action': a, 'term': t, 'reason': r} for a, t, r in applied]
    if not enabled():
        conn.execute("UPDATE search_runs SET state = 'off' WHERE run_id = ?", (run_id,))
        conn.commit()
        conn.close()
        return report

    cfg = settings()
    file_terms = sync_terms(conn)
    active = {k: t for k, t in file_terms.items()}
    stats, prior = term_stats(conn, active, eval_stats.get('scores') or [], cfg)
    limit = threshold(cfg, prior)
    report.update(terms=len(active), threshold=limit, window_avg=prior)
    state, note = state_now(conn, run_id, len(active), cfg)
    if state == 'reopened':
        conn.execute("UPDATE search_runs SET state = 'reopened' WHERE run_id = ?", (run_id,))
        conn.commit()
        state = 'optimising'
        note = 'reopened: ' + note

    decisions = {}
    changes = []
    if state == 'optimising':
        # A term counts as dead only once it has been watched that long: one
        # added yesterday, or tracked only since the optimiser was turned on,
        # has had no chance to find anything.
        watched_since = (datetime.datetime.now() - datetime.timedelta(days=cfg['dead_days'])).isoformat(sep=' ')
        added = dict(conn.execute('SELECT term_key, added_at FROM search_terms'))
        candidates = []
        for k, s in stats.items():
            t = active[k]
            if t['keep'] or s['hits']:
                continue
            if s['dead'] and (added.get(k) or '') < watched_since:
                candidates.append((0, s['quality'], k, f"found no new job in {int(cfg['dead_days'])} days"))
            elif s['jobs'] >= cfg['min_jobs'] and s['quality'] < limit:
                candidates.append((1, s['quality'], k,
                                   f"quality {s['quality']:.2f} on {s['jobs']} jobs, under the threshold "
                                   f"{limit:.2f}, and none at the pass mark in {int(cfg['hit_days'])} days"))
        candidates.sort()
        for _, _, k, reason in candidates[:cfg['max_drops']]:
            changes.append({'action': 'drop', 'term': active[k]['term'], 'locations': active[k]['locations'],
                            'reason': reason})
            decisions[k] = 'drop'
        remaining = len(active) - len(changes)
        needed = min(cfg['max_adds'], cfg['min_terms'] - remaining)
        if needed > 0:
            since = (datetime.datetime.now() - datetime.timedelta(days=cfg['readd_days'])).isoformat(sep=' ')
            removed = [r[0] for r in conn.execute(
                "SELECT term FROM search_terms WHERE status != 'active' AND removed_at >= ?", (since,))]
            removed += [c['term'] for c in changes]
            from scraper import get_search_criteria
            _, default_locations, _ = get_search_criteria()
            places = sorted({l for t in active.values() for l in (t['locations'] or [])} | set(default_locations))
            conn.commit()
            try:
                changes += suggest_additions(needed, {k: v for k, v in active.items() if k not in decisions},
                                             stats, removed, cfg, places)
            except Exception as e:
                note = f'no additions: the model failed ({type(e).__name__})'
        if not changes:
            state = 'steady'
    for change in changes:
        conn.execute('INSERT INTO search_term_changes (proposed_run, action, term, locations, reason, status) '
                     "VALUES (?, ?, ?, ?, ?, 'pending')",
                     (run_id, change['action'], change['term'],
                      json.dumps(change['locations']) if change.get('locations') else None, change['reason']))
    for k, s in stats.items():
        conn.execute('INSERT OR REPLACE INTO search_term_stats (run_id, term_key, jobs_in_run, run_avg, window_jobs, '
                     'quality, hits, decision) VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                     (run_id, k, len(s['run']), s['run_avg'], s['jobs'], round(s['quality'], 3), s['hits'],
                      decisions.get(k, 'keep')))
    if state == 'pending' or changes:
        state = 'pending' if not changes else 'changes'
    conn.execute('UPDATE search_runs SET terms_active = ?, state = ?, note = ? WHERE run_id = ?',
                 (len(active), 'optimal' if state == 'optimal' else state, note, run_id))
    conn.commit()
    conn.close()
    report.update(state=state, note=note, changes=changes,
                  weakest=sorted(((s['quality'], active[k]['term'], s['jobs'], s['hits'])
                                  for k, s in stats.items()))[:5])
    return report


if __name__ == '__main__':
    # Show each term's standing now, without recording or changing anything.
    from dotenv import load_dotenv
    load_dotenv(override=True)
    db.init_db()
    conn = db.get_connection()
    cfg = settings()
    terms = {key(t['term']): t for t in read_terms()}
    stats, prior = term_stats(conn, terms, [], cfg)
    conn.close()
    limit = threshold(cfg, prior)
    print(f'Window grand average {prior:.2f}; drop threshold {limit:.2f}; {len(terms)} terms\n')
    for k, s in sorted(stats.items(), key=lambda kv: kv[1]['quality']):
        flag = 'keep (pinned)' if terms[k]['keep'] else 'keep (hits)' if s['hits'] else \
            'DEAD' if s['dead'] else 'below' if s['jobs'] >= cfg['min_jobs'] and s['quality'] < limit else ''
        mean = f"{s['mean']:.2f}" if s['mean'] is not None else '  - '
        print(f"{terms[k]['term'][:34]:34} quality {s['quality']:5.2f}  mean {mean:>5}  jobs {s['jobs']:4}  "
              f"hits {s['hits']:2}  {flag}")
