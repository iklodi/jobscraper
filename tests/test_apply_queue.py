"""Fill Now / Apply Now queue: one applier run works through every job
clicked, whenever it was clicked. The applier is stubbed: no browser."""

import asyncio
import threading

import pytest

import applier
import db


@pytest.fixture
def dashboard(tmp_path, monkeypatch):
    import app as dashboard
    path = str(tmp_path / 'jobs.db')
    monkeypatch.setattr(db, 'DB_FILE', path)
    monkeypatch.setattr(dashboard, 'DB_FILE', path)
    db.init_db()
    for job_id in ('1', '2', '3'):
        db.add_job(job_id, 'Role', 'Example AG', '', 'text', 'x')
        db.update_job_status(job_id, 'approved')
    monkeypatch.setattr(dashboard, 'APPLY_QUEUE', [])
    monkeypatch.setattr(dashboard, 'apply_active', False)
    monkeypatch.setattr(dashboard, 'apply_thread', None)
    monkeypatch.setattr(applier, 'submit_blocked_by_profile', lambda *a: False)
    monkeypatch.setattr('importlib.reload', lambda module: module)
    monkeypatch.setattr(dashboard.progress_tracker, 'clear_status', lambda: None)
    monkeypatch.setattr(dashboard.progress_tracker, 'set_result', lambda *a: None)
    return dashboard


def test_a_job_clicked_while_the_applier_runs_is_picked_up_after_the_first(dashboard, monkeypatch):
    first_taken, release, seen = threading.Event(), threading.Event(), []

    async def run_applications(queue=None, **kw):
        while True:
            items = queue()
            if not items:
                items = queue(final=True)
                if not items:
                    return
            for job_id, submit, batch in items:
                seen.append((job_id, submit))
                if job_id == '1':
                    first_taken.set()
                    release.wait(5)             # the first form is being filled
    monkeypatch.setattr(applier, 'run_applications', run_applications)
    client = dashboard.app.test_client()

    assert client.post('/api/apply', json={'job_ids': ['1'], 'submit': False}).get_json()['status'] == 'started'
    assert first_taken.wait(5)
    second = client.post('/api/apply', json={'job_ids': ['2']}).get_json()
    assert second == {'status': 'queued', 'queued': 1, 'ahead': 0}, 'no second run, no "busy"'
    assert client.post('/api/apply', json={'job_ids': ['2']}).get_json()['status'] == 'already_queued'
    jobs = {j['job_id']: j for j in client.get('/api/jobs').get_json()}
    assert jobs['2']['apply_queued'] and not jobs['3']['apply_queued']
    release.set()
    dashboard.apply_thread.join(5)
    assert seen == [('1', False), ('2', True)], 'one run, each job with its own Fill/Apply choice'
    assert not dashboard.apply_active and not dashboard.APPLY_QUEUE

    # The run has ended: the next click starts a new one.
    seen.clear()
    assert client.post('/api/apply', json={'job_ids': ['3']}).get_json()['status'] == 'started'
    dashboard.apply_thread.join(5)
    assert seen == [('3', True)]


def test_a_failed_run_lets_the_queue_go(dashboard, monkeypatch):
    async def run_applications(queue=None, **kw):
        queue()
        raise RuntimeError('profile in use')
    monkeypatch.setattr(applier, 'run_applications', run_applications)
    client = dashboard.app.test_client()
    client.post('/api/apply', json={'job_ids': ['1']})
    dashboard.apply_thread.join(5)
    assert not dashboard.apply_active
    assert client.post('/api/apply', json={'job_ids': ['2']}).get_json()['status'] == 'started'
    dashboard.apply_thread.join(5)


def test_the_applier_ends_the_queue_when_there_is_nothing_to_do(monkeypatch):
    calls = []
    monkeypatch.setattr(applier, 'acquire_run_lock', lambda: True)
    monkeypatch.setattr(applier, 'release_run_lock', lambda: None)
    monkeypatch.setattr(applier, 'load_profile', lambda: {})
    monkeypatch.setattr(applier, 'get_gemini_client', lambda: None)
    monkeypatch.setattr(applier.llm, 'configured', lambda *a: True)
    monkeypatch.setattr(applier.db, 'init_db', lambda: None)

    def queue(final=False, discard=False):
        calls.append(final)
        return []
    assert asyncio.run(applier.run_applications(queue=queue)) == []
    assert calls == [False, True], 'asked once, then told the dashboard it is ending'


class FakeTab:
    def __init__(self, browser):
        self.browser, self.url = browser, 'about:blank'

    async def close(self):
        if self in self.browser.pages:
            self.browser.pages.remove(self)

    async def evaluate(self, script):
        return '0'


class FakeBrowser:
    def __init__(self):
        self.pages = [FakeTab(self)]

    async def new_page(self):
        tab = FakeTab(self)
        self.pages.append(tab)
        return tab

    async def close(self):
        self.pages.clear()


class FakePlaywright:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


@pytest.fixture
def fake_run(tmp_path, monkeypatch):
    """The applier's run loop around a fake browser: returns the browsers launched."""
    path = str(tmp_path / 'jobs.db')
    monkeypatch.setattr(db, 'DB_FILE', path)
    db.init_db()
    for job_id in ('1', '2'):
        db.add_job(job_id, 'Role', f'Company {job_id}', '', 'text', 'x')
        db.update_job_status(job_id, 'approved')
    for name, value in (('acquire_run_lock', lambda: True), ('release_run_lock', lambda: None),
                        ('load_profile', lambda: {}), ('get_gemini_client', lambda: None),
                        ('release_profile_lock', lambda d: True), ('safe_mode', lambda: True),
                        ('available_memory_mb', lambda: None), ('async_playwright', FakePlaywright),
                        ('_notify', lambda *a, **k: None)):
        monkeypatch.setattr(applier, name, value)
    monkeypatch.setattr(applier.llm, 'configured', lambda *a: True)
    for name in ('set_status', 'set_result'):
        monkeypatch.setattr(applier.progress_tracker, name, lambda *a, **k: None)
    monkeypatch.setattr(applier.progress_tracker, 'clear_status', lambda: None)
    monkeypatch.setattr(applier.progress_tracker, 'is_stop_requested', lambda: False)
    browsers = []

    async def launch(p, **kw):
        browsers.append(FakeBrowser())
        return browsers[-1]
    monkeypatch.setattr(applier.mode, 'open_employer_session', launch)

    async def no_pause(*a, **k):
        pass
    monkeypatch.setattr(applier, 'pause', no_pause)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(applier.asyncio, 'sleep', lambda s: real_sleep(0))
    return browsers


def test_a_login_wall_pauses_the_job_until_continue(fake_run, monkeypatch):
    calls = []

    async def process_job(page, client, profile, job, submit, resume_page=None, login_pause=None):
        calls.append((job[0], resume_page is page))
        if resume_page is None:
            login_pause['page'] = page
            return 'login_needed', 'The employer wants a sign-in.'
        return 'ready_to_submit', 'filled after the login'
    monkeypatch.setattr(applier, 'process_job', process_job)
    queue_items = [[('1', False, False)]]
    polls = {'n': 0}
    seen = {}

    def queue(final=False, discard=False):
        polls['n'] += 1
        if polls['n'] == 4:
            seen['paused'] = (set(applier.WAITING_LOGIN), db.get_job_status('1'))
            queue_items.append([('1', None, False, True)])          # Continue pressed
        if polls['n'] == 9:
            fake_run[0].pages[1:] = []                               # form sent, tab closed
        return queue_items.pop(0) if queue_items else []
    results = asyncio.run(applier.run_applications(queue=queue))
    assert seen['paused'] == ({'1'}, 'approved'), 'paused, the job still in Approved'
    assert calls == [('1', False), ('1', True)], 'resumed in the same tab'
    assert [r['status'] for r in results] == ['ready_to_submit']
    assert db.get_job_status('1') == 'ready_to_submit' and not applier.WAITING_LOGIN


def test_a_run_ending_while_paused_leaves_the_job_with_a_note(fake_run, monkeypatch):
    import sqlite3

    async def process_job(page, client, profile, job, submit, resume_page=None, login_pause=None):
        login_pause['page'] = page
        return 'login_needed', 'The employer wants a sign-in.'
    monkeypatch.setattr(applier, 'process_job', process_job)
    queue_items = [[('1', False, False)]]
    polls = {'n': 0}

    def queue(final=False, discard=False):
        polls['n'] += 1
        if polls['n'] == 3:
            fake_run[0].pages[1:] = []                               # the tab closed, never continued
        return queue_items.pop(0) if queue_items else []
    results = asyncio.run(applier.run_applications(queue=queue))
    assert [r['status'] for r in results] == ['login_needed']
    assert db.get_job_status('1') == 'approved'
    notes = [r[0] for r in sqlite3.connect(db.DB_FILE).execute("SELECT note FROM job_history WHERE job_id = '1'")]
    assert any('press Fill Now again' in (n or '') for n in notes)


def test_parked_account_required_jobs_return_to_approved(tmp_path, monkeypatch):
    import sqlite3
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    db.init_db()
    db.add_job('9', 'Role', 'Example AG', '', 'text', 'x')
    conn = sqlite3.connect(db.DB_FILE)
    conn.execute("UPDATE jobs SET status = 'account_required' WHERE job_id = '9'")
    conn.commit()
    conn.close()
    db.init_db()
    assert db.get_job_status('9') == 'approved'


def test_a_job_queued_while_forms_wait_for_review_opens_in_the_same_browser(tmp_path, monkeypatch):
    path = str(tmp_path / 'jobs.db')
    monkeypatch.setattr(db, 'DB_FILE', path)
    db.init_db()
    for job_id in ('1', '2'):
        db.add_job(job_id, 'Role', f'Company {job_id}', '', 'text', 'x')
        db.update_job_status(job_id, 'approved')
    for name, value in (('acquire_run_lock', lambda: True), ('release_run_lock', lambda: None),
                        ('load_profile', lambda: {}), ('get_gemini_client', lambda: None),
                        ('release_profile_lock', lambda d: True), ('safe_mode', lambda: True),
                        ('available_memory_mb', lambda: None), ('async_playwright', FakePlaywright),
                        ('_notify', lambda *a, **k: None)):
        monkeypatch.setattr(applier, name, value)
    monkeypatch.setattr(applier.llm, 'configured', lambda *a: True)
    monkeypatch.setattr(applier.progress_tracker, 'set_status', lambda *a, **k: None)
    monkeypatch.setattr(applier.progress_tracker, 'set_result', lambda *a, **k: None)
    monkeypatch.setattr(applier.progress_tracker, 'clear_status', lambda: None)
    monkeypatch.setattr(applier.progress_tracker, 'is_stop_requested', lambda: False)
    browsers = []

    async def launch(p, **kw):
        browsers.append(FakeBrowser())
        return browsers[-1]
    monkeypatch.setattr(applier.mode, 'open_employer_session', launch)

    async def no_pause(*a, **k):
        pass
    monkeypatch.setattr(applier, 'pause', no_pause)
    real_sleep = asyncio.sleep
    monkeypatch.setattr(applier.asyncio, 'sleep', lambda s: real_sleep(0))
    filled = []

    async def process_job(page, client, profile, job, submit, **kw):
        filled.append((job[0], submit, len(browsers)))
        return 'ready_to_submit', 'filled'
    monkeypatch.setattr(applier, 'process_job', process_job)

    queue_items = [[('1', False, False)]]
    polls = {'n': 0}

    def queue(final=False, discard=False):
        polls['n'] += 1
        if polls['n'] == 4:                     # clicked while job 1 waits for review
            queue_items.append([('2', True, False)])
        if polls['n'] == 8:                     # both forms sent: the person closes the tabs
            browsers[0].pages[1:] = []
        return queue_items.pop(0) if queue_items else []
    results = asyncio.run(applier.run_applications(queue=queue))
    assert [(r['job_id'], r['status']) for r in results] == [('1', 'ready_to_submit'), ('2', 'ready_to_submit')]
    assert filled == [('1', False, 1), ('2', True, 1)], 'job 2 in the same browser, with its own choice'
    assert db.get_job_status('2') == 'ready_to_submit'


def test_the_job_keeps_its_status_while_it_is_filled(dashboard, monkeypatch):
    seen = {}

    async def run_applications(queue=None, **kw):
        for job_id, _, _ in queue():
            applier.APPLYING.add(job_id)
            client = dashboard.app.test_client()
            jobs = {j['job_id']: j for j in client.get('/api/jobs').get_json()}
            seen['during'] = (jobs[job_id]['status'], jobs[job_id]['applying'])
            seen['bulk'] = client.post('/api/jobs/bulk', json={'job_ids': [job_id], 'action': 'status',
                                                               'status': 'rejected'}).get_json()['skipped']
            applier.APPLYING.discard(job_id)
        queue(final=True)
    monkeypatch.setattr(applier, 'run_applications', run_applications)
    monkeypatch.setitem(__import__('sys').modules, 'applier', applier)
    dashboard.app.test_client().post('/api/apply', json={'job_ids': ['1'], 'submit': False})
    dashboard.apply_thread.join(5)
    assert seen['during'] == ('approved', True), 'still Approved, tagged Applying'
    assert seen['bulk'] == 1, 'a bulk move leaves a job being filled alone'


def test_continue_hands_a_paused_job_back_to_the_run(dashboard, monkeypatch):
    monkeypatch.setitem(__import__('sys').modules, 'applier', applier)
    client = dashboard.app.test_client()
    assert client.post('/api/jobs/1/continue').status_code == 409, 'not paused: nothing to continue'
    applier.WAITING_LOGIN['1'] = (('1',), False, object(), 'note')
    monkeypatch.setattr(dashboard, 'apply_active', True)
    jobs = {j['job_id']: j for j in client.get('/api/jobs').get_json()}
    assert jobs['1']['waiting_login'] and jobs['1']['status'] == 'approved'
    assert client.post('/api/jobs/1/continue').get_json() == {'status': 'continuing'}
    client.post('/api/jobs/1/continue')
    assert dashboard.APPLY_QUEUE == [('1', None, False, True)], 'queued once, as a resume'


def test_a_crashed_run_releases_the_lock_and_a_refusal_is_reported(tmp_path, monkeypatch):
    """A run that raised (Chrome closed by hand mid-review) once left the lock
    behind with the dashboard's own pid, and every later Fill Now was refused
    without a word."""
    import os
    monkeypatch.setattr(applier, 'RUN_LOCK', str(tmp_path / 'applier.lock'))

    async def crash(*args):
        assert os.path.exists(applier.RUN_LOCK)
        raise RuntimeError('Target page, context or browser has been closed')
    monkeypatch.setattr(applier, '_run_applications', crash)
    with pytest.raises(RuntimeError):
        asyncio.run(applier.run_applications(queue=lambda **kw: []))
    assert not os.path.exists(applier.RUN_LOCK), 'the lock goes with the run'

    # A lock this process left with no run going here is stale.
    open(applier.RUN_LOCK, 'w').write(str(os.getpid()))
    assert applier.acquire_run_lock()
    applier.release_run_lock()

    # One held by another live run is refused, and the dashboard is told why.
    monkeypatch.setattr(applier, 'acquire_run_lock', lambda: False)
    with pytest.raises(RuntimeError, match='already in progress'):
        asyncio.run(applier.run_applications(queue=lambda **kw: []))
