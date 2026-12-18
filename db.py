import json
import sqlite3
import datetime
import os
import re

def min_pass_score():
    """The score at or above which a job goes to To Do. Read live, so the
    dashboard and a long-running process agree with .env without a restart;
    evaluate.min_pass_score() delegates here, so there is one source."""
    # A composite score has decimals, so the mark may too ("6.5").
    try:
        return float(os.environ.get('MIN_PASS_SCORE', 7))
    except ValueError:
        return 7.0


# Statuses a person put a job into. Re-scoring or regenerating a job must never
# move it out of one of these - an application you sent is not undone because
# the model now scores the advert differently.
PROTECTED_STATUSES = ('approved', 'ready_to_submit', 'applied', 'interviewing',
                      'easy_apply', 'declined')


def get_job_status(job_id):
    conn = get_connection()
    row = conn.execute('SELECT status FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
    conn.close()
    return row[0] if row else None

DB_FILE = 'jobs.db'

def get_connection():
    # The dashboard, the pipeline and the applier all touch the DB at once, so
    # wait for the lock instead of failing, and use WAL so readers never block.
    conn = sqlite3.connect(DB_FILE, timeout=30)
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA busy_timeout=30000')
    except sqlite3.Error:
        pass
    return conn

def init_db():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS jobs (
            job_id TEXT PRIMARY KEY,
            title TEXT,
            company TEXT,
            location TEXT,
            description TEXT,
            link TEXT,
            score INTEGER,
            reasoning TEXT,
            status TEXT,
            created_at TIMESTAMP,
            is_promoted BOOLEAN DEFAULT 0
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS job_history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT,
            event_type TEXT,
            old_status TEXT,
            new_status TEXT,
            note TEXT,
            created_at TIMESTAMP,
            FOREIGN KEY(job_id) REFERENCES jobs(job_id)
        )
    ''')
    try:
        cursor.execute('ALTER TABLE jobs ADD COLUMN is_promoted BOOLEAN DEFAULT 0')
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute('ALTER TABLE jobs ADD COLUMN estimated_salary TEXT')
        cursor.execute('ALTER TABLE jobs ADD COLUMN is_recruiter BOOLEAN')
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute('ALTER TABLE jobs ADD COLUMN hiring_manager_name TEXT')
        cursor.execute('ALTER TABLE jobs ADD COLUMN jd_language TEXT')
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute('ALTER TABLE jobs ADD COLUMN application_notes TEXT')
    except sqlite3.OperationalError:
        pass
    # Where a job came from: the scraper's search keyword, or in safe mode the
    # name of the LinkedIn job alert that listed it.
    try:
        cursor.execute('ALTER TABLE jobs ADD COLUMN source TEXT')
    except sqlite3.OperationalError:
        pass
    # Safe mode: how the public page says to apply ('offsite' / 'easy_apply'),
    # and how often a logged-out fetch of the description has failed.
    # apply_url: the employer's own application page, when known - pasted on
    # the dashboard, or the job's link when that is not LinkedIn (#15).
    # snippet: a source's own short summary (Adzuna's 500 characters), the
    # fallback description when the full advert cannot be read.
    # track: which of the search tracks in search_criteria.md the job belongs
    # to, as the scorer filed it ("Other" when none fits).
    # work_arrangement / country / region: the scorer's location facts, kept
    # so location rules can be applied again without asking the model.
    try:      # 'canton' was this column's first, Swiss-only name
        cursor.execute('ALTER TABLE jobs RENAME COLUMN canton TO region')
    except sqlite3.OperationalError:
        pass
    # factor_scores: the scorer's factors (0-100) as JSON, from which the
    # composite in `score` is computed; scored_by: the model that answered,
    # whose weight set was used (scoring.py).
    # salary_annual: the scorer's pay estimate as one annual figure in
    # SALARY_CURRENCY, for sorting the board by pay.
    for column in ('factor_scores TEXT', 'scored_by TEXT', 'salary_annual REAL', 'salary_stated INTEGER', 'apply_type TEXT', 'fetch_attempts INTEGER DEFAULT 0', 'apply_url TEXT',
                   'snippet TEXT', 'track TEXT', 'work_arrangement TEXT', 'country TEXT', 'region TEXT',
                   'likely_clients TEXT',
                   'deadline TEXT'):                # the advert's closing date, YYYY-MM-DD          # a recruiter's unnamed end client, guessed by the scorer
        try:
            cursor.execute(f'ALTER TABLE jobs ADD COLUMN {column}')
        except sqlite3.OperationalError:
            pass
    # The Account Required column is gone: the applier now pauses at a sign-in
    # wall for the candidate to log in (and otherwise leaves the job where it
    # was). Jobs parked there go back to Approved, the move recorded.
    parked = cursor.execute("SELECT job_id FROM jobs WHERE status = 'account_required'").fetchall()
    for (job_id,) in parked:
        cursor.execute("UPDATE jobs SET status = 'approved' WHERE job_id = ?", (job_id,))
        cursor.execute("INSERT INTO job_history (job_id, event_type, old_status, new_status, note, created_at) "
                       "VALUES (?, 'status_change', 'account_required', 'approved', ?, ?)",
                       (job_id, 'Account Required removed: back to Approved. Fill Now pauses at the '
                                'sign-in page for you to log in.', datetime.datetime.now()))
    # Safe mode: alert emails already read, so a run never reads one twice.
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS alert_emails (
            message_id TEXT PRIMARY KEY,
            received_at TIMESTAMP,
            alert TEXT,
            jobs_listed INTEGER,
            jobs_added INTEGER,
            processed_at TIMESTAMP
        )
    ''')
    # Employers' own job-alert emails already read (employer_alerts.py).
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS employer_alert_emails (
            message_id TEXT PRIMARY KEY,
            received_at TIMESTAMP,
            employer TEXT,
            system TEXT,
            jobs_listed INTEGER,
            jobs_added INTEGER,
            processed_at TIMESTAMP
        )
    ''')
    # The search optimiser (search_optimizer.py): every run's grand average,
    # each search term's history and the changes made to the terms.
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS search_runs (
            run_id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TIMESTAMP,
            finished_at TIMESTAMP,
            grand_avg REAL,
            jobs_scored INTEGER,
            terms_active INTEGER,
            state TEXT,
            note TEXT
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS search_terms (
            term_key TEXT PRIMARY KEY,
            term TEXT,
            locations TEXT,
            status TEXT,
            origin TEXT,
            added_at TIMESTAMP,
            removed_at TIMESTAMP,
            removed_reason TEXT
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS search_term_stats (
            run_id INTEGER,
            term_key TEXT,
            jobs_in_run INTEGER,
            run_avg REAL,
            window_jobs INTEGER,
            quality REAL,
            hits INTEGER,
            decision TEXT,
            PRIMARY KEY (run_id, term_key)
        )
    ''')
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS search_term_changes (
            change_id INTEGER PRIMARY KEY AUTOINCREMENT,
            proposed_run INTEGER,
            action TEXT,
            term TEXT,
            locations TEXT,
            reason TEXT,
            status TEXT,
            applied_run INTEGER,
            applied_at TIMESTAMP
        )
    ''')
    # Employers' decline emails already read from DECLINE_FOLDER (declines.py).
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS decline_emails (
            message_id TEXT PRIMARY KEY,
            received_at TIMESTAMP,
            job_id TEXT,
            result TEXT,
            processed_at TIMESTAMP
        )
    ''')
    # The detail view's "Ask about this job" conversations (job_chat.py).
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS job_chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            model TEXT,
            created_at TIMESTAMP
        )
    ''')
    cursor.execute('CREATE INDEX IF NOT EXISTS job_chat_messages_job ON job_chat_messages (job_id, id)')
    # Locations misread from "Fully Remote" (see clean_location), whichever
    # path stored them.
    cursor.execute("UPDATE jobs SET location = ?, work_arrangement = 'remote' "
                   "WHERE (location = 'Fully' OR location LIKE 'Fully,%' OR location LIKE 'Fully (%' "
                   "OR location LIKE 'Fully remote%') AND location != ?", (FULLY_REMOTE, FULLY_REMOTE))
    # LinkedIn's application-status emails already applied (outcomes.py, #19).
    cursor.execute('''
        CREATE TABLE IF NOT EXISTS outcome_emails (
            message_id TEXT PRIMARY KEY,
            received_at TIMESTAMP,
            kind TEXT,
            company TEXT,
            role TEXT,
            result TEXT,
            processed_at TIMESTAMP
        )
    ''')
    conn.commit()
    conn.close()

# "Fully Remote" in a location field is read by job boards as a place: the
# village of Fully in Valais ("Fully, Valais, Switzerland (Remote)"), or just
# "Fully". Such a job is remote, tied to no town.
FULLY_REMOTE = 'Fully remote'
_FULLY = re.compile(r'^\s*fully\b', re.I)


def is_fully_remote(location):
    return bool(_FULLY.match(location or ''))


def clean_location(location):
    """The location as stored: "Fully remote" for every misread "Fully ..."."""
    return FULLY_REMOTE if is_fully_remote(location) else location


def add_job(job_id, title, company, location, description, link, is_promoted=False):
    location = clean_location(location)
    conn = get_connection()
    cursor = conn.cursor()
    try:
        cursor.execute('''
            INSERT INTO jobs (job_id, title, company, location, description, link, status, created_at, is_promoted)
            VALUES (?, ?, ?, ?, ?, ?, 'new', ?, ?)
        ''', (job_id, title, company, location, description, link, datetime.datetime.now(), is_promoted))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        # Job already exists
        return False
    finally:
        conn.close()

def get_unscored_jobs():
    conn = get_connection()
    cursor = conn.cursor()
    # A job without a description cannot be scored. In safe mode an alert email
    # names a job before its description has been fetched, so it waits here as
    # 'new' until it has one, rather than being scored on its title alone.
    cursor.execute('SELECT job_id, title, company, location, description, is_promoted FROM jobs '
                   "WHERE status = 'new' AND COALESCE(TRIM(description), '') != ''")
    jobs = cursor.fetchall()
    conn.close()
    return jobs

def get_apply_target(job_id):
    """(apply_url, apply_type) for a job - either may be None."""
    conn = get_connection()
    row = conn.execute('SELECT apply_url, apply_type FROM jobs WHERE job_id = ?',
                       (job_id,)).fetchone()
    conn.close()
    return (row[0], row[1]) if row else (None, None)


def set_apply_url(job_id, url):
    conn = get_connection()
    conn.execute('UPDATE jobs SET apply_url = ? WHERE job_id = ?', (url or None, job_id))
    conn.commit()
    conn.close()


def set_job_source(job_id, source):
    conn = get_connection()
    conn.execute('UPDATE jobs SET source = ? WHERE job_id = ?', (source, job_id))
    conn.commit()
    conn.close()


def job_exists(job_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT 1 FROM jobs WHERE job_id = ?', (job_id,))
    exists = cursor.fetchone() is not None
    conn.close()
    return exists

def update_job_score(job_id, score, reasoning, estimated_salary=None, is_recruiter=None, hiring_manager_name=None, jd_language=None, track=None,
                     factors=None, scored_by=None, salary_annual=None):
    # A name the model finds in the advert wins; no name keeps the one already
    # recorded (e.g. LinkedIn's job poster, read by public_jobs.py).
    conn = get_connection()
    cursor = conn.cursor()
    status = 'scored'
    if score >= min_pass_score():
        status = 'to_apply'
    cursor.execute('''
        UPDATE jobs 
        SET score = ?, reasoning = ?, status = ?, estimated_salary = ?, is_recruiter = ?,
            hiring_manager_name = COALESCE(?, hiring_manager_name), jd_language = ?,
            track = COALESCE(?, track), factor_scores = ?, scored_by = ?, salary_annual = ?
        WHERE job_id = ?
    ''', (score, reasoning, status, estimated_salary, is_recruiter, hiring_manager_name, jd_language,
          track, json.dumps(factors) if factors else None, scored_by,
          salary_annual if isinstance(salary_annual, (int, float)) else None, job_id))
    conn.commit()
    conn.close()

def set_location_facts(job_id, facts):
    """Store the scorer's work arrangement, country and region for a job."""
    conn = get_connection()
    conn.execute('UPDATE jobs SET work_arrangement = ?, country = ?, region = ? WHERE job_id = ?',
                 (facts.get('work_arrangement') or 'unknown', facts.get('country'), facts.get('region'), job_id))
    conn.commit()
    conn.close()


def set_deadline(job_id, day):
    """Store (or clear) the advert's closing date, 'YYYY-MM-DD'."""
    conn = get_connection()
    conn.execute('UPDATE jobs SET deadline = ? WHERE job_id = ?', (day or None, job_id))
    conn.commit()
    conn.close()


def job_added(job_id):
    """When the job was added (its created_at), or None."""
    conn = get_connection()
    row = conn.execute('SELECT created_at FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
    conn.close()
    return str(row[0]) if row and row[0] else None


def set_likely_clients(job_id, guess):
    """Store (or clear) the scorer's guess at a recruiter's end client."""
    conn = get_connection()
    conn.execute('UPDATE jobs SET likely_clients = ? WHERE job_id = ?', (guess or None, job_id))
    conn.commit()
    conn.close()


def update_job_status(job_id, status):
    conn = get_connection()
    cursor = conn.cursor()
    # Get old status
    cursor.execute('SELECT status FROM jobs WHERE job_id = ?', (job_id,))
    row = cursor.fetchone()
    old_status = row[0] if row else None
    
    cursor.execute('UPDATE jobs SET status = ? WHERE job_id = ?', (status, job_id))
    
    if old_status != status:
        cursor.execute('''
            INSERT INTO job_history (job_id, event_type, old_status, new_status, created_at)
            VALUES (?, 'status_change', ?, ?, ?)
        ''', (job_id, old_status, status, datetime.datetime.now()))
        
    conn.commit()
    conn.close()

def add_job_note(job_id, note):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute('UPDATE jobs SET application_notes = ? WHERE job_id = ?', (note, job_id))
    cursor.execute('''
        INSERT INTO job_history (job_id, event_type, note, created_at)
        VALUES (?, 'note_added', ?, ?)
    ''', (job_id, note, datetime.datetime.now()))
    conn.commit()
    conn.close()

def get_job_history(job_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT event_type, old_status, new_status, note, created_at FROM job_history WHERE job_id = ? ORDER BY created_at DESC', (job_id,))
    history = cursor.fetchall()
    conn.close()
    return [dict(h) for h in history]

if __name__ == '__main__':
    init_db()
    print("Database initialized.")

def get_competing_jobs(company, exclude_job_id, track=None):
    # Not 'approved': an approval is a person's decision, and the comparison is
    # allowed to reject what it picked, never what they picked.
    # Only within one track: a consulting role and a project-manager role at
    # the same firm are two options, not one. A job scored before tracks
    # existed has none and is still compared.
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute('''
        SELECT job_id, title, description
        FROM jobs
        WHERE company = ? AND job_id != ? AND status IN ('to_apply', 'generated', 'synced', 'backlog')
          AND (? IS NULL OR track IS NULL OR track = ?)
    ''', (company, exclude_job_id, track, track))
    jobs = cursor.fetchall()
    conn.close()
    return jobs

def get_status_counts():
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT status, COUNT(*) FROM jobs GROUP BY status')
    rows = cursor.fetchall()
    conn.close()
    return dict(rows)

def get_job_links(job_id):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT link FROM jobs WHERE job_id = ?', (job_id,))
    row = cursor.fetchone()
    conn.close()
    if row:
        return {'linkedin': row[0]}
    return {'linkedin': None}

def get_jobs_by_company(company):
    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT description FROM jobs WHERE company = ?', (company,))
    rows = cursor.fetchall()
    conn.close()
    return [row[0] for row in rows]
