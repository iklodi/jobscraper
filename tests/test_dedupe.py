"""One advert from several sources is one job (dedupe.py)."""
import pytest

import db
import dedupe


@pytest.fixture
def jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    db.init_db()

    def add(job_id, title, company, status):
        db.add_job(job_id, title, company, '', 'text', 'x')
        db.update_job_status(job_id, status)
    return add


@pytest.mark.parametrize('a, b', [('Example Switzerland', 'Example'), ('Example Switzerland AG', 'Example'),
                                  ('Example (Schweiz) AG', 'Example'), ('Groupe Example', 'Example SA'),
                                  ('Example Long Name & Partners', 'ELN Switzerland')])
def test_one_employer_under_several_names(a, b, monkeypatch):
    monkeypatch.setenv('COMPANY_ALIASES', 'Example Long Name Partners=ELN')
    assert dedupe.same_company(a, b)


def test_different_employers_stay_apart():
    assert not dedupe.same_company('Swiss Re', 'Swiss Life')
    assert not dedupe.same_company('Example AG', 'Other AG')


def test_an_alert_copy_of_an_adzuna_job_is_listed(jobs):
    jobs('adzuna-1', 'Manager / Senior Manager - Data - AI Platforms', 'Example', 'applied')
    assert dedupe.already_listed('Manager / Senior Manager – Data - AI Platforms',
                                 'Example Switzerland')


def test_alerts_skip_a_job_already_on_the_board(jobs):
    import alerts
    jobs('adzuna-1', 'AI Architect', 'Example AG', 'to_apply')
    added = alerts.store_jobs('x', [{'job_id': '4000000009', 'title': 'AI Architect',
                                     'company': 'Example', 'location': '', 'link': 'l'}])
    assert added == 0 and not db.job_exists('4000000009')


def status(job_id):
    return db.get_job_status(job_id)


def test_sweep_keeps_the_copy_furthest_along(jobs):
    jobs('adzuna-1', 'AI Architect', 'Example', 'applied')
    jobs('4000000001', 'AI Architect', 'Example Switzerland', 'easy_apply')   # applied already
    jobs('4000000002', 'AI Architect', 'Example AG', 'new')                   # waiting
    jobs('4000000003', 'Data Lead', 'Example', 'approved')
    jobs('4000000004', 'Data Lead', 'Example', 'easy_apply')                  # no application yet
    moved = dict(dedupe.sweep())
    assert moved == {'4000000001': 'adzuna-1', '4000000002': 'adzuna-1'}
    assert status('4000000001') == 'rejected' and status('4000000002') == 'rejected'
    assert status('4000000003') == 'approved' and status('4000000004') == 'easy_apply'
    conn = db.get_connection()
    note = conn.execute("SELECT note FROM job_history WHERE job_id = '4000000001' "
                        "AND new_status = 'rejected'").fetchone()[0]
    conn.close()
    assert note == 'Duplicate of #adzuna-1'


def test_dry_run_moves_nothing(jobs):
    jobs('1', 'AI Architect', 'Example', 'to_apply')
    jobs('2', 'AI Architect', 'Example', 'new')
    assert dedupe.sweep(dry_run=True) == [('2', '1')]
    assert status('2') == 'new'


def test_a_company_matches_its_short_form_however_it_is_written():
    full = 'International Example Federation (IEF)'
    for other in ('IEF (International Example Federation)', 'IEF',
                  'International Example Federation', 'IEF - International Example Federation'):
        assert dedupe.same_company(full, other), other
        assert dedupe.same_company(other, full), other
    assert not dedupe.same_company(full, 'Example Air (EXA)')
    assert not dedupe.same_company('Example (AB)', 'Other (AB)'), 'two letters are too few to go on'
    assert not dedupe.same_company('', 'IEF')


def recruiter_job(job_id, title, company, location, status, score, created='2026-01-10 03:00:00', flag=1):
    db.add_job(job_id, title, company, location, 'text', 'x')
    db.update_job_status(job_id, status)
    conn = db.get_connection()
    conn.execute('UPDATE jobs SET is_recruiter = ?, score = ?, created_at = ? WHERE job_id = ?',
                 (flag, score, created, job_id))
    conn.commit()
    conn.close()


def test_one_mandate_through_two_recruiters_keeps_the_better_copy(jobs):
    title = 'Solution Architect Customer Platforms'
    recruiter_job('1', title, 'Example Staffing AG', 'Bern (BE)', 'to_apply', 8.6)
    recruiter_job('2', 'Solution Architect - Customer Platforms (m/w/d)', 'Other Recruiting', 'Bern',
                  'to_apply', 8.8)
    recruiter_job('3', title, 'Third Agency', 'Zurich', 'to_apply', 9.0)                 # another place
    recruiter_job('4', title, 'Employer AG', 'Bern', 'to_apply', 9.5, flag=0)            # not a recruiter
    recruiter_job('5', title, 'Late Agency', 'Bern', 'to_apply', 7.5, created='2026-06-01 03:00:00')
    assert dedupe.sweep_recruiters(dry_run=True) == [('1', '2')]
    assert dedupe.sweep_recruiters() == [('1', '2')]
    assert [status(i) for i in '12345'] == ['rejected', 'to_apply', 'to_apply', 'to_apply', 'to_apply']
    conn = db.get_connection()
    note = conn.execute("SELECT note FROM job_history WHERE job_id = '1' AND new_status = 'rejected'").fetchone()[0]
    conn.close()
    assert note == 'Same mandate via another recruiter: #2'


def test_recruiter_copies_follow_the_copy_applied_to(jobs):
    recruiter_job('1', 'Senior Integration Architect', 'Example Staffing', 'Basel', 'applied', 7.0)
    recruiter_job('2', 'Senior Integration Architect', 'Other Recruiting', 'Basel', 'approved', 9.0)
    recruiter_job('3', 'Project Manager', 'Example Staffing', 'Basel', 'to_apply', 8.0)   # too common a title
    recruiter_job('4', 'Project Manager', 'Other Recruiting', 'Basel', 'to_apply', 8.5)
    assert dedupe.sweep_recruiters() == [('2', '1')]
    assert status('3') == 'to_apply' and status('4') == 'to_apply'


def test_sweep_joins_a_relisters_copy_to_the_employers(jobs):
    jobs('adzuna-1', 'Product Owner / Project Lead', 'Example AG', 'to_apply')
    jobs('jobroom-1', 'Product Owner / Project Lead', 'Jobup', 'approved')
    jobs('adzuna-2', 'Data Lead', 'Example AG', 'to_apply')      # two employers: whose is it?
    jobs('adzuna-3', 'Data Lead', 'Other AG', 'to_apply')
    jobs('jobroom-2', 'Data Lead', 'jobs.ch', 'new')
    assert dedupe.sweep() == [('adzuna-1', 'jobroom-1')]
    assert status('adzuna-1') == 'rejected' and status('jobroom-2') == 'new'
