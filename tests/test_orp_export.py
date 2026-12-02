"""A month's applications, exported for the unemployment office."""
import csv
import sqlite3

import pytest

import orp_export


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setenv('CVS_DIR', str(tmp_path / 'cvs'))
    monkeypatch.setenv('HOME_COUNTRY', 'Switzerland')
    path = str(tmp_path / 'jobs.db')
    conn = sqlite3.connect(path)
    conn.execute('''CREATE TABLE jobs (job_id TEXT PRIMARY KEY, title TEXT, company TEXT, location TEXT,
        description TEXT, link TEXT, status TEXT, is_recruiter BOOLEAN, hiring_manager_name TEXT,
        apply_url TEXT, country TEXT, application_notes TEXT)''')
    conn.execute('''CREATE TABLE job_history (job_id TEXT, event_type TEXT, old_status TEXT,
        new_status TEXT, note TEXT, created_at TIMESTAMP)''')

    def add(job_id, status, applied, title='Enterprise Architect', location='Sion, Switzerland',
            description='', interviewed=False, **more):
        fields = {'job_id': job_id, 'title': title, 'company': 'Example AG', 'location': location,
                  'description': description, 'link': f'https://jobs.example.com/{job_id}',
                  'status': status, **more}
        conn.execute(f"INSERT INTO jobs ({', '.join(fields)}) VALUES ({', '.join('?' * len(fields))})",
                     list(fields.values()))
        conn.execute("INSERT INTO job_history VALUES (?, 'status_change', 'approved', 'applied', NULL, ?)",
                     (job_id, applied))
        if interviewed:
            conn.execute("INSERT INTO job_history VALUES (?, 'status_change', 'applied', 'interviewing', "
                         "NULL, ?)", (job_id, applied))
        conn.commit()
    return path, add, tmp_path / 'cvs'


def rows_of(path):
    with open(path, encoding='utf-8-sig', newline='') as f:
        return list(csv.DictReader(f))


def test_only_the_months_applications_with_the_forms_values(board):
    path, add, _ = board
    add('a1', 'applied', '2026-11-02 10:00:00')
    add('a2', 'declined', '2026-11-30 23:10:00', interviewed=True, hiring_manager_name='Jane Doe',
        application_notes='Another candidate matched the role more closely.')
    add('a3', 'applied', '2026-12-01 00:05:00')
    add('a4', 'applied', '2026-10-31 22:00:00')
    summary = orp_export.export('2026-11', path)
    rows = rows_of(summary['path'])
    assert [r['job_id'] for r in rows] == ['a1', 'a2']
    first, second = rows
    assert first['date'] == '02.11.2026' and first['method'] == 'Par voie électronique'
    assert (first['town'], first['country']) == ('Sion', 'Suisse')
    assert (first['result'], first['interview'], first['orp_assignment']) == ('En suspens', '', 'Non')
    assert first['link'] == 'https://jobs.example.com/a1'
    assert (second['result'], second['interview']) == ('Réponse négative', 'oui')
    assert second['contact_person'] == 'Jane Doe'
    assert second['rejection_reason'] == 'Another candidate matched the role more closely.'
    assert first['rejection_reason'] == ''
    assert summary['rows'] == 2


def test_a_second_export_keeps_what_was_entered(board):
    path, add, _ = board
    add('a1', 'applied', '2026-11-02 10:00:00')
    out = orp_export.export('2026-11', path)['path']
    rows = rows_of(out)
    rows[0]['orp_status'] = 'saved 2026-12-03 09:00'
    with open(out, 'w', encoding='utf-8-sig', newline='') as f:
        writer = csv.DictWriter(f, fieldnames=orp_export.COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    add('a2', 'applied', '2026-11-05 10:00:00')
    summary = orp_export.export('2026-11', path)
    assert [r['orp_status'] for r in rows_of(out)] == ['saved 2026-12-03 09:00', '']
    assert summary['already_entered'] == 1


def test_the_address_comes_from_the_letter(board):
    path, add, cvs = board
    add('a1', 'applied', '2026-11-02 10:00:00', location='Fully remote')
    folder = cvs / 'applications' / '20261102_Example_a1'
    folder.mkdir(parents=True)
    (folder / '20261102_Example_CoverLetter.md').write_text(
        'Madame Jane Doe\nExample SA\nRue du Lac 12\n1950 Sion\n\nSion, le 2 novembre 2026\n\nMadame Doe,\n',
        encoding='utf-8')
    row = rows_of(orp_export.export('2026-11', path)['path'])[0]
    assert (row['street'], row['street_no'], row['postcode'], row['town']) == ('Rue du Lac', '12', '1950', 'Sion')


def test_an_older_letter_gives_town_and_country(board):
    path, add, cvs = board
    add('a1', 'applied', '2026-11-02 10:00:00', location='EMEA (Remote)')
    folder = cvs / 'applications' / '20261102_Example_a1'
    folder.mkdir(parents=True)
    (folder / '20261102_Example_CoverLetter.md').write_text(
        'Example Hiring Team\nMadrid, Spain\n02.11.2026\nDear Hiring Manager,\n', encoding='utf-8')
    row = rows_of(orp_export.export('2026-11', path)['path'])[0]
    assert (row['town'], row['country']) == ('Madrid', 'Espagne')


def test_no_town_is_said_not_guessed(board):
    path, add, _ = board
    add('a1', 'applied', '2026-11-02 10:00:00', location='Switzerland (Remote)')
    summary = orp_export.export('2026-11', path)
    row = rows_of(summary['path'])[0]
    assert row['town'] == '' and 'no town' in row['notes'] and summary['without_town'] == 1


@pytest.mark.parametrize('title, description, expected', [
    ('Architect 80-100%', '', orp_export.FULL_TIME),
    ('Architect 60%', '', orp_export.PART_TIME),
    ('Architect', "Taux d'occupation : 50 à 80%", orp_export.PART_TIME),
    ('Architect', 'Up to 20% travel. A 30% bonus.', orp_export.FULL_TIME),
    ('Architecte à temps partiel', '', orp_export.PART_TIME),
    ('Architect', '', orp_export.FULL_TIME),
])
def test_workload(title, description, expected):
    assert orp_export.workload(title, description) == expected


def test_contact_details_from_the_advert():
    text = 'Questions: jane.doe@example.org, +41 12 345 67 89. Do not write to noreply@jobs.example.net'
    assert orp_export.contact_details(text) == ('jane.doe@example.org', '+41 12 345 67 89')
    assert orp_export.contact_details('No contact given.') == ('', '')


def test_long_fields_fit_the_form(board):
    path, add, _ = board
    add('a1', 'applied', '2026-11-02 10:00:00', title='Architect ' * 30)
    row = rows_of(orp_export.export('2026-11', path)['path'])[0]
    assert len(row['position']) <= orp_export.FIELD_LIMIT


def test_a_bad_month_is_refused(board):
    with pytest.raises(ValueError):
        orp_export.export('November', board[0])


def test_no_reason_given_is_left_empty():
    assert orp_export.rejection_reason({'application_notes': 'No reason given'}) == ''
    assert orp_export.rejection_reason({'application_notes': None}) == ''
