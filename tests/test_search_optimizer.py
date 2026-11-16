"""The search optimiser: scoring terms, dropping, adding, applying, stopping. No network."""
import datetime

import pytest

import db
import search_optimizer as so

CRITERIA = """# Search Keywords
# Architects
- Solution Architect @ Switzerland
- General Manager @ Switzerland
- Fractional CTO
- AI Consultant @ Switzerland / Germany
- Odoo @ Switzerland  # keep

# Search Locations
- Switzerland

# Tracks
- Architect: solution and enterprise architecture
"""


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    monkeypatch.setenv('CVS_DIR', str(tmp_path))
    monkeypatch.setenv('SEARCH_OPTIMIZER', '1')
    monkeypatch.setenv('MIN_PASS_SCORE', '8')
    monkeypatch.setenv('SEARCH_OPT_MIN_TERMS', '4')
    monkeypatch.setenv('SEARCH_OPT_SETTLE_RUNS', '2')
    (tmp_path / 'search_criteria.md').write_text(CRITERIA, encoding='utf-8')
    db.init_db()
    return tmp_path


def add_jobs(source, scores, days_ago=1, prefix=None):
    created = (datetime.datetime.now() - datetime.timedelta(days=days_ago)).isoformat(sep=' ')
    conn = db.get_connection()
    for n, score in enumerate(scores):
        job_id = f'{prefix or source}-{days_ago}-{n}'
        conn.execute("INSERT INTO jobs (job_id, title, company, location, description, link, status, created_at, "
                     "score, source) VALUES (?, 'Role', 'Example', 'Bern', 'x', 'l', 'scored', ?, ?, ?)",
                     (job_id, created, score, source))
    conn.commit()
    conn.close()


def run(scores=None):
    run_id = so.start_run(datetime.datetime.now().isoformat(sep=' '))
    applied = so.apply_pending(run_id)
    report = so.finish_run(run_id, {'scores': [(f'j{i}', s) for i, s in enumerate(scores or [5.0])]})
    return run_id, applied, report


def test_the_file_is_read_with_pins_and_keep_marks(setup):
    terms = so.read_terms()
    assert [t['term'] for t in terms] == ['Solution Architect', 'General Manager', 'Fractional CTO',
                                          'AI Consultant', 'Odoo']
    assert terms[3]['locations'] == ['Switzerland', 'Germany'] and terms[4]['keep']


def test_sources_are_attributed_to_terms():
    keys = ['ai consultant', 'ai', 'program manager']
    assert so.attribute('search: AI Consultant', keys) == 'ai consultant'
    assert so.attribute('adzuna: Program Manager', keys) == 'program manager'
    assert so.attribute('alert: AI Consultant in Europe', keys) == 'ai consultant'
    assert so.attribute('employer alert: Example', keys) is None


def test_poor_terms_are_dropped_but_not_those_finding_good_jobs(setup, monkeypatch):
    add_jobs('search: Solution Architect', [7] * 29 + [8.5])
    add_jobs('search: General Manager', [1, 2, 1, 1, 2, 1, 1, 2, 1, 1, 2, 1])
    add_jobs('adzuna: AI Consultant', [1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 8.5])       # low mean, one hit
    add_jobs('search: Odoo', [1] * 12)                                           # pinned
    monkeypatch.setattr(so, 'suggest_additions', lambda *a, **k: [])
    _, _, report = run()
    dropped = [c['term'] for c in report['changes'] if c['action'] == 'drop']
    assert dropped == ['General Manager']
    assert 'under the threshold' in report['changes'][0]['reason']


def test_additions_keep_the_minimum_and_changes_apply_next_run(setup, monkeypatch):
    monkeypatch.setenv('SEARCH_OPT_MIN_TERMS', '5')
    add_jobs('search: Solution Architect', [7] * 30)
    add_jobs('search: General Manager', [1, 2, 1, 1, 2, 1, 1, 2, 1, 1, 2, 1])
    asked = {}

    def suggest(count, active, stats, removed, cfg, locations):
        asked.update(count=count, removed=removed)
        return [{'action': 'add', 'term': 'Enterprise Architect', 'locations': ['Switzerland'],
                 'reason': 'Five of the best jobs were enterprise architects.'}]
    monkeypatch.setattr(so, 'suggest_additions', suggest)
    _, _, report = run()
    assert asked == {'count': 1, 'removed': ['General Manager']}
    assert report['state'] == 'changes' and len(report['changes']) == 2
    text = (setup / 'search_criteria.md').read_text(encoding='utf-8')
    assert 'General Manager' in text, 'nothing changes before the next run'

    _, applied, report = run()
    text = (setup / 'search_criteria.md').read_text(encoding='utf-8')
    assert {c['term'] for c in applied} == {'General Manager', 'Enterprise Architect'}
    assert 'General Manager' not in text
    assert '# Added by the search optimiser\n- Enterprise Architect @ Switzerland' in text
    assert text.index('Enterprise Architect') < text.index('# Search Locations')
    assert (setup / 'search_criteria.md.bak').read_text(encoding='utf-8') == CRITERIA
    assert report['state'] == 'settling'
    from scraper import get_search_criteria
    keywords, _, _ = get_search_criteria()
    assert ('Odoo', ['Switzerland']) in keywords, 'the keep comment is not searched'


def test_a_term_is_dead_only_after_being_watched_long_enough(setup, monkeypatch):
    monkeypatch.setattr(so, 'suggest_additions', lambda *a, **k: [])
    _, _, report = run()
    assert not report['changes'], 'tracked since today: no evidence yet'
    conn = db.get_connection()
    conn.execute("UPDATE search_terms SET added_at = '2000-01-01'")
    conn.commit()
    conn.close()
    _, _, report = run()
    dropped = {c['term'] for c in report['changes']}
    assert 'Fractional CTO' in dropped and 'Odoo' not in dropped
    assert len(dropped) <= 3


def test_marginal_gains_stop_the_changes_and_a_fall_reopens_them(setup):
    conn = db.get_connection()
    # Runs 1-2 at 5.0, a change set at run 3 (+0.05), another at run 5 (+0.05).
    for run_id, grand in enumerate([5.0, 5.0, 5.05, 5.05, 5.1, 5.1], start=1):
        conn.execute("INSERT INTO search_runs (run_id, grand_avg, state) VALUES (?, ?, 'changes')", (run_id, grand))
    for applied in (3, 5):
        conn.execute("INSERT INTO search_term_changes (proposed_run, action, term, reason, status, applied_run) "
                     "VALUES (?, 'drop', 'x', 'r', 'applied', ?)", (applied - 1, applied))
    conn.commit()
    cfg = so.settings()
    state, note = so.state_now(conn, 7, 10, cfg)
    assert state == 'optimal' and '+0.05' in note
    conn.execute("UPDATE search_runs SET state = 'optimal' WHERE run_id = 6")
    for run_id, grand in ((7, 4.4), (8, 4.4)):
        conn.execute("INSERT INTO search_runs (run_id, grand_avg) VALUES (?, ?)", (run_id, grand))
    conn.commit()
    state, note = so.state_now(conn, 9, 10, cfg)
    assert state == 'reopened' and 'fell' in note
    conn.close()


def test_the_grand_average_is_recorded_even_when_off(setup, monkeypatch):
    monkeypatch.delenv('SEARCH_OPTIMIZER')
    _, _, first = run([4.0, 6.0])
    _, _, second = run([6.0, 6.0])
    assert (first['grand_avg'], first['previous']) == (5.0, None)
    assert (second['grand_avg'], second['previous'], second['state']) == (6.0, 5.0, 'off')
    import notifier
    text, html = notifier.grand_average_line(second)
    assert text == 'Grand average of this run: 6.00 over 2 jobs scored, +1.00 since the last run (5.00).'


def test_suggestions_are_checked_before_they_are_proposed(setup, monkeypatch):
    import llm
    seen = {}

    def answer(prompt, schema, task=None, **kw):
        seen.update(task=task, prompt=prompt)
        return {'additions': [
            {'term': 'Solution Architects', 'locations': [], 'reason': 'near-duplicate'},
            {'term': 'General Manager', 'locations': [], 'reason': 'removed lately'},
            {'term': '"Enterprise Architect"', 'locations': ['Switzerland', 'Mars'], 'reason': 'Best jobs.'},
            {'term': 'Architecte SI', 'locations': ['switzerland'], 'reason': 'French titles score well.'},
            {'term': 'One too many', 'locations': [], 'reason': 'x'}]}
    monkeypatch.setattr(llm, 'chat_json', answer)
    active = {so.key(t['term']): t for t in so.read_terms()}
    stats = {k: {'quality': 5.0, 'jobs': 3, 'hits': 0} for k in active}
    out = so.suggest_additions(2, active, stats, ['General Manager'], so.settings(), ['Switzerland', 'Germany'])
    assert seen['task'] == 'writing' and 'Architect: solution and enterprise architecture' in seen['prompt']
    assert [(a['term'], a['locations']) for a in out] == [('Enterprise Architect', ['Switzerland']),
                                                          ('Architecte SI', ['Switzerland'])]
