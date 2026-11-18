"""Job-Room source: planning, title filter, storing and reading adverts. No network."""
import types

import pytest

import db
import jobroom


def advert(id_, title, company='Example AG', city='Lausanne', canton='VD', text='Short excerpt.',
           form='https://careers.example.com/apply/1'):
    return {'jobAdvertisement': {'id': id_, 'jobContent': {
        'jobDescriptions': [{'languageIsoCode': 'de', 'title': title + ' (de)', 'description': text},
                            {'languageIsoCode': 'en', 'title': title, 'description': text}],
        'company': {'name': company}, 'location': {'city': city, 'cantonCode': canton},
        'applyChannel': {'formUrl': form}, 'externalUrl': None}}}


class Session:
    def __init__(self, results, detail=None, status=200):
        self.results, self.detail, self.status, self.posts, self.gets = results, detail, status, [], []

    def post(self, url, params=None, json=None, headers=None, timeout=None):
        self.posts.append((params, json))
        return types.SimpleNamespace(status_code=self.status, ok=self.status < 400, json=lambda: self.results)

    def get(self, url, headers=None, timeout=None):
        self.gets.append(url)
        status = self.status
        return types.SimpleNamespace(status_code=status, ok=status < 400, json=lambda: self.detail)


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    db.init_db()


def test_off_unless_enabled(monkeypatch):
    assert not jobroom.configured()
    monkeypatch.setenv('JOBROOM_ENABLED', '1')
    assert jobroom.configured()


def test_keywords_only_for_other_countries_are_skipped():
    searches, skipped = jobroom.plan_searches(
        [('Business Analyst', []), ('Data Architect', ['Germany']), ('PMO', ['Geneva', 'France'])],
        ['Switzerland'])
    assert searches == ['Business Analyst', 'PMO'] and skipped == ['Data Architect']


def test_only_matching_titles_are_stored_with_the_employer_form(board):
    session = Session([advert('a-1', 'Senior Business Analyst'), advert('a-2', 'Cook')])
    stats, notes = jobroom.ingest(([('Business Analyst', [])], ['Switzerland'], []),
                                  session=session, sleep=lambda s: None)
    assert stats == {'Business Analyst (Job-Room)': 1}
    params, body = session.posts[0]
    assert body['keywords'] == ['Business Analyst'] and body['onlineSince'] == jobroom.FIRST_RUN_DAYS
    conn = db.get_connection()
    row = conn.execute('SELECT title, company, location, link, apply_url, source, snippet, status '
                       'FROM jobs WHERE job_id = ?', ('jobroom-a-1',)).fetchone()
    conn.close()
    assert row == ('Senior Business Analyst', 'Example AG', 'Lausanne (VD)',
                   'https://www.job-room.ch/job-search/a-1', 'https://careers.example.com/apply/1',
                   'job-room: Business Analyst', 'Short excerpt.', 'new'), 'English title preferred'
    again, _ = jobroom.ingest(([('Business Analyst', [])], ['Switzerland'], []),
                              session=session, sleep=lambda s: None)
    assert again == {'Business Analyst (Job-Room)': 0}


def test_a_refusal_stops_the_run(board):
    stats, notes = jobroom.ingest(([('A', []), ('B', [])], ['Switzerland'], []),
                                  session=Session([], status=403), sleep=lambda s: None)
    assert any('refused' in n for n in notes)


def test_full_adverts_are_read_and_closed_ones_retired(board):
    jobroom.store(jobroom.summary(advert('a-1', 'Business Analyst')), 'Business Analyst')
    long_text = '**About us**\n\n' + 'We build things. ' * 30
    stats = jobroom.fetch_descriptions(session=Session(None, detail=advert('a-1', 'Business Analyst', text=long_text)),
                                       sleep=lambda s: None)
    assert stats['fetched'] == 1 and stats['pending'] == 0
    conn = db.get_connection()
    assert conn.execute("SELECT description FROM jobs WHERE job_id = 'jobroom-a-1'").fetchone()[0].startswith('**About us**')
    conn.close()

    jobroom.store(jobroom.summary(advert('a-2', 'Data Architect', company='Other SA')), 'Data Architect')
    stats = jobroom.fetch_descriptions(session=Session(None, status=404), sleep=lambda s: None)
    assert stats['closed'] == 1


def test_logged_out_linkedin_fetcher_leaves_job_room_jobs_alone(board):
    import public_jobs
    jobroom.store(jobroom.summary(advert('a-1', 'Business Analyst')), 'Business Analyst')
    assert public_jobs.pending_jobs(10) == []


def test_search_highlights_and_bare_addresses_are_cleaned():
    job = jobroom.summary(advert('a-1', 'Senior <em>Business</em> <em>Analyst</em>', form='www.example.ch/job/1'))
    assert job['title'] == 'Senior Business Analyst'
    assert job['apply_url'] == 'https://www.example.ch/job/1'
