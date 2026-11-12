"""Adverts added through the + button as a PDF link, an uploaded PDF or
pasted text: read, recorded and scored onto To Do. No network, no model."""

import asyncio
import sqlite3

import pytest

import applier
import db
import generate_from_url as g

ADVERT = ('Example AG is hiring an Enterprise Architect in Bern. ' * 8).strip()


def tiny_pdf(text):
    """A one-page PDF with `text` on it, built by hand."""
    stream = f'BT /F1 12 Tf 72 720 Td ({text}) Tj ET'.encode()
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R '
               b'/Resources << /Font << /F1 5 0 R >> >> >>',
               b'<< /Length %d >>\nstream\n' % len(stream) + stream + b'\nendstream',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    out, offsets = b'%PDF-1.4\n', []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b'%d 0 obj\n' % i + body + b'\nendobj\n'
    xref = len(out)
    out += b'xref\n0 %d\n0000000000 65535 f \n' % (len(objects) + 1)
    out += b''.join(b'%010d 00000 n \n' % o for o in offsets)
    out += b'trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n' % (len(objects) + 1, xref)
    return out


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    monkeypatch.setenv('CVS_DIR', str(tmp_path))
    db.init_db()
    monkeypatch.setattr(g, 'extract_metadata', lambda text, title: {
        'title': 'Enterprise Architect', 'company': 'Example AG', 'location': 'Bern, Switzerland',
        'jd_language': 'English', 'hiring_manager_name': None})
    scored = []

    def evaluate_single_job(job_id, instructions):
        scored.append(job_id)
        conn = db.get_connection()
        conn.execute("UPDATE jobs SET score = 5.5, status = 'scored' WHERE job_id = ?", (job_id,))
        conn.commit()
        conn.close()
    monkeypatch.setattr(g, 'evaluate_single_job', evaluate_single_job)
    return tmp_path, scored


def row(job_id):
    conn = sqlite3.connect(db.DB_FILE)
    r = conn.execute('SELECT status, link, source, description FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
    conn.close()
    return r


def test_the_text_of_a_pdf_is_read():
    assert 'Enterprise Architect' in g.pdf_text(tiny_pdf('Enterprise Architect wanted'))


def test_a_pasted_advert_is_scored_onto_to_do(board):
    tmp, scored = board
    result = asyncio.run(g.run_for_text(ADVERT))
    assert result['ok'] and result['job_id'].startswith('text-') and scored == [result['job_id']]
    status, link, source, description = row(result['job_id'])
    assert (status, link, source) == ('to_apply', None, 'text'), 'on To Do whatever it scores'
    again = asyncio.run(g.run_for_text('  ' + ADVERT + '\n'))
    assert again['job_id'] == result['job_id'], 'the same advert pasted twice is one job'
    assert not asyncio.run(g.run_for_text('too short'))['ok']


def test_an_uploaded_pdf_is_kept_with_the_job(board):
    tmp, _ = board
    data = tiny_pdf('x')
    result = asyncio.run(g.run_for_text(ADVERT, source='pdf', pdf=data))
    assert row(result['job_id'])[2] == 'pdf'
    assert (tmp / 'jobs' / f"{result['job_id']}_advert.pdf").read_bytes() == data


def test_a_pdf_link_is_downloaded_not_opened_in_a_browser(board, monkeypatch):
    url = 'https://www.example.com/files/Stelleninserat-Architect.pdf'
    monkeypatch.setattr(g, 'is_pdf_link', lambda u: True)
    monkeypatch.setattr(g, 'read_pdf_link', lambda u: {'description': ADVERT, 'title': 'Stelleninserat Architect',
                                                       'final_url': u, 'status': 200, 'page_text': '',
                                                       'pdf': b'%PDF'})
    monkeypatch.setattr(g, 'async_playwright', lambda: pytest.fail('no browser for a PDF'))
    result = asyncio.run(g.run_for_url(url))
    assert result['ok']
    assert row(result['job_id'])[1] == url


def test_jobs_without_an_application_page_ask_for_the_employer_link():
    assert applier.plan_start(None, None, None, safe=False) == ('needs_link', None)
    assert applier.plan_start('https://example.com/advert.pdf', None, None, safe=True) == ('needs_link', None)
    assert applier.plan_start('https://example.com/advert.pdf', 'https://example.com/apply', None, safe=True) \
        == ('direct', 'https://example.com/apply')


def test_the_dashboard_takes_text_and_pdfs(tmp_path, monkeypatch):
    import io
    import app as dashboard
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    started = []
    monkeypatch.setattr(dashboard, 'start_add_text',
                        lambda text, instructions, source, pdf=None: (started.append((source, len(text))), ('{}', 200))[1])
    client = dashboard.app.test_client()
    client.post('/api/jobs/from-text', json={'text': ADVERT})
    res = client.post('/api/jobs/from-pdf', data={'file': (io.BytesIO(b'not a pdf'), 'x.pdf')},
                      content_type='multipart/form-data')
    assert res.status_code == 400
    client.post('/api/jobs/from-pdf', data={'file': (io.BytesIO(tiny_pdf('Architect wanted')), 'ad.pdf')},
                content_type='multipart/form-data')
    assert [s for s, _ in started] == ['text', 'pdf']
