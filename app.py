import os
import sqlite3
from flask import Flask, jsonify, render_template, request, send_from_directory, Response, url_for
from dotenv import load_dotenv
import sys
import subprocess
import threading
import progress_tracker
import db

load_dotenv(override=True)

app = Flask(__name__)


@app.context_processor
def static_versions():
    """`static_v('app.js')`: the file's address with its modification time,
    so a browser never keeps showing a script or stylesheet that has changed."""
    def static_v(filename):
        try:
            version = int(os.path.getmtime(os.path.join(app.static_folder, filename)))
        except OSError:
            version = 0
        return url_for('static', filename=filename, v=version)
    return {'static_v': static_v}

DB_FILE = 'jobs.db'
CVS_DIR = os.environ.get('CVS_DIR', 'cvs')

def _configure_conn(conn):
    try:
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA busy_timeout=30000')
    except Exception:
        pass
    return conn

def get_db_connection():
    conn = sqlite3.connect(DB_FILE, timeout=30)
    conn.row_factory = sqlite3.Row
    return _configure_conn(conn)

@app.route('/')
def index():
    # The currency pay is compared in: the board reads old salary estimates
    # in it when sorting by salary.
    currency = (os.environ.get('SALARY_CURRENCY', '').strip().upper() or 'EUR')
    return render_template('index.html', salary_currency=currency)

def get_files_for_job(job_id):
    files = []
    apps_dir = os.path.join(CVS_DIR, 'applications')
    if os.path.exists(apps_dir):
        for d in os.listdir(apps_dir):
            if d.endswith(f"_{job_id}"):
                app_folder = os.path.join(apps_dir, d)
                for f in os.listdir(app_folder):
                    if f.endswith('.pdf') or f.endswith('.docx') or f.endswith('.png'):
                        files.append({
                            'name': f,
                            'url': f"/download/{d}/{f}"
                        })
    return files

# Rejected jobs older than this drop off the board. The rows stay in the
# database so the scraper still knows it has seen them and will not re-add them.
REJECTED_BOARD_DAYS = int(os.environ.get('REJECTED_BOARD_DAYS', 7))

# What a card shows (and the board's filters and sorts read): everything
# but the advert, the scoring reasoning, the notes and the history, which
# only the detail view needs and which were nine tenths of the board's load
# (7 MB for 1,000 jobs). /api/jobs/<id> sends the whole job.
CARD_COLUMNS = (
    'job_id', 'title', 'company', 'location', 'link', 'score', 'status', 'created_at',
    'estimated_salary', 'is_recruiter', 'is_promoted', 'apply_url', 'apply_type', 'source',
    'jd_language', 'hiring_manager_name', 'fetch_attempts', 'track', 'scored_by', 'salary_annual',
    'country', 'deadline', 'salary_stated',
)
DETAIL_COLUMNS = CARD_COLUMNS + ('reasoning', 'description', 'application_notes', 'factor_scores',
                                 'likely_clients')

# applied_at: when the job actually moved to Applied. Older rows predate
# job_history, so fall back to the last thing that happened to them and
# finally to when they were scraped, rather than sorting them as blank.
# updated_at: the last time anything happened to it - a move or a note.
# One pass over job_history for all jobs, not two subqueries per job.
JOB_SELECT = '''
    SELECT {columns},
           COALESCE(h.applied, h.last, j.created_at) AS applied_at,
           COALESCE(h.last, j.created_at) AS updated_at
    FROM jobs j
    LEFT JOIN (SELECT job_id, MAX(created_at) AS last,
                      MAX(CASE WHEN new_status = 'applied' THEN created_at END) AS applied
                 FROM job_history {history_where} GROUP BY job_id) h ON h.job_id = j.job_id
'''


def _job_select(columns, history_where=''):
    return JOB_SELECT.format(columns=', '.join('j.' + c for c in columns), history_where=history_where)


def _run_flags(j_dict, queued, applying, paused):
    job_id = j_dict['job_id']
    j_dict['writing_assets'] = job_id in WRITING
    j_dict['apply_queued'] = job_id in queued
    j_dict['applying'] = job_id in applying
    j_dict['waiting_login'] = job_id in paused
    # A job abroad shows its country's flag (locales.foreign_flag).
    import locales
    flag = locales.foreign_flag(j_dict.get('country'), j_dict.get('location'))
    j_dict['flag'], j_dict['flag_country'] = flag if flag else (None, None)
    return j_dict


@app.route('/api/jobs', methods=['GET'])
def get_jobs():
    """The board: one row per card, without the heavy fields."""
    conn = get_db_connection()
    jobs = conn.execute(_job_select(CARD_COLUMNS) + '''
        WHERE j.status NOT IN ('rejected', 'scored')
           OR COALESCE(h.last, j.created_at) >= datetime('now', 'localtime', ?)
        ORDER BY updated_at DESC
    ''', (f'-{REJECTED_BOARD_DAYS} days',)).fetchall()
    conn.close()
    queued, applying, paused = queued_for_apply(), applying_now(), waiting_login()
    return jsonify([_run_flags(dict(job), queued, applying, paused) for job in jobs])


@app.route('/api/search', methods=['GET'])
def search_board():
    """The search box: the jobs matching ?q= and the filters (search.py),
    as cards, each with what matched. Hidden Discarded jobs only with
    archived=1."""
    import search
    result = search.search(request.args.get('q', ''), search.read_filters(request.args),
                           hidden_days=REJECTED_BOARD_DAYS)
    ids = [job_id for job_id, _ in result['ids']]
    rows = {}
    conn = get_db_connection()
    for start in range(0, len(ids), 500):
        chunk = ids[start:start + 500]
        marks = ','.join('?' * len(chunk))
        for row in conn.execute(_job_select(CARD_COLUMNS) + f' WHERE j.job_id IN ({marks})', chunk):
            rows[row['job_id']] = dict(row)
    conn.close()
    queued, applying, paused = queued_for_apply(), applying_now(), waiting_login()
    jobs = []
    for job_id, match in result['ids']:
        if job_id in rows:
            job = _run_flags(rows[job_id], queued, applying, paused)
            job['match'] = match
            jobs.append(job)
    return jsonify({'jobs': jobs, 'total': result['total'], 'notes': result['notes']})


def job_detail(job_id):
    """One job whole, for the detail view: the card's fields plus the advert,
    the reasoning, notes, factors, history and files. None if unknown."""
    conn = get_db_connection()
    job = conn.execute(_job_select(DETAIL_COLUMNS, 'WHERE job_id = ?') + ' WHERE j.job_id = ?',
                       (job_id, job_id)).fetchone()
    if not job:
        conn.close()
        return None
    history = conn.execute('SELECT event_type, old_status, new_status, note, created_at FROM job_history '
                           'WHERE job_id = ? ORDER BY created_at DESC', (job_id,)).fetchall()
    conn.close()
    j_dict = _run_flags(dict(job), queued_for_apply(), applying_now(), waiting_login())
    j_dict['history'] = [dict(h) for h in history]
    j_dict['files'] = get_files_for_job(job_id)
    return j_dict


@app.after_request
def compress_json(response):
    """gzip the API's JSON for browsers that take it: the board's list is
    mostly repeated keys and shrinks about tenfold (it matters over a phone
    connection more than on this machine)."""
    import gzip
    if (response.mimetype == 'application/json' and response.status_code == 200
            and not response.direct_passthrough
            and 'gzip' in request.headers.get('Accept-Encoding', '').lower()
            and 'Content-Encoding' not in response.headers):
        data = response.get_data()
        if len(data) > 2048:
            response.set_data(gzip.compress(data, compresslevel=5))
            response.headers['Content-Encoding'] = 'gzip'
            response.headers['Content-Length'] = str(len(response.get_data()))
            response.vary.add('Accept-Encoding')
    return response

# Where a bulk action on the board may move jobs: the columns a person
# decides on. The transient statuses belong to a background run.
BULK_STATUSES = ('to_apply', 'approved', 'failed', 'applied',
                 'interviewing', 'declined', 'rejected')
BUSY_STATUSES = ('generating', 'evaluating', 'applying')


def applying_now():
    """The jobs the applier is filling right now (applier.APPLYING): they
    keep their status, so this is how the board knows."""
    module = sys.modules.get('applier')
    return set(getattr(module, 'APPLYING', ()) or ())


def waiting_login():
    """Jobs paused at an employer's sign-in wall (applier.WAITING_LOGIN),
    their tab open for the candidate to log in."""
    module = sys.modules.get('applier')
    return set(getattr(module, 'WAITING_LOGIN', {}) or {})


def busy_job(job_id, status):
    """A background run holds the job: being scored, written or applied to."""
    return status in BUSY_STATUSES or job_id in WRITING or job_id in applying_now()

# Jobs whose documents are being written right now. Writing them never
# changes a job's status - it stays in its column, and the board tags the
# card "Writing documents" while its id is in here (`writing_assets`).
WRITING = set()
_writing_lock = threading.Lock()
# The steps of each job's latest generation, as [(seconds since epoch, message)]:
# the detail view lists them while the documents are written.
WRITING_STEPS = {}


# Jobs whose writing was asked to stop: the generator stops at its next step.
STOP_WRITING = set()


def writing_step(job_id, message):
    import time
    with _writing_lock:
        WRITING_STEPS.setdefault(job_id, []).append((time.time(), message))


def mark_writing(job_ids, on=True):
    with _writing_lock:
        (WRITING.update if on else WRITING.difference_update)(job_ids)


def bg_bulk_generate(job_ids):
    """Write the documents for jobs approved together, one after another -
    a thread each would run every generation at once."""
    for job_id in job_ids:
        try:
            bg_generate(job_id, None)
        except Exception as e:
            print(f"Generation failed for {job_id}: {e}")

def bg_bulk_reevaluate(jobs):
    for job_id, prior_status in jobs:
        try:
            bg_reevaluate(job_id, None, prior_status)
        except Exception as e:
            print(f"Re-evaluation failed for {job_id}: {e}")

@app.route('/api/jobs/bulk', methods=['POST'])
def bulk_action():
    """The board's selection menu: move the selected jobs to one status,
    re-evaluate them, or rewrite their documents. Jobs a background run holds are skipped and counted."""
    import datetime
    data = request.json or {}
    job_ids = [str(j) for j in data.get('job_ids') or []]
    action = data.get('action')
    new_status = data.get('status')
    notes = (data.get('notes') or '').strip() or None
    if not job_ids:
        return jsonify({'error': 'No jobs selected'}), 400
    if action not in ('status', 'reevaluate', 'regenerate'):
        return jsonify({'error': f'Unknown action: {action}'}), 400
    if action == 'status' and new_status not in BULK_STATUSES:
        return jsonify({'error': f'Cannot move jobs to {new_status}'}), 400

    conn = get_db_connection()
    marks = ','.join('?' * len(job_ids))
    rows = conn.execute(f'SELECT job_id, status FROM jobs WHERE job_id IN ({marks})',
                        job_ids).fetchall()
    ready = [(r['job_id'], r['status']) for r in rows if not busy_job(r['job_id'], r['status'])]
    skipped = len(job_ids) - len(ready)

    if action == 'reevaluate':
        for job_id, _ in ready:
            conn.execute('UPDATE jobs SET status = "evaluating" WHERE job_id = ?', (job_id,))
        conn.commit()
        conn.close()
        if ready:
            threading.Thread(target=bg_bulk_reevaluate, args=(ready,)).start()
        return jsonify({'status': 'ok', 'moved': len(ready), 'skipped': skipped})

    if action == 'regenerate':
        # Rewrite the documents in the advert's language, one job after another;
        # the status stays where it is, as with Regenerate in the detail view.
        conn.close()
        ids = [job_id for job_id, _ in ready]
        if ids:
            mark_writing(ids)
            threading.Thread(target=bg_bulk_generate, args=(ids,)).start()
        return jsonify({'status': 'ok', 'moved': 0, 'skipped': skipped, 'generating': ids})

    now = datetime.datetime.now()
    to_generate = []
    moved = 0
    for job_id, old_status in ready:
        if old_status == new_status:
            continue
        moved += 1
        conn.execute('UPDATE jobs SET status = ? WHERE job_id = ?', (new_status, job_id))
        conn.execute('''
            INSERT INTO job_history (job_id, event_type, old_status, new_status, note, created_at)
            VALUES (?, 'status_change', ?, ?, 'Bulk action', ?)
        ''', (job_id, old_status, new_status, now))
        # A reason given with the move (Mark as Declined asks for one) is
        # stored as the detail view stores it: the job's notes and a history entry.
        if notes:
            conn.execute('UPDATE jobs SET application_notes = ? WHERE job_id = ?', (notes, job_id))
            conn.execute("INSERT INTO job_history (job_id, event_type, note, created_at) "
                         "VALUES (?, 'note_added', ?, ?)", (job_id, notes, now))
        # Approving commissions the documents, as it does one job at a time.
        if new_status == 'approved' and not get_files_for_job(job_id):
            to_generate.append(job_id)
    conn.commit()
    conn.close()
    if to_generate:
        mark_writing(to_generate)
        threading.Thread(target=bg_bulk_generate, args=(to_generate,)).start()
    return jsonify({'status': 'ok', 'moved': moved, 'skipped': skipped,
                    'generating': to_generate})

@app.route('/api/jobs/<job_id>/status', methods=['POST'])
def update_status(job_id):
    data = request.json
    new_status = data.get('status')
    notes = data.get('notes')
    
    if not new_status:
        return jsonify({'error': 'Status is required'}), 400
        
    conn = get_db_connection()
    row = conn.execute('SELECT status, application_notes FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
    old_status = row['status'] if row else None
    old_notes = row['application_notes'] if row else None
    
    if notes is not None:
        conn.execute('UPDATE jobs SET status = ?, application_notes = ? WHERE job_id = ?', (new_status, notes, job_id))
    else:
        conn.execute('UPDATE jobs SET status = ? WHERE job_id = ?', (new_status, job_id))
        
    import datetime
    now = datetime.datetime.now()
    if old_status != new_status:
        conn.execute('''
            INSERT INTO job_history (job_id, event_type, old_status, new_status, created_at)
            VALUES (?, 'status_change', ?, ?, ?)
        ''', (job_id, old_status, new_status, now))
    if notes is not None and old_notes != notes:
        conn.execute('''
            INSERT INTO job_history (job_id, event_type, note, created_at)
            VALUES (?, 'note_added', ?, ?)
        ''', (job_id, notes, now))
        
    conn.commit()
    conn.close()

    # Approving is what commissions the CV and cover letter - the nightly run
    # no longer writes assets for everything that clears the bar. Skip it when
    # the job already has documents (re-approving after a detour through
    # Failed, say); use Regenerate Assets to deliberately redo them.
    generating = False
    if new_status == 'approved' and old_status != 'approved' and not get_files_for_job(job_id):
        import threading
        mark_writing([job_id])
        threading.Thread(target=bg_generate, args=(job_id, None)).start()
        generating = True

    return jsonify({'success': True, 'status': new_status, 'generating': generating})

@app.route('/api/jobs/<job_id>/chat', methods=['GET', 'DELETE'])
def job_chat_messages(job_id):
    """The job's stored "Ask about this job" conversation; DELETE clears it."""
    import job_chat
    if request.method == 'DELETE':
        return jsonify({'deleted': job_chat.clear(job_id)})
    return jsonify(job_chat.messages(job_id))

@app.route('/api/jobs/<job_id>/ask', methods=['POST'])
def ask_about_job(job_id):
    """The detail view's chat: a question about this job, answered from the
    job whole, the candidate's CV and dossier and the stored conversation,
    and stored with its answer (job_chat.py)."""
    import importlib
    import job_chat
    importlib.reload(job_chat)
    data = request.json or {}
    result = job_chat.ask(job_id, data.get('question'))
    if 'error' in result:
        return jsonify(result), 404 if result['error'] == 'No such job.' else 400 if result['error'] == 'Ask a question.' else 502
    return jsonify(result)

@app.route('/api/tracks', methods=['GET'])
def get_tracks():
    """The track names from search_criteria.md, for the board's track filter."""
    import scraper
    return jsonify([name for name, _ in scraper.get_tracks()])

@app.route('/api/jobs/<job_id>', methods=['GET'])
def get_job(job_id):
    import time
    j_dict = job_detail(job_id)
    if not j_dict:
        return jsonify({'error': 'Not found'}), 404
    with _writing_lock:
        j_dict['writing_steps'] = list(WRITING_STEPS.get(job_id, [])) if job_id in WRITING else []
    j_dict['server_time'] = time.time()
    return jsonify(j_dict)

def bg_generate(job_id, instructions, cv_language=None, cl_language=None, documents=None):
    """Write a job's documents, leaving its status alone (final_status=None):
    approving and regenerating must not move the card."""
    import asyncio
    import importlib
    import generator
    mark_writing([job_id])
    with _writing_lock:
        WRITING_STEPS[job_id] = []
    try:
        # The tables the generator writes by change too (letter formulas,
        # CV norms): reload them first, or an edit waits for a restart.
        import locales
        import cv_norms
        importlib.reload(locales)
        importlib.reload(cv_norms)
        importlib.reload(generator)          # same reason as run_applier_bg
        def progress(message):
            if job_id in STOP_WRITING:
                raise generator.Stopped()
            writing_step(job_id, message)
        try:
            asyncio.run(generator.generate_for_job(job_id, instructions, final_status=None,
                                                   cv_language=cv_language, cl_language=cl_language,
                                                   on_progress=progress,
                                                   **({'documents': documents} if documents else {})))
        except generator.Stopped:
            print(f"Writing stopped for {job_id}.")
            record_request(job_id, 'writing_stopped')
    finally:
        with _writing_lock:
            STOP_WRITING.discard(job_id)
        mark_writing([job_id], on=False)


@app.route('/api/jobs/<job_id>/stop-writing', methods=['POST'])
def stop_writing(job_id):
    """Stop writing a job's documents at the next step; earlier documents
    are put back."""
    if job_id not in WRITING:
        return jsonify({'success': False, 'error': 'Its documents are not being written.'}), 409
    with _writing_lock:
        STOP_WRITING.add(job_id)
    writing_step(job_id, 'Stopping after the current step...')
    return jsonify({'success': True})


def language_choice(value):
    """A language name from the dashboard's dropdown, or None for the default."""
    import re
    value = (value or '').strip()
    # Letters, spaces and brackets only: the name goes into a prompt.
    return value if re.fullmatch(r"[^\W\d_]+(?:[ ()'-]+[^\W\d_]*)*", value) and len(value) <= 40 else None

def record_request(job_id, event, instructions=None, **choices):
    """A regeneration or re-evaluation asked for on the dashboard, in the
    job's timeline: what was asked, with the instructions given."""
    lines = [f'{label}: {value}' for label, value in choices.items() if value]
    if (instructions or '').strip():
        lines.append('Instructions: ' + instructions.strip())
    import datetime
    conn = db.get_connection()
    conn.execute('INSERT INTO job_history (job_id, event_type, note, created_at) VALUES (?, ?, ?, ?)',
                 (job_id, event, '\n'.join(lines) or None, datetime.datetime.now()))
    conn.commit()
    conn.close()


@app.route('/api/jobs/<job_id>/refresh-dates', methods=['POST'])
def refresh_dates(job_id):
    """Today's date in the existing cover letter and in the documents' file
    names, without writing anything again (generator.refresh_dates)."""
    import importlib
    import generator
    import locales
    if busy_job(job_id, db.get_job_status(job_id)):
        return jsonify({'success': False, 'error': 'A background run holds this job. Try again when it is done.'}), 409
    mark_writing([job_id])
    with _writing_lock:
        WRITING_STEPS[job_id] = []
    try:
        importlib.reload(locales)
        importlib.reload(generator)
        result = generator.refresh_dates(job_id, on_progress=lambda message: writing_step(job_id, message))
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)[:200]}), 500
    finally:
        mark_writing([job_id], on=False)
    note = 'Dates refreshed in the cover letter and the file names.' if result['changed'] \
        else 'The documents already carry today\'s date.'
    if result['note']:
        note += ' Note: ' + result['note'] + '.'
    if result['changed'] or result['note']:
        import datetime
        conn = db.get_connection()
        conn.execute("INSERT INTO job_history (job_id, event_type, note, created_at) VALUES (?, 'note_added', ?, ?)",
                     (job_id, note, datetime.datetime.now()))
        conn.commit()
        conn.close()
    return jsonify({'success': True, 'changed': result['changed'], 'message': note})


@app.route('/api/jobs/<job_id>/convert-pdf', methods=['POST'])
def convert_pdf(job_id):
    """The job's existing Word documents as PDFs again, nothing rewritten
    (generator.convert_existing): for documents edited by hand."""
    import datetime
    import importlib
    import generator
    if busy_job(job_id, db.get_job_status(job_id)):
        return jsonify({'success': False, 'error': 'A background run holds this job. Try again when it is done.'}), 409
    mark_writing([job_id])
    with _writing_lock:
        WRITING_STEPS[job_id] = []
    try:
        importlib.reload(generator)
        result = generator.convert_existing(job_id, on_progress=lambda message: writing_step(job_id, message))
    except ValueError as e:
        return jsonify({'success': False, 'error': str(e)}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)[:200]}), 500
    finally:
        mark_writing([job_id], on=False)
    note = f"PDFs made again from the Word documents ({len(result['converted'])})."
    if result['note']:
        note += ' Note: ' + result['note'] + '.'
    conn = db.get_connection()
    conn.execute("INSERT INTO job_history (job_id, event_type, note, created_at) VALUES (?, 'note_added', ?, ?)",
                 (job_id, note, datetime.datetime.now()))
    conn.commit()
    conn.close()
    return jsonify({'success': not result['note'], 'message': note, 'error': note if result['note'] else None})


@app.route('/api/jobs/<job_id>/regenerate', methods=['POST'])
def regenerate_job(job_id):
    """Write the job's documents again. Its status does not change: the card
    stays where it is, tagged while the documents are written."""
    if job_id in WRITING:
        return jsonify({'success': False, 'error': 'Its documents are already being written.'}), 409
    data = request.json or {}
    instructions = data.get('instructions')
    cv_language, cl_language = language_choice(data.get('cv_language')), language_choice(data.get('cl_language'))
    # Which to write: both unless the request names one ('cv', 'cover_letter').
    asked = data.get('documents')
    documents = None
    if asked is not None:
        documents = [d for d in ('cv', 'cover_letter') if isinstance(asked, list) and d in asked]
        if not documents:
            return jsonify({'success': False, 'error': 'Choose the CV, the cover letter or both.'}), 400
        if len(documents) == 2:
            documents = None
    only = {'cv': 'the CV only', 'cover_letter': 'the cover letter only'}.get((documents or [None])[0])
    record_request(job_id, 'regenerate_requested', instructions,
                   **{'Documents': only, 'CV language': cv_language, 'Cover letter language': cl_language})
    mark_writing([job_id])
    kwargs = {'cv_language': cv_language, 'cl_language': cl_language}
    if documents:
        kwargs['documents'] = documents
    t = threading.Thread(target=bg_generate, args=(job_id, instructions), kwargs=kwargs)
    t.start()
    return jsonify({'success': True, 'writing_assets': True})

# Columns a re-evaluation never moves a job out of, whatever it now scores.
KEPT_ON_REEVALUATE = ('to_apply', 'generated', 'failed')


def bg_reevaluate(job_id, instructions, prior_status=None):
    import importlib
    import evaluate
    import scoring
    importlib.reload(scoring)            # the factors and their weights
    importlib.reload(evaluate)           # same reason as run_applier_bg
    try:
        evaluate.evaluate_single_job(job_id, instructions)
    finally:
        # A new score informs; it does not move a job someone approved or
        # applied to. Without this, re-scoring an Applied job dropped it into
        # Rejected or To Do by score. And a scoring that failed - an error,
        # no model answering - must not leave the job shown as "Re-evaluating"
        # for ever: it goes back where it was.
        # Nor does it take a job off To Do: only the nightly scoring of a new
        # advert files by score. A discarded job that now passes still moves
        # up to To Do.
        now = db.get_job_status(job_id)
        if prior_status in db.PROTECTED_STATUSES or (prior_status and now == 'evaluating') or (
                prior_status in KEPT_ON_REEVALUATE and now != prior_status):
            db.update_job_status(job_id, prior_status)

@app.route('/api/jobs/<job_id>/reevaluate', methods=['POST'])
def reevaluate_job(job_id):
    prior_status = db.get_job_status(job_id)
    conn = get_db_connection()
    conn.execute('UPDATE jobs SET status = "evaluating" WHERE job_id = ?', (job_id,))
    conn.commit()
    conn.close()
    
    data = request.json or {}
    instructions = data.get('instructions')
    record_request(job_id, 'reevaluate_requested', instructions)
    t = threading.Thread(target=bg_reevaluate, args=(job_id, instructions, prior_status))
    t.start()
    return jsonify({'success': True})

scraper_thread = None

def run_scraper_bg(mode='full'):
    global scraper_thread
    try:
        cmd = [sys.executable, 'main.py']
        if mode == 'eval_only':
            cmd.append('--no-scrape')
        subprocess.run(cmd)
    except Exception as e:
        print(f"Scraper error: {e}")
    finally:
        scraper_thread = None
        progress_tracker.clear_status()

@app.route('/api/scrape', methods=['POST'])
def trigger_scrape():
    global scraper_thread
    if scraper_thread and scraper_thread.is_alive():
        return jsonify({'status': 'already_running'})
    
    data = request.json or {}
    mode = data.get('mode', 'full')
    
    scraper_thread = threading.Thread(target=run_scraper_bg, args=(mode,))
    scraper_thread.start()
    return jsonify({'status': 'started'})

@app.route('/api/scrape/stop', methods=['POST'])
def stop_scrape():
    progress_tracker.request_stop()
    return jsonify({'success': True})

@app.route('/api/scrape/status', methods=['GET'])
def scrape_status():
    is_running = (scraper_thread is not None and scraper_thread.is_alive()) or \
                 (apply_thread is not None and apply_thread.is_alive())
    status_data = progress_tracker.get_status()
    status_data['is_running'] = is_running
    status_data['apply_queued'] = len(queued_for_apply())
    # The outcome of the last finished run, handed over once so the dashboard
    # can say what happened instead of just dropping the Stop button.
    if not is_running:
        status_data['last_result'] = progress_tracker.take_result()
    return jsonify(status_data)

apply_thread = None
# Fill Now / Apply Now queue: (job_id, submit, batch) in the order clicked.
# One applier run works through it - a job queued while it runs is picked up
# when the current one is done, even while filled forms wait for review.
APPLY_QUEUE = []
apply_active = False
_apply_lock = threading.Lock()


def apply_queue_take(final=False, discard=False):
    """The applier's side of the queue: everything queued since it last asked.
    With final=True and nothing queued the run is ending, so the next click
    starts a new one; discard=True empties the queue (Stop, an error)."""
    global apply_active
    with _apply_lock:
        items = [] if discard else list(APPLY_QUEUE)
        APPLY_QUEUE.clear()
        if final and not items:
            apply_active = False
        return items


def queued_for_apply():
    with _apply_lock:
        return {item[0] for item in APPLY_QUEUE}


def run_applier_bg(previous=None):
    import asyncio
    import importlib
    import applier
    # A run that has just said it is ending may still be closing its browser
    # and releasing the profile: wait for it.
    if previous is not None and previous.is_alive():
        previous.join()
    # The dashboard is long-lived, so an edit to applier.py after it started
    # would otherwise never take effect - a run would quietly use the code the
    # process imported hours ago. Reloading here is safe: one run at a time.
    importlib.reload(applier)
    try:
        asyncio.run(applier.run_applications(queue=apply_queue_take))
    except Exception as e:
        print(f"Applier error: {e}")
        # The queue is let go here, not in a `finally`: by the time a run
        # that ended normally gets there, a click may already have queued
        # (and started) the next one.
        apply_queue_take(final=True, discard=True)
        progress_tracker.set_result({'ok': False, 'headline': f'The application run failed: {e}',
                                     'single': False, 'jobs': []})
        progress_tracker.clear_status()

@app.route('/api/locale', methods=['GET'])
def get_locale():
    """The languages listed first in Regenerate's menus: English and those of
    HOME_COUNTRY (locales.py); the job's own language is added on the page."""
    import locales
    main = ['English'] + [l for l in locales.languages(locales.home_country()) if l != 'English']
    return jsonify({'main_languages': main})


def _exports():
    """exports.py and the ORP format it uses, reloaded: both are workers."""
    import importlib
    import orp_export
    import exports
    importlib.reload(orp_export)
    return importlib.reload(exports)


@app.route('/api/export/options', methods=['GET'])
def export_options():
    """What the export dialog offers: the fields of the full format (a
    custom export picks among them) and the years with applications."""
    exports = _exports()
    return jsonify({'fields': exports.fields(), 'long_fields': list(exports.LAST),
                    'default_fields': list(exports.DEFAULT_CUSTOM), 'years': exports.years()})


@app.route('/api/export', methods=['POST'])
def export_applications():
    """Write jobs as a CSV (exports.py) - the applications sent in a period
    (`period`), or the jobs the page names (`jobs`: a column, or what the
    board's filters show): the
    ORP format under CVS_DIR/orp, the full and custom ones under
    CVS_DIR/exports."""
    exports = _exports()
    data = request.get_json(silent=True) or {}
    try:
        summary = exports.export(str(data.get('format') or ''), data.get('jobs') or data.get('period'),
                                 data.get('fields'))
    except (ValueError, TypeError) as e:
        return jsonify({'success': False, 'error': f'Check the format, the jobs to export and the fields ({e}).'}), 400
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500
    folder = 'orp' if summary['format'] == 'orp' else 'exports'
    summary['download'] = f"/api/export/download/{folder}/{os.path.basename(summary['path'])}"
    return jsonify({'success': True, **summary})


@app.route('/api/export/download/<folder>/<name>', methods=['GET'])
def export_download(folder, name):
    if folder not in ('orp', 'exports') or not name.endswith('.csv'):
        return jsonify({'error': 'Not an export.'}), 404
    return send_from_directory(os.path.abspath(os.path.join(CVS_DIR, folder)), name, as_attachment=True)


@app.route('/api/mode', methods=['GET'])
def get_mode():
    """The current mode, and which features need the logged-in LinkedIn session.

    Both work in either mode now: adding a job by link reads pages logged out
    (#16), and the applier starts from the employer's page in a browser that
    never reaches LinkedIn (#15). Kept so the dashboard can grey out a feature
    again should one ever need the logged-in session.
    """
    import mode
    return jsonify({
        'mode': mode.current_mode(),
        'apply_available': True, 'apply_reason': '',
        'add_url_available': True, 'add_url_reason': '',
    })

@app.route('/api/jobs/<job_id>/apply-url', methods=['POST'])
def set_apply_url(job_id):
    """The employer's own application page for a job. The applier starts there
    instead of at the LinkedIn posting - in safe mode, the only way to fill a
    job that came in with nothing but a LinkedIn link (#15)."""
    import mode
    url = ((request.json or {}).get('url') or '').strip()
    if url and not url.startswith(('http://', 'https://')):
        return jsonify({'error': 'Enter a full link starting with http.'}), 400
    if url and mode.is_linkedin(url):
        return jsonify({'error': "That is a LinkedIn link. Paste the employer's page - the one "
                                 "LinkedIn's Apply button leads to."}), 400
    if not db.job_exists(job_id):
        return jsonify({'error': 'No such job.'}), 404
    db.set_apply_url(job_id, url)
    return jsonify({'status': 'ok', 'apply_url': url or None})

@app.route('/api/apply/policy', methods=['GET'])
def apply_policy():
    """Whether Apply Now may submit, and if not, what would allow it."""
    import applier
    blocked = applier.submit_blocked_by_profile()
    return jsonify({
        'submit_allowed': not blocked,
        'reason': (f'Submitting is switched off: policies.{applier.SUBMIT_POLICY_KEY} is true '
                   f'in {applier.PROFILE_PATH}. Set it to false to enable Apply Now. '
                   'Fill Now still completes the form for you to send.') if blocked else '',
    })

@app.route('/api/apply', methods=['POST'])
def trigger_apply():
    """Fill Now / Apply Now: queue the jobs and make sure the applier runs.
    A run already going picks them up after its current job."""
    global apply_thread, apply_active
    data = request.json or {}
    job_ids = data.get('job_ids')
    # Apply Now omits `submit` or sends true; Fill Now sends false. When it is
    # on, the pre-submit gate in applier.py still refuses anything incomplete.
    auto_submit = bool(data.get('submit', True))
    import applier
    if auto_submit and applier.submit_blocked_by_profile():
        return jsonify({'status': 'blocked',
                        'error': f'policies.{applier.SUBMIT_POLICY_KEY} is true in profile.yaml '
                                 '- use Fill Now, or set it to false to submit.'}), 409
    batch = not job_ids
    if batch:
        # Every approved job, best first. No limit: a partial batch fills
        # forms it then closes, and a closed form is lost.
        conn = get_db_connection()
        job_ids = [r['job_id'] for r in conn.execute(
            "SELECT job_id FROM jobs WHERE status = 'approved' ORDER BY score DESC")]
        conn.close()
    with _apply_lock:
        waiting = {item[0] for item in APPLY_QUEUE}
        busy = {j for j in job_ids if busy_job(j, db.get_job_status(j)) and j not in WRITING}
        added = [j for j in job_ids if j not in waiting and j not in busy]
        APPLY_QUEUE.extend((j, auto_submit, batch) for j in added)
        ahead = len(APPLY_QUEUE) - len(added)
        start = not apply_active and bool(APPLY_QUEUE)
        if start:
            apply_active = True
    if start:
        previous = apply_thread
        apply_thread = threading.Thread(target=run_applier_bg, args=(previous,))
        apply_thread.start()
    return jsonify({'status': 'started' if start else 'queued' if added else 'already_queued',
                    'queued': len(added), 'ahead': ahead})

@app.route('/api/jobs/<job_id>/continue', methods=['POST'])
def continue_apply(job_id):
    """The candidate has logged in on a job the applier paused at a sign-in
    wall: hand it back to the running applier, which carries on in that tab."""
    with _apply_lock:
        if job_id not in waiting_login() or not apply_active:
            return jsonify({'status': 'error', 'error': 'That job is not waiting for a login '
                            '(the run may have ended) - press Fill Now to start it again.'}), 409
        if not any(item[0] == job_id for item in APPLY_QUEUE):
            APPLY_QUEUE.append((job_id, None, False, True))
    return jsonify({'status': 'continuing'})


add_url_thread = None
add_url_result = None

def run_add_url_bg(url, instructions):
    """Fetch a job advert and score it onto the To Do board, for the + button."""
    global add_url_thread, add_url_result
    import asyncio
    import importlib
    import generate_from_url
    importlib.reload(generate_from_url)          # same reason as run_applier_bg
    run_for_url = generate_from_url.run_for_url
    try:
        add_url_result = asyncio.run(run_for_url(
            url, instructions,
            on_progress=lambda msg: progress_tracker.set_status(msg, 0, 0),
        ))
    except Exception as e:
        add_url_result = {'ok': False, 'error': f'{type(e).__name__}: {e}'}
    finally:
        add_url_thread = None
        progress_tracker.clear_status()

@app.route('/api/jobs/from-url', methods=['POST'])
def add_job_from_url():
    global add_url_thread, add_url_result
    if add_url_thread and add_url_thread.is_alive():
        return jsonify({'status': 'already_running'})

    data = request.json or {}
    url = (data.get('url') or '').strip()
    if not url.startswith(('http://', 'https://')):
        return jsonify({'status': 'error', 'error': 'Enter a full job URL starting with http.'}), 400

    # A link for a job already on file is only re-read when the person says so.
    import generate_from_url
    known = generate_from_url.existing_job(url)
    if known and busy_job(known['job_id'], known['status']):
        return jsonify({'status': 'error', 'error': 'That job is busy (being written, scored or '
                        'applied to) - try again when it has finished.'}), 409
    if known and not data.get('confirm'):
        known['protected'] = known['status'] in db.PROTECTED_STATUSES
        return jsonify({'status': 'exists', 'job': known})

    add_url_result = None
    add_url_thread = threading.Thread(
        target=run_add_url_bg, args=(url, (data.get('instructions') or '').strip() or None))
    add_url_thread.start()
    return jsonify({'status': 'started'})

def run_add_text_bg(text, instructions, source, pdf=None):
    """An advert given as text (pasted, or read from an uploaded PDF), scored
    onto To Do like a single link, for the + button."""
    global add_url_thread, add_url_result
    import asyncio
    import importlib
    import generate_from_url
    importlib.reload(generate_from_url)
    try:
        add_url_result = asyncio.run(generate_from_url.run_for_text(
            text, instructions, on_progress=lambda msg: progress_tracker.set_status(msg, 0, 0),
            source=source, pdf=pdf))
    except Exception as e:
        add_url_result = {'ok': False, 'error': f'{type(e).__name__}: {e}'}
    finally:
        add_url_thread = None
        progress_tracker.clear_status()


def start_add_text(text, instructions, source, pdf=None):
    global add_url_thread, add_url_result
    if add_url_thread and add_url_thread.is_alive():
        return jsonify({'status': 'already_running'})
    if len((text or '').strip()) < 200:
        what = 'The PDF has hardly any text (a scanned image?)' if source == 'pdf' \
            else 'That is too short to be a job advert'
        return jsonify({'status': 'error', 'error': f'{what} - paste the whole advert text.'}), 400
    add_url_result = None
    add_url_thread = threading.Thread(target=run_add_text_bg,
                                      args=(text, (instructions or '').strip() or None, source, pdf))
    add_url_thread.start()
    return jsonify({'status': 'started'})


@app.route('/api/jobs/from-text', methods=['POST'])
def add_job_from_text():
    """The + button: an advert pasted as text."""
    data = request.json or {}
    return start_add_text(data.get('text') or '', data.get('instructions'), 'text')


MAX_PDF_BYTES = 20 * 1024 * 1024


@app.route('/api/jobs/from-pdf', methods=['POST'])
def add_job_from_pdf():
    """The + button: an advert uploaded as a PDF."""
    upload = request.files.get('file')
    if not upload:
        return jsonify({'status': 'error', 'error': 'No file received.'}), 400
    data = upload.read(MAX_PDF_BYTES + 1)
    if len(data) > MAX_PDF_BYTES:
        return jsonify({'status': 'error', 'error': 'The PDF is over 20 MB.'}), 400
    if not data.startswith(b'%PDF'):
        return jsonify({'status': 'error', 'error': 'That file is not a PDF.'}), 400
    import generate_from_url
    try:
        text = generate_from_url.pdf_text(data)
    except Exception as e:
        return jsonify({'status': 'error', 'error': f'The PDF could not be read: {e}'}), 400
    return start_add_text(text, request.form.get('instructions'), 'pdf', pdf=data)


def run_add_urls_bg(urls, instructions):
    """Queue several links, read them now and score them, for the + button."""
    global add_url_thread, add_url_result
    import asyncio
    import importlib
    import link_queue
    importlib.reload(link_queue)
    try:
        add_url_result = asyncio.run(link_queue.add_and_read(
            urls, instructions, on_progress=lambda msg: progress_tracker.set_status(msg, 0, 0)))
    except Exception as e:
        add_url_result = {'ok': False, 'error': f'{type(e).__name__}: {e}'}
    finally:
        add_url_thread = None
        progress_tracker.clear_status()

MAX_LINKS_AT_ONCE = 200

@app.route('/api/links/parse', methods=['POST'])
def parse_links():
    """The advert links in pasted text or an uploaded file (a list, a saved page)."""
    import link_queue
    data = request.json or {}
    return jsonify({'urls': link_queue.urls_in(data.get('text') or '')})

@app.route('/api/jobs/from-urls', methods=['POST'])
def add_jobs_from_urls():
    global add_url_thread, add_url_result
    if add_url_thread and add_url_thread.is_alive():
        return jsonify({'status': 'already_running'})
    import link_queue
    data = request.json or {}
    urls = link_queue.urls_in(data.get('text') or '')
    if not urls:
        return jsonify({'status': 'error', 'error': 'No links found - paste one job URL per line.'}), 400
    if len(urls) > MAX_LINKS_AT_ONCE:
        return jsonify({'status': 'error', 'error': f'{len(urls)} links - add at most '
                        f'{MAX_LINKS_AT_ONCE} at a time.'}), 400
    add_url_result = None
    add_url_thread = threading.Thread(
        target=run_add_urls_bg, args=(urls, (data.get('instructions') or '').strip() or None))
    add_url_thread.start()
    return jsonify({'status': 'started', 'count': len(urls)})

@app.route('/api/jobs/from-url/status', methods=['GET'])
def add_job_from_url_status():
    running = add_url_thread is not None and add_url_thread.is_alive()
    return jsonify({
        'running': running,
        'stage': progress_tracker.get_status().get('current_stage') if running else '',
        'result': None if running else add_url_result,
    })

# The two files that steer the search: what to look for, and how to score it.
SETTINGS_FILES = {
    'search_criteria': 'search_criteria.md',
    'rules': 'rules.md',
    'listing_pages': 'listing_pages.txt',
}
# Files that may be saved empty (a watch list with nothing on it).
SETTINGS_MAY_BE_EMPTY = {'listing_pages'}

@app.route('/api/settings', methods=['GET'])
def get_settings():
    out = {}
    for key, filename in SETTINGS_FILES.items():
        path = os.path.join(CVS_DIR, filename)
        try:
            with open(path, 'r', encoding='utf-8') as f:
                out[key] = {'content': f.read(), 'path': path}
        except FileNotFoundError:
            out[key] = {'content': '', 'path': path}
        except Exception as e:
            return jsonify({'error': f'Could not read {filename}: {e}'}), 500
    out['min_pass_score'] = os.environ.get('MIN_PASS_SCORE', '7')
    # In safe mode LinkedIn is not searched: the candidate's job alerts are the
    # searches (#17). Show which alerts have been arriving, and which to create
    # to cover search_criteria.md - which still drives Adzuna.
    import mode
    out['mode'] = mode.current_mode()
    if mode.safe_mode():
        import alerts, adzuna, importlib, scraper
        importlib.reload(scraper)
        try:
            keywords, locations, _ = scraper.get_search_criteria()
            suggested = alerts.suggested_alerts(keywords, locations)
        except Exception:
            suggested = []
        db.init_db()
        out['alerts'] = {'recent': alerts.recent_alerts(), 'suggested': suggested,
                         'imap_configured': alerts.configured(),
                         'adzuna_configured': adzuna.configured(),
                         'cap': alerts.EMAIL_JOB_CAP}
    return jsonify(out)

@app.route('/api/settings', methods=['POST'])
def save_settings():
    data = request.json or {}
    saved = []
    for key, filename in SETTINGS_FILES.items():
        if key not in data:
            continue
        content = data[key]
        if not isinstance(content, str) or (not content.strip() and key not in SETTINGS_MAY_BE_EMPTY):
            return jsonify({'error': f'{filename} would be empty - not saving.'}), 400
        path = os.path.join(CVS_DIR, filename)
        try:
            # Keep one backup so a bad edit is recoverable.
            if os.path.exists(path):
                with open(path, 'r', encoding='utf-8') as f:
                    previous = f.read()
                with open(path + '.bak', 'w', encoding='utf-8') as f:
                    f.write(previous)
            with open(path, 'w', encoding='utf-8') as f:
                f.write(content if content.endswith('\n') else content + '\n')
            saved.append(filename)
        except Exception as e:
            return jsonify({'error': f'Could not write {filename}: {e}'}), 500

    # Report back how the search parses now, so a typo is visible immediately.
    summary = None
    try:
        import importlib, scraper
        importlib.reload(scraper)
        keyword_specs, locations, job_types = scraper.get_search_criteria()
        summary = {
            'keywords': [{'keyword': k, 'locations': locs or locations} for k, locs in keyword_specs],
            'job_types': job_types,
            # One search per keyword/location pair, each read three pages deep.
            'searches': sum(len(locs or locations) for _, locs in keyword_specs),
            'pages': sum(len(locs or locations) for _, locs in keyword_specs) * 3,
        }
    except Exception as e:
        summary = {'error': str(e)}

    return jsonify({'saved': saved, 'parsed': summary})

@app.route('/favicon.ico')
def favicon():
    # Browsers and bookmark tools ask for /favicon.ico regardless of <link> tags.
    return send_from_directory(os.path.join(app.root_path, 'static'), 'favicon.ico',
                               mimetype='image/x-icon')

@app.route('/download/<path:subpath>')
def download_file(subpath):
    apps_dir = os.path.join(CVS_DIR, 'applications')
    return send_from_directory(apps_dir, subpath)

@app.route('/api/system/pull', methods=['POST'])
def pull_updates():
    try:
        result = subprocess.run(['git', 'pull', 'origin', 'main'], capture_output=True, text=True, check=True)
        return jsonify({'success': True, 'output': result.stdout})
    except subprocess.CalledProcessError as e:
        return jsonify({'success': False, 'error': e.stderr or e.stdout}), 500

import db

if __name__ == '__main__':
    # dashboard.log is a file, so print() is block-buffered: a run's output
    # (an applier refusing to start, say) would reach it minutes late or never.
    sys.stdout.reconfigure(line_buffering=True)
    db.init_db()
    # Build the search index now, not on the first search (about a second).
    import search
    import threading
    threading.Thread(target=search.warm, daemon=True).start()
    # Debug off by default: under launchd the reloader spawns a second process
    # that fights for the port. Set FLASK_DEBUG=1 for local development.
    debug = os.environ.get('FLASK_DEBUG', '').lower() in ('1', 'true', 'yes')
    app.run(host='0.0.0.0', debug=debug, port=int(os.environ.get('DASHBOARD_PORT', 5050)))
