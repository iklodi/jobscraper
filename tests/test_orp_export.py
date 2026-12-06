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


# --- the general export (exports.py) ----------------------------------------

import exports


def test_periods():
    assert exports.period({'type': 'month', 'month': '2026-12'}) == ('2026-12-01', '2027-01-01', '2026-12')
    assert exports.period({'type': 'year', 'year': '2026'}) == ('2026-01-01', '2027-01-01', '2026')
    assert exports.period({'type': 'dates', 'start': '2026-11-02', 'end': '2026-11-30'}) == \
        ('2026-11-02', '2026-12-01', '2026-11-02_2026-11-30')
    for bad in ({'type': 'dates', 'start': '2026-11-30', 'end': '2026-11-02'}, {'type': 'month', 'month': ''},
                {'type': 'year', 'year': 'x'}, {'type': 'week'}, None):
        with pytest.raises(ValueError):
            exports.period(bad)


def test_full_format_has_every_field(board):
    path, add, _ = board
    add('a1', 'applied', '2026-11-02 10:00:00', description='Taux: 60%. Contact: jane.doe@example.org')
    add('a2', 'applied', '2026-12-02 10:00:00')
    summary = exports.export('full', {'type': 'month', 'month': '2026-11'}, db_file=path)
    assert summary['path'].endswith('exports/2026-11_full.csv') and summary['rows'] == 1
    row = rows_of(summary['path'])[0]
    assert list(row)[:6] == ['applied_date', 'job_id', 'title', 'company', 'location', 'status']
    assert list(row)[-1] == 'description'                      # long texts last
    assert set(exports.job_columns(path)) <= set(row)
    assert (row['applied_date'], row['town'], row['workload']) == ('2026-11-02', 'Sion', orp_export.PART_TIME)
    assert row['contact_email'] == 'jane.doe@example.org'


def test_custom_format_keeps_only_the_chosen_fields(board):
    path, add, _ = board
    add('a1', 'applied', '2026-03-02 10:00:00')
    add('a2', 'applied', '2026-11-02 10:00:00')
    summary = exports.export('custom', {'type': 'year', 'year': 2026}, ['company', 'applied_date', 'nonsense'],
                             db_file=path)
    rows = rows_of(summary['path'])
    assert [list(r) for r in rows] == [['applied_date', 'company']] * 2      # the full format's order
    assert summary['path'].endswith('2026_custom.csv')
    with pytest.raises(ValueError):
        exports.export('custom', {'type': 'year', 'year': 2026}, ['nonsense'], db_file=path)


def test_orp_format_for_a_range_of_days_includes_both(board):
    path, add, _ = board
    add('a1', 'applied', '2026-11-02 00:00:01')
    add('a2', 'applied', '2026-11-10 23:59:00')
    add('a3', 'applied', '2026-11-11 00:00:01')
    summary = exports.export('orp', {'type': 'dates', 'start': '2026-11-02', 'end': '2026-11-10'}, db_file=path)
    assert [r['job_id'] for r in rows_of(summary['path'])] == ['a1', 'a2']
    assert summary['path'].endswith('orp/2026-11-02_2026-11-10.csv') and 'instructions' in summary


def test_unknown_format_is_refused(board):
    with pytest.raises(ValueError):
        exports.export('pdf', {'type': 'year', 'year': 2026}, db_file=board[0])


def test_jobs_named_by_the_board_whatever_their_status(board):
    path, add, _ = board
    add('a1', 'applied', '2026-11-02 10:00:00')
    add('a2', 'declined', '2026-10-02 10:00:00')
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO jobs (job_id, title, company, location, status) VALUES "
                 "('t1', 'Architect', 'Example AG', 'Sion, Switzerland', 'to_apply')")
    conn.commit()
    spec = {'type': 'jobs', 'ids': ['t1', 'a1', 'a2', 'gone'], 'label': 'All-Filtered'}
    summary = exports.export('full', spec, db_file=path)
    rows = rows_of(summary['path'])
    assert [(r['job_id'], r['applied_date']) for r in rows] == \
        [('a2', '2026-10-02'), ('a1', '2026-11-02'), ('t1', '')]        # applied first, by date
    assert summary['path'].endswith('exports/all-filtered_full.csv')
    orp = exports.export('orp', spec, db_file=path)                     # a proof needs the date applied
    assert [r['job_id'] for r in rows_of(orp['path'])] == ['a2', 'a1'] and orp['never_applied'] == 1
    for bad in ({'type': 'jobs', 'ids': []}, {'type': 'jobs'}):
        with pytest.raises(ValueError):
            exports.export('full', bad, db_file=path)


def test_a_label_cannot_leave_the_export_folder(board):
    path, add, _ = board
    add('a1', 'applied', '2026-11-02 10:00:00')
    summary = exports.export('full', {'type': 'jobs', 'ids': ['a1'], 'label': '../../x'}, db_file=path)
    assert summary['path'].endswith('exports/x_full.csv')


def test_named_jobs_narrowed_to_a_period(board):
    path, add, _ = board
    add('a1', 'applied', '2026-11-02 10:00:00')
    add('a2', 'declined', '2026-11-30 23:59:00')
    add('a3', 'applied', '2026-12-01 08:00:00')
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO jobs (job_id, title, company, status) VALUES ('t1', 'Architect', 'Example AG', 'to_apply')")
    conn.commit()
    spec = {'type': 'jobs', 'ids': ['a1', 'a2', 'a3', 't1'], 'label': 'applied+declined',
            'period': {'type': 'month', 'month': '2026-11'}}
    full = exports.export('full', spec, db_file=path)
    assert [r['job_id'] for r in rows_of(full['path'])] == ['a1', 'a2']       # never applied: not in a period
    assert full['path'].endswith('exports/applied-declined_2026-11_full.csv')
    orp = exports.export('orp', spec, db_file=path)
    assert orp['path'].endswith('orp/2026-11.csv') and orp['rows'] == 2      # the month's own file
    with pytest.raises(ValueError):
        exports.export('full', {**spec, 'period': {'type': 'week'}}, db_file=path)
