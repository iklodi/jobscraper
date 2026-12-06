"""The nightly summary email: results first, tables, notes last. No mail is sent."""
import pytest

import db
import notifier


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    monkeypatch.setenv('MIN_PASS_SCORE', '8')
    monkeypatch.setenv('NEAR_MISS_SCORE', '7.5')
    monkeypatch.setenv('DASHBOARD_URL', 'http://localhost:5050')
    monkeypatch.delenv('DASHBOARD_REMOTE_URL', raising=False)
    db.init_db()
    for job_id, title, company, place, score, status, source in (
            ('1', 'Solution Architect', 'Example <Bank>', 'Geneva (Hybrid)', 8.5, 'to_apply', None),
            ('adzuna-2', 'Business Analyst', 'Example AG', 'Bern', 7.6, 'scored', 'adzuna: Business Analyst'),
            ('3', 'Cook', 'Example Hotel', 'Basel', 2.0, 'scored', 'alert: Cook in Switzerland')):
        db.add_job(job_id, title, company, place, 'text', f'https://www.linkedin.com/jobs/view/{job_id}/')
        conn = db.get_connection()
        conn.execute('UPDATE jobs SET score = ?, status = ?, source = ?, work_arrangement = ?, '
                     'estimated_salary = ? WHERE job_id = ?',
                     (score, status, source, 'hybrid', '130k-160k CHF', job_id))
        conn.commit()
        conn.close()


def summary():
    eval_stats = {'score_counts': {8: 1, 7: 1, 2: 1},
                  'recent_backlog': [{'job_id': '1', 'title': 'Solution Architect', 'company': 'Example <Bank>', 'score': 8.5}],
                  'near_misses': [{'job_id': 'adzuna-2', 'title': 'Business Analyst', 'company': 'Example AG', 'score': 7.6}]}
    notes = ['Mode: **full**',
             "⚠️ *Cook in Switzerland*: 1 email(s) listed LinkedIn's maximum of 6 jobs, so some matches were probably left out. Narrow the alert.",
             "⚠️ *PMO in Switzerland*: 1 email(s) listed LinkedIn's maximum of 6 jobs, so some matches were probably left out. Narrow the alert.",
             'Adzuna descriptions: 3 read']
    return notifier.format_summary('5m 2s', {'Architect': 1, 'Business Analyst (Adzuna)': 1, 'PMO': 0},
                                   eval_stats, db.get_status_counts(), notes, run_started='2000-01-01')


def test_results_come_first_and_notes_last(board):
    _, html = summary()
    order = [html.index(h) for h in ('Evaluation stats', 'New on To Do', 'Worth a look',
                                     'Where the new jobs came from', 'The board', 'Run notes')]
    assert order == sorted(order)


def test_jobs_show_place_pay_and_are_escaped(board):
    text, html = summary()
    assert 'Geneva (Hybrid)' in html and '130k-160k CHF' in html
    assert 'Geneva (Hybrid) · hybrid' not in html, 'the arrangement is not repeated'
    assert 'Example &lt;Bank&gt;' in html and 'Example <Bank>' not in html
    assert 'Solution Architect - Example <Bank> (Geneva (Hybrid))' in text


def test_sources_and_searches_are_tables(board):
    _, html = summary()
    assert 'LinkedIn search' in html and 'Adzuna' in html and 'LinkedIn alerts' in html
    assert 'Nothing new from:</b> PMO' in html


def test_capped_alerts_are_one_line(board):
    text, html = summary()
    assert html.count('6-job maximum') == 1
    assert 'Cook in Switzerland, PMO in Switzerland' in html
    assert 'Mode:' not in html and 'full mode' in html


def test_new_jobs_are_counted_from_the_database(board):
    text, _ = summary()
    assert text.splitlines()[2].startswith('3 new jobs, 3 scored, 1 new on To Do, 1 worth a look')


def test_the_score_chart_is_cut_at_the_configured_marks(board):
    rows = notifier._score_rows([9.2, 8.5, 8.49, 8.0, 7.99, 3, 1], 8.5, 8)
    assert rows == [('8.5–10', 2, notifier.PASS_COLOUR), ('8–8.49', 2, notifier.NEAR_COLOUR),
                    ('1–7.99', 3, notifier.LOW_COLOUR)]
    assert [label for label, _, _ in notifier._score_rows([9], 8, 8)] == ['8–10', '1–7.99']
