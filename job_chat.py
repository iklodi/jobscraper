"""Ask about this job: a question answered from everything known about one job.

The detail view's chat sends the question and the conversation so far; the
model gets the instructions (prompts/ask_prompt.txt), the candidate's CV and
career dossier, the job whole - the advert, the scoring, notes, history and
the text of the documents written for it - and the conversation so far.
Conversations are kept per job in `job_chat_messages`, until cleared.
"""
import json
import os

from dotenv import load_dotenv

load_dotenv()

import db
import llm

CVS_DIR = os.environ.get('CVS_DIR', os.path.join(os.path.dirname(__file__), 'cvs'))
OUTPUT_DIR = os.path.join(CVS_DIR, 'applications')
PROMPT = os.path.join(os.path.dirname(__file__), 'prompts', 'ask_prompt.txt')

# A question and the turns before it are capped so one long chat cannot
# grow the prompt without end; the job's own context is never cut.
MAX_QUESTION = 4000
MAX_TURNS = 20
MAX_DOCUMENT = 30000

SCHEMA = {
    'type': 'object',
    'properties': {'answer': {'type': 'string'}},
    'required': ['answer'],
}

# Fields shown to the model, in order, with their labels.
FIELDS = [
    ('title', 'Title'), ('company', 'Company'), ('location', 'Location'), ('status', 'Board status'),
    ('score', 'Score (0-10)'), ('track', 'Search track'), ('is_recruiter', 'Posted by a recruiter (1/0)'),
    ('estimated_salary', 'Salary estimate'), ('work_arrangement', 'Work arrangement'),
    ('country', 'Country'), ('region', 'Region'), ('jd_language', 'Advert language'),
    ('hiring_manager_name', 'Hiring manager / poster'), ('source', 'Found through'),
    ('link', 'Listing'), ('apply_url', 'Employer application link'), ('created_at', 'Added'),
    ('scored_by', 'Scored by'),
    ('likely_clients', "Recruiter's unnamed end client - the scorer's guess, not a fact"),
]


def docx_text(path):
    """The text of a .docx: paragraphs, then table cells and text boxes."""
    from docx import Document
    doc = Document(path)
    parts = [p.text for p in doc.paragraphs if p.text.strip()]
    for table in doc.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells if c.text.strip()]
            if cells:
                parts.append(' | '.join(dict.fromkeys(cells)))
    ns = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
    for box in doc.element.body.iter(f'{ns}txbxContent'):
        text = ' '.join(t.text or '' for t in box.iter(f'{ns}t')).strip()
        if text:
            parts.append(text)
    return '\n'.join(parts)


def documents(job_id):
    """[(file name, text)] for the documents written for the job: the .docx
    of each (the PDFs are the same text), else its PDF."""
    out = []
    if not os.path.isdir(OUTPUT_DIR):
        return out
    for folder in sorted(os.listdir(OUTPUT_DIR)):
        if not folder.endswith(f'_{job_id}'):
            continue
        path = os.path.join(OUTPUT_DIR, folder)
        names = sorted(os.listdir(path))
        stems = {os.path.splitext(n)[0] for n in names if n.endswith('.docx')}
        for name in names:
            stem, ext = os.path.splitext(name)
            try:
                if ext == '.docx':
                    text = docx_text(os.path.join(path, name))
                elif ext == '.pdf' and stem not in stems:
                    text = pdf_text(os.path.join(path, name))
                else:
                    continue
            except Exception as e:
                text = f'(could not be read: {e})'
            out.append((name, text[:MAX_DOCUMENT]))
    return out


def pdf_text(path):
    from PyPDF2 import PdfReader
    return '\n'.join(page.extract_text() or '' for page in PdfReader(path).pages)


def job_context(job_id):
    """Everything known about the job, as text; None if there is no such job."""
    conn = db.get_connection()
    conn.row_factory = __import__('sqlite3').Row
    row = conn.execute('SELECT * FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
    if not row:
        conn.close()
        return None
    job = dict(row)
    history = conn.execute('SELECT created_at, event_type, old_status, new_status, note FROM job_history '
                           'WHERE job_id = ? ORDER BY created_at', (job_id,)).fetchall()
    conn.close()
    lines = [f'{label}: {job[key]}' for key, label in FIELDS if job.get(key) not in (None, '')]
    parts = ['\n'.join(lines)]
    if job.get('reasoning'):
        parts.append('THE SCORER\'S REASONING\n' + job['reasoning'])
    if job.get('factor_scores'):
        try:
            factors = json.loads(job['factor_scores'])
            parts.append('FACTOR SCORES (0-100)\n' + '\n'.join(f'{k}: {v}' for k, v in factors.items()))
        except (TypeError, ValueError):
            pass
    if job.get('application_notes'):
        parts.append('NOTES\n' + job['application_notes'])
    if history:
        events = []
        for h in history:
            move = f"{h['old_status'] or '-'} -> {h['new_status']}" if h['new_status'] else h['event_type']
            events.append(f"{h['created_at']}: {move}" + (f" - {h['note']}" if h['note'] else ''))
        parts.append('HISTORY\n' + '\n'.join(events))
    parts.append('THE ADVERT\n' + (job.get('description') or job.get('snippet') or '(no description)'))
    for name, text in documents(job_id):
        parts.append(f'DOCUMENT WRITTEN FOR THIS APPLICATION: {name}\n{text}')
    return '\n\n'.join(parts)


def candidate_texts():
    """The candidate's CV and career dossier, as the generator reads them."""
    import generator
    try:
        cv = generator.extract_text(generator.CV_PATH)
    except Exception:
        cv = '(CV not available)'
    try:
        with open(generator.DOSSIER_PATH, encoding='utf-8') as f:
            dossier = f.read()
    except OSError:
        dossier = '(career dossier not available)'
    return cv, dossier


def messages(job_id):
    """The job's conversation, oldest first: [{role, content, model, created_at}]."""
    conn = db.get_connection()
    rows = conn.execute('SELECT role, content, model, created_at FROM job_chat_messages '
                        'WHERE job_id = ? ORDER BY id', (job_id,)).fetchall()
    conn.close()
    return [{'role': r, 'content': c, 'model': m, 'created_at': t} for r, c, m, t in rows]


def clear(job_id):
    """Delete the job's conversation; returns how many messages went."""
    conn = db.get_connection()
    n = conn.execute('DELETE FROM job_chat_messages WHERE job_id = ?', (job_id,)).rowcount
    conn.commit()
    conn.close()
    return n


def save(job_id, question, answer, model):
    """Store a question and its answer together: a question no model
    answered is not kept."""
    import datetime
    now = datetime.datetime.now().isoformat(' ', 'seconds')
    conn = db.get_connection()
    conn.executemany('INSERT INTO job_chat_messages (job_id, role, content, model, created_at) '
                     'VALUES (?, ?, ?, ?, ?)',
                     [(job_id, 'user', question, None, now), (job_id, 'assistant', answer, model, now)])
    conn.commit()
    conn.close()


def ask(job_id, question):
    """Answer a question about the job with the stored conversation as
    context, and store both. {'answer', 'model'}, or {'error'}."""
    question = (question or '').strip()[:MAX_QUESTION]
    if not question:
        return {'error': 'Ask a question.'}
    context = job_context(job_id)
    if context is None:
        return {'error': 'No such job.'}
    history = [(m['role'], m['content']) for m in messages(job_id)][-MAX_TURNS:]
    cv, dossier = candidate_texts()
    with open(PROMPT, encoding='utf-8') as f:
        template = f.read()
    # The instructions and the candidate are the same for every job: the
    # cacheable start of the prompt.
    head = template.replace('{cv_text}', cv).replace('{dossier_text}', dossier)
    cache_prefix = head[:head.index('THE JOB')]
    conversation = '\n\n'.join(f"{'ME' if role == 'user' else 'YOU'}: {text}"
                               for role, text in history) or '(this is the first question)'
    prompt = head.replace('{job_context}', context) \
                 .replace('{conversation}', conversation) \
                 .replace('{question}', question)
    result = llm.chat_json(prompt, SCHEMA, task='writing', cache_prefix=cache_prefix)
    if not result or not str(result.get('answer') or '').strip():
        return {'error': 'No model answered. Try again in a moment.'}
    answer, model = result['answer'].strip(), llm.answered_by()[1]
    save(job_id, question, answer, model)
    return {'answer': answer, 'model': model}
