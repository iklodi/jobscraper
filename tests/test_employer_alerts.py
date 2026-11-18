"""Employers' own job-alert emails (SuccessFactors, Teamtailor): no network."""
from email.message import EmailMessage

import pytest

import db
import employer_alerts


def mail(sender, subject, html=None, text=None):
    msg = EmailMessage()
    msg['From'], msg['Subject'], msg['Message-ID'] = sender, subject, f'<{subject}@example.test>'
    msg['Date'] = 'Mon, 02 Nov 2026 10:00:00 +0000'
    msg.set_content(text or 'see the HTML part')
    if html:
        msg.add_alternative(html, subtype='html')
    return msg


SF_HTML = '''<p>You are receiving this email because you joined the Example Corp Talent Community on 1/1/26.</p>
<a href="http://careers.example.com/job/Geneva-Business-Analyst/1234567/?from=email&amp;refid=99&amp;eid=PERSONAL-ID">
Business Analyst - Geneva, CH</a>
<a href="https://careers.example.com/job/Lausanne-Manager-Business-Technology-%28Romandie%29/7654321/?eid=X">
Manager - Business Technology (Romandie) - Lausanne, Switzerland</a>
<a href="https://career5.successfactors.eu/careers?company=x&amp;navBarLevel=JOB_ALERTS">Manage your Job Alerts</a>
<a href="https://careers.example.com/unsubscribe/?eid=X">Unsubscribe</a>'''

TT_TEXT = '''Alex, 2 new jobs match your profile

  Product Owner (https://careers.example.org/jobs/111-product-owner)

  Chef de projet SI (https://careers.example.org/jobs/222-chef-de-projet-si)

Sign in to Connect (https://careers.example.org/connect/login?token=SECRET)
'''


def test_successfactors_jobs_lose_their_tracking_and_keep_title_and_place():
    system, employer, jobs = employer_alerts.parse(
        mail('examplecorp-jobnotification@noreply1.jobs2web.com', 'New jobs posted from Example Corp', SF_HTML))
    assert (system, employer) == ('SuccessFactors', 'Example Corp')
    assert jobs == [
        {'url': 'https://careers.example.com/job/Geneva-Business-Analyst/1234567/',
         'title': 'Business Analyst', 'location': 'Geneva, CH'},
        {'url': 'https://careers.example.com/job/Lausanne-Manager-Business-Technology-%28Romandie%29/7654321/',
         'title': 'Manager - Business Technology (Romandie)', 'location': 'Lausanne, Switzerland'},
    ], 'no eid or refid kept; alert-settings and unsubscribe links are not jobs'


def test_teamtailor_jobs_come_from_the_plain_text_and_sign_in_links_are_never_taken():
    system, employer, jobs = employer_alerts.parse(
        mail('no-reply@example.teamtailor-mail.com', 'Example Group : 2 new jobs match your profile', text=TT_TEXT))
    assert (system, employer) == ('Teamtailor', 'Example Group')
    assert [j['url'] for j in jobs] == ['https://careers.example.org/jobs/111-product-owner',
                                       'https://careers.example.org/jobs/222-chef-de-projet-si']
    assert jobs[0]['title'] == 'Product Owner'


def test_receipts_and_other_senders_are_not_alerts():
    receipt = mail('recruiter.name@example.teamtailor-mail.com', 'We received your application', text=TT_TEXT)
    assert employer_alerts.parse(receipt) == (None, '', [])
    assert employer_alerts.parse(mail('news@example.com', 'Newsletter', SF_HTML)) == (None, '', [])


@pytest.fixture
def board(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    db.init_db()


def test_jobs_are_queued_for_the_link_reader_with_the_employer_page_to_apply_on(board):
    _, employer, jobs = employer_alerts.parse(
        mail('examplecorp-jobnotification@noreply1.jobs2web.com', 'New jobs', SF_HTML))
    assert employer_alerts.store(employer, jobs, 'SuccessFactors') == 2
    assert employer_alerts.store(employer, jobs, 'SuccessFactors') == 0, 'the next email listing them again'
    import link_queue
    queued = link_queue.pending(10)
    assert len(queued) == 2
    conn = db.get_connection()
    row = conn.execute('SELECT title, company, location, apply_url, source, status FROM jobs '
                       'WHERE link = ?', (jobs[0]['url'],)).fetchone()
    conn.close()
    assert row == ('Business Analyst', 'Example Corp', 'Geneva, CH', jobs[0]['url'],
                   'employer alert: Example Corp', 'new')


def test_the_link_reader_keeps_what_the_email_said_when_the_page_does_not(board):
    import link_queue
    employer_alerts.store('Example Corp', [{'url': 'https://careers.example.com/job/x/1/',
                                            'title': 'Business Analyst', 'location': 'Geneva, CH'}], 'SuccessFactors')
    job_id = link_queue.pending(1)[0][0]
    link_queue.store(job_id, {'title': None, 'company': None, 'location': None}, 'An advert. ' * 40,
                     'https://careers.example.com/job/x/1/')
    conn = db.get_connection()
    row = conn.execute('SELECT title, company, location FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
    conn.close()
    assert row == ('Business Analyst', 'Example Corp', 'Geneva, CH')
