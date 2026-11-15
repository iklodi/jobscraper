"""The board loads only what its cards show; the detail view gets the rest."""
import gzip
import json

import pytest

import db


@pytest.fixture
def client(tmp_path, monkeypatch):
    import app as dashboard
    path = str(tmp_path / 'jobs.db')
    monkeypatch.setattr(db, 'DB_FILE', path)
    monkeypatch.setattr(dashboard, 'DB_FILE', path)
    monkeypatch.setattr(dashboard, 'get_files_for_job', lambda job_id: [{'name': 'x.pdf', 'url': '/download/x.pdf'}])
    db.init_db()
    db.add_job('1', 'Example Role', 'Example AG', 'Lausanne', 'A long advert. ' * 500, 'https://example.com/1')
    db.update_job_status('1', 'to_apply')
    db.update_job_status('1', 'applied')
    db.add_job_note('1', 'Sent by hand')
    return dashboard.app.test_client()


def test_the_board_leaves_the_heavy_fields_out(client):
    job, = client.get('/api/jobs').get_json()
    for heavy in ('description', 'reasoning', 'application_notes', 'factor_scores', 'history', 'files'):
        assert heavy not in job
    assert job['title'] == 'Example Role' and job['status'] == 'applied'
    assert job['applied_at'] and job['updated_at'], 'the sorts still have their dates'


def test_the_detail_view_gets_the_whole_job(client):
    job = client.get('/api/jobs/1').get_json()
    assert job['description'].startswith('A long advert.')
    assert job['application_notes'] == 'Sent by hand'
    assert [h['new_status'] for h in job['history'] if h['new_status']][0] == 'applied'
    assert job['files'] == [{'name': 'x.pdf', 'url': '/download/x.pdf'}]
    assert job['track'] is None and 'applied_at' in job, 'a superset of the card, so it can replace it'
    assert client.get('/api/jobs/nope').status_code == 404


def test_json_is_gzipped_for_browsers_that_accept_it(client):
    res = client.get('/api/jobs/1', headers={'Accept-Encoding': 'gzip, deflate'})
    assert res.headers['Content-Encoding'] == 'gzip'
    assert json.loads(gzip.decompress(res.data))['job_id'] == '1'
    assert 'Content-Encoding' not in client.get('/api/jobs/1').headers
