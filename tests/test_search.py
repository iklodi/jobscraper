"""Board search: folding, places, typos, query syntax and filters. No network."""
import datetime

import pytest

import db
import search


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    monkeypatch.delenv('COMPANY_ALIASES', raising=False)
    db.init_db()
    search.forget()
    old = (datetime.datetime.now() - datetime.timedelta(days=60)).isoformat(sep=' ')

    def add(job_id, title, company, location, description='', status='to_apply', score=8.0, **extra):
        db.add_job(job_id, title, company, location, description, f'https://example.com/{job_id}')
        conn = db.get_connection()
        columns = {'status': status, 'score': score, **extra}
        conn.execute(f"UPDATE jobs SET {', '.join(k + ' = ?' for k in columns)} WHERE job_id = ?",
                     (*columns.values(), job_id))
        conn.commit()
        conn.close()

    add('1', 'Business Analyst', 'Nestlé SA', 'Vevey, Switzerland', 'Work on SAP S/4 for the supply chain.')
    add('2', 'Solution Architect', 'Example Bank', 'Genève (GE)', 'Design the AI platform.', status='applied',
        work_arrangement='hybrid', salary_annual=150000)
    add('3', 'Data Engineer', 'Example Recruiting Partners', 'Zürich', 'Our client, an insurer.',
        is_recruiter=1, score=6.0, status='scored')
    add('4', 'Product Owner', 'Example Retail', 'Lausanne', 'Catalyst for change. Email us.',
        status='rejected', created_at=old)
    add('adzuna-5', 'Projektleiter', 'Example AG', 'Basel', 'Strasse 1', source='adzuna: PMO', status='new', score=None)
    conn = db.get_connection()
    conn.execute("INSERT INTO job_history (job_id, event_type, note, created_at) VALUES "
                 "('2', 'note_added', 'First interview booked with the hiring manager', '2026-11-01')")
    conn.commit()
    conn.close()
    yield
    search.forget()


def ids(query, **filters):
    args = {k: str(v) for k, v in filters.items()}
    return sorted(j for j, _ in search.search(query, search.read_filters(args))['ids'])


def test_accents_and_case_are_ignored(board):
    assert ids('nestle') == ['1']
    assert ids('NESTLÉ') == ['1']
    assert ids('geneve') == ['2']
    assert ids('straße') == ['adzuna-5']


def test_a_place_finds_its_other_names(board):
    assert ids('Geneva') == ['2']
    assert ids('Genf') == ['2']
    assert ids('zuerich') == ['3']
    assert ids('Zurich') == ['3']


def test_a_word_matches_at_the_start_of_words_only(board):
    assert ids('analyst') == ['1']
    assert ids('ai') == ['2'], '"AI" is not found inside "email" or "Catalyst"'


def test_an_unknown_word_tries_similar_spellings(board):
    result = search.search('Lausane', search.read_filters({'archived': '1'}))
    assert [j for j, _ in result['ids']] == ['4']
    assert result['ids'][0][1]['similar'] is True
    assert any('lausanne' in n for n in result['notes'])
    assert ids('Basle') == ['adzuna-5'], 'Basle is another name of Basel, not a typo'


def test_phrases_or_not_and_fields(board):
    assert ids('"solution architect"') == ['2']
    assert ids('"architect solution"') == []
    assert ids('analyst OR architect') == ['1', '2']
    assert ids('example -recruiting') == ['2', 'adzuna-5']
    assert ids('company:example') == ['2', '3', 'adzuna-5']
    assert ids('title:example') == []
    assert ids('text:sap') == ['1']
    assert ids('notes:interview') == ['2']


def test_archived_jobs_only_when_asked(board):
    assert ids('product owner') == []
    assert ids('product owner', archived=1) == ['4']


def test_a_job_id_finds_the_job_even_when_archived(board):
    assert '4' in ids('4')                              # with whatever mentions a 4
    assert '4' in ids('#4')
    assert ids('4', columns='applied') == []            # the other filters still apply


def test_filters_alone_or_with_text(board):
    assert ids('', columns='applied') == ['2']
    assert ids('', columns='rejected') == ['3'], 'scored jobs are in Discarded'
    assert ids('', min_score=7) == ['1', '2']
    assert ids('', sources='adzuna') == ['adzuna-5']
    assert ids('', recruiter='recruiter') == ['3']
    assert ids('', arrangement='hybrid', min_salary=100000) == ['2']
    assert ids('example', columns='new,applied') == ['2', 'adzuna-5']


def test_snippets_mark_the_match_and_escape_the_rest():
    terms, _ = search.compile_query('sap', set())
    html = search.snippet('Uses <b>SAP</b> & more', terms[0])
    assert html == 'Uses &lt;b&gt;<mark>SAP</mark>&lt;/b&gt; &amp; more'


def test_the_card_says_where_a_hidden_match_is(board):
    match = dict(search.search('interview', search.read_filters({}))['ids'])['2']
    assert match['fields'] == ['notes'] and '<mark>interview</mark>' in match['snippet']
