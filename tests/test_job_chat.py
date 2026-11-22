"""Ask about this job (job_chat.py, POST /api/jobs/<id>/ask)."""
import pytest
from docx import Document

import db
import job_chat


@pytest.fixture
def job(tmp_path, monkeypatch):
    path = str(tmp_path / 'jobs.db')
    monkeypatch.setattr(db, 'DB_FILE', path)
    db.init_db()
    db.add_job('1', 'Solution Architect', 'Example AG', 'Bern', 'We want SAP and TOGAF.', 'x')
    conn = db.get_connection()
    conn.execute("UPDATE jobs SET score = 7.5, reasoning = 'Good SAP fit.' WHERE job_id = '1'")
    conn.commit()
    conn.close()
    folder = tmp_path / 'applications' / '20260101_Example_1'
    folder.mkdir(parents=True)
    letter = Document()
    letter.add_paragraph('Dear hiring team, I bring SAP depth.')
    letter.save(folder / '20260101_Example_CoverLetter.docx')
    (folder / '20260101_Example_CoverLetter.pdf').write_bytes(b'not read: the .docx is')
    monkeypatch.setattr(job_chat, 'OUTPUT_DIR', str(tmp_path / 'applications'))
    monkeypatch.setattr(job_chat, 'candidate_texts', lambda: ('CV TEXT', 'DOSSIER TEXT'))
    return path


def test_the_question_goes_with_everything_about_the_job(job, monkeypatch):
    seen = {}

    def chat_json(prompt, schema, **kw):
        seen.update(prompt=prompt, **kw)
        return {'answer': 'Stress TOGAF.'}
    monkeypatch.setattr(job_chat.llm, 'chat_json', chat_json)
    monkeypatch.setattr(job_chat.llm, 'answered_by', lambda: ('claude', 'model-x'))
    job_chat.save('1', 'Is it a fit?', 'Yes.', 'model-x')
    assert job_chat.ask('1', 'What should I stress?') == {'answer': 'Stress TOGAF.', 'model': 'model-x'}
    prompt = seen['prompt']
    for part in ('CV TEXT', 'DOSSIER TEXT', 'We want SAP and TOGAF.', 'Good SAP fit.', 'Score (0-10): 7.5',
                 'I bring SAP depth.', 'ME: Is it a fit?', 'YOU: Yes.', 'What should I stress?'):
        assert part in prompt
    assert 'not read' not in prompt
    assert 'Example AG' not in seen['cache_prefix'] and 'DOSSIER TEXT' in seen['cache_prefix']


def test_the_conversation_is_kept_until_cleared(job, monkeypatch):
    monkeypatch.setattr(job_chat.llm, 'chat_json', lambda *a, **kw: {'answer': 'Because.'})
    monkeypatch.setattr(job_chat.llm, 'answered_by', lambda: ('claude', 'model-x'))
    job_chat.ask('1', 'Why?')
    assert [(m['role'], m['content'], m['model']) for m in job_chat.messages('1')] == [
        ('user', 'Why?', None), ('assistant', 'Because.', 'model-x')]
    assert job_chat.messages('2') == []
    assert job_chat.clear('1') == 2 and job_chat.messages('1') == []


def test_no_question_no_job_no_model(job, monkeypatch):
    monkeypatch.setattr(job_chat.llm, 'chat_json', lambda *a, **kw: None)
    assert job_chat.ask('1', '  ') == {'error': 'Ask a question.'}
    assert job_chat.ask('nope', 'Why?') == {'error': 'No such job.'}
    assert 'error' in job_chat.ask('1', 'Why?')
    assert job_chat.messages('1') == [], 'an unanswered question is not kept'


def test_the_endpoint(job, monkeypatch):
    import app as dashboard
    monkeypatch.setattr(dashboard, 'DB_FILE', job)
    monkeypatch.setattr('importlib.reload', lambda module: module)
    client = dashboard.app.test_client()
    monkeypatch.setattr(job_chat.llm, 'chat_json', lambda *a, **kw: {'answer': 'Because.'})
    monkeypatch.setattr(job_chat.llm, 'answered_by', lambda: ('claude', 'm'))
    assert client.post('/api/jobs/1/ask', json={'question': 'Why?'}).get_json() == {'answer': 'Because.', 'model': 'm'}
    assert [m['content'] for m in client.get('/api/jobs/1/chat').get_json()] == ['Why?', 'Because.']
    assert client.delete('/api/jobs/1/chat').get_json() == {'deleted': 2}
    assert client.get('/api/jobs/1/chat').get_json() == []
    assert client.post('/api/jobs/1/ask', json={'question': ''}).status_code == 400
