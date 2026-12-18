"""Documents in a language picked on the dashboard (Regenerate's dropdowns)."""
import json

import pytest
from docx import Document
from docx.oxml import parse_xml
from docx.oxml.ns import nsdecls

import db
import generator


@pytest.fixture
def fake_translator(monkeypatch):
    """Upper-cases every string, keeping [PLACEHOLDERS]; records the prompts."""
    prompts = []

    def ask(prompt, schema):
        prompts.append(prompt)
        items = json.loads(prompt[prompt.index('\n\n["') + 2:])
        return {'translations': [i.upper().replace('[COMPANY]', '[COMPANY]') for i in items]}
    monkeypatch.setattr(generator, 'ask_json', ask)
    return prompts


def test_formatting_stretches_are_kept(fake_translator):
    doc = Document()
    p = doc.add_paragraph()
    p.add_run('Responsibilities:').bold = True
    p.add_run(' advise customers')
    generator.translate_paragraphs([p], 'German')
    assert [(r.text, r.bold) for r in p.runs] == [('RESPONSIBILITIES:', True), (' ADVISE CUSTOMERS', None)]


def test_runs_holding_a_drawing_are_left_alone(fake_translator):
    doc = Document()
    p = doc.add_paragraph()
    p.add_run('Name')
    run = p.add_run()
    run._r.append(parse_xml(f'<w:drawing {nsdecls("w")}/>'))
    generator.translate_paragraphs([p], 'German')
    assert p.runs[0].text == 'NAME'
    assert p.runs[1]._r.find('{http://schemas.openxmlformats.org/wordprocessingml/2006/main}drawing') is not None


def test_a_short_answer_raises_rather_than_half_translating(monkeypatch):
    monkeypatch.setattr(generator, 'ask_json', lambda prompt, schema: {'translations': ['one']})
    with pytest.raises(RuntimeError):
        generator.translate_texts(['one', 'two'], 'German')


def test_english_is_no_translation():
    assert generator.is_english(None) and generator.is_english('English')
    assert not generator.is_english('German')


def letter_template(path):
    doc = Document()
    doc.add_paragraph('[COMPANY] Hiring Team\n[LOCATION]\n[DATE]')
    doc.add_paragraph('Dear hiring team,')
    doc.add_paragraph('x' * 60)
    doc.save(path)


def test_letter_header_follows_the_letter_language(tmp_path, fake_translator, monkeypatch):
    monkeypatch.setenv('HOME_COUNTRY', 'Germany')                   # Bern is abroad
    for name in ('HOME_CITY', 'HOME_CITY_FR'):
        monkeypatch.delenv(name, raising=False)
    base, out = tmp_path / 'base.docx', tmp_path / 'out.docx'
    letter_template(base)
    generator.adapt_cl(str(base), str(out), 'Bonjour,\n\nTexte.', 'Example AG', 'Example AG',
                       'Bern, Switzerland', None, 'French')
    header = Document(out).paragraphs[0].text
    # The company's name is filled in after translation, so it is never sent;
    # the department and the country come back translated.
    assert header.startswith('Example AG\nHUMAN RESOURCES\nBERN\nSWITZERLAND\n\n')
    assert header.splitlines()[-1].startswith('Le ')                     # no home town set
    assert not any('Example AG' in p for p in fake_translator)


def test_a_french_letter_to_a_named_person_in_the_home_country(tmp_path, fake_translator, monkeypatch):
    monkeypatch.setenv('HOME_COUNTRY', 'Switzerland')
    monkeypatch.setenv('HOME_CITY', 'Sion, Switzerland')
    monkeypatch.delenv('HOME_CITY_FR', raising=False)
    base, out = tmp_path / 'base.docx', tmp_path / 'out.docx'
    letter_template(base)
    generator.adapt_cl(str(base), str(out), 'Madame Doe,\n\nTexte.', 'Example SA', 'Example',
                       'Bern, Switzerland', 'Jane Doe', 'French', gender='female',
                       street='Rue Exemple 1', postcode='3000')
    lines = Document(out).paragraphs[0].text.split('\n')
    assert lines[:4] == ['Madame Jane Doe', 'Example', 'Rue Exemple 1', '3000 BERN']   # no country at home
    assert lines[4] == '' and lines[5].startswith('Sion, le ')


def test_a_german_date_and_the_first_of_the_month_in_french():
    import datetime
    import locales
    assert locales.letter_date('German', datetime.date(2026, 11, 30), 'Sion') == 'Sion, 30. November 2026'
    assert locales.letter_date('French', datetime.date(2026, 12, 1), 'Sion') == 'Sion, le 1er décembre 2026'
    assert locales.letter_date('Italian', datetime.date(2026, 11, 30)) == '30 novembre 2026'
    assert locales.letter_date('Klingon', datetime.date(2026, 11, 30)) is None


@pytest.mark.parametrize('language, gender, first, expected', [
    ('French', 'female', 'Monsieur,', 'Madame Doe,'),                 # a guessed title is corrected
    ('French', None, 'Monsieur,', 'Madame, Monsieur,'),               # unknown: never guessed
    ('German', 'male', 'Guten Tag John Doe,', 'Sehr geehrter Herr Doe,'),
    ('German', None, 'Guten Tag John Doe,', 'Guten Tag John Doe,'),
    ('English', 'female', 'Dear Jane,', 'Dear Jane,'),
])
def test_the_greeting_names_the_person_with_their_title(language, gender, first, expected):
    name = 'Jane Doe' if gender != 'male' else 'John Doe'
    assert generator.named_greeting(f'{first}\n\nText.', language, name, gender).split('\n')[0] == expected


def test_an_english_letter_names_the_person_above_the_company(tmp_path, fake_translator):
    base, out = tmp_path / 'base.docx', tmp_path / 'out.docx'
    letter_template(base)
    generator.adapt_cl(str(base), str(out), 'Dear Jane,\n\nText.', 'Example AG', 'Example',
                       'Bern, Switzerland', 'Jane Doe', 'English')
    assert Document(out).paragraphs[0].text.startswith('Jane Doe\nExample\nBern, Switzerland')


def test_english_letter_header_is_not_translated(tmp_path, fake_translator):
    base, out = tmp_path / 'base.docx', tmp_path / 'out.docx'
    letter_template(base)
    generator.adapt_cl(str(base), str(out), 'Dear Oliver,\n\nText.', 'Example AG', 'Example AG',
                       'Bern, Switzerland', None, 'English')
    assert Document(out).paragraphs[0].text.startswith('Example AG Hiring Team\nBern, Switzerland')
    assert fake_translator == []


def test_requested_letter_language_goes_into_the_prompt(monkeypatch):
    seen = []
    monkeypatch.setattr(generator.llm, 'chat_json',
                        lambda prompt, schema, **kw: seen.append(prompt) or {
                            'cv_summary': 's', 'cv_replacements': [], 'cv_removals': [],
                            'cover_letter_body': 'b', 'company_hq': 'h', 'display_company': 'd'})
    job = ('1', 'Role', 'Example AG', 'Bern', 'desc', 'x', 8, '', 'approved', '', 0, '', 0, None, 'French', '')
    generator.generate_tailored_texts(None, None, job, 'cv', 'dossier', None, 'Italian')
    assert 'cover letter in Italian' in seen[0]
    generator.generate_tailored_texts(None, None, job, 'cv', 'dossier')
    assert 'ENTIRELY IN French' in seen[1]


def test_the_letter_follows_the_recruiter_flag(monkeypatch):
    """The scorer's recruiter flag (the card's tag) reaches the letter prompt."""
    seen = []
    monkeypatch.setattr(generator, 'load_prompt', lambda name: (
        "CV {cv_text} {dossier_text}\nI am applying for the '{title}' at {company}. {recruiter_fact}"))
    monkeypatch.setattr(generator.llm, 'chat_json',
                        lambda prompt, schema, **kw: seen.append(prompt) or {
                            'cv_summary': 's', 'cv_replacements': [], 'cv_removals': [],
                            'cover_letter_body': 'b', 'company_hq': 'h', 'display_company': 'd'})
    for flag in (1, 0, None):
        job = ('1', 'Role', 'Example Staffing', 'Bern', 'desc', 'x', 8, '', 'approved', '', 0, '', flag,
               None, 'English', '')
        generator.generate_tailored_texts(None, None, job, 'cv', 'dossier')
    assert "'Example Staffing' is a recruiting agency" in seen[0]
    assert "'Example Staffing' is the employer itself" in seen[1]
    assert 'Already established' not in seen[2] and '{recruiter_fact}' not in seen[2]


def test_regenerate_passes_the_dropdowns(tmp_path, monkeypatch):
    import app as dashboard
    path = str(tmp_path / 'jobs.db')
    monkeypatch.setattr(db, 'DB_FILE', path)
    monkeypatch.setattr(dashboard, 'DB_FILE', path)
    db.init_db()
    db.add_job('1', 'Role', 'Example AG', '', 'text', 'x')
    calls = []

    class Inline:
        def __init__(self, target, args, kwargs):
            calls.append((args, kwargs))

        def start(self):
            pass
    monkeypatch.setattr('threading.Thread', Inline)
    monkeypatch.setattr(dashboard, 'WRITING', set())
    client = dashboard.app.test_client()
    db.update_job_status('1', 'applied')
    res = client.post('/api/jobs/1/regenerate', json={'instructions': '', 'cv_language': 'German',
                                                       'cl_language': 'bad; value'})
    assert res.get_json() == {'success': True, 'writing_assets': True}
    assert db.get_job_status('1') == 'applied', 'regenerating never moves the job'
    assert client.get('/api/jobs/1').get_json()['writing_assets'] is True
    assert client.post('/api/jobs/1/regenerate', json={}).status_code == 409, 'already being written'
    dashboard.WRITING.clear()
    client.post('/api/jobs/1/regenerate', json={'instructions': ''})
    assert calls[0][1]['cv_language'] == 'German' and calls[0][1]['cl_language'] is None
    assert calls[1][1]['cv_language'] is None and calls[1][1]['cl_language'] is None
    assert db.get_job_status('1') == 'applied'


def test_a_failed_regeneration_leaves_the_job_where_it_was(tmp_path, monkeypatch):
    import sqlite3
    path = str(tmp_path / 'jobs.db')
    monkeypatch.setattr(db, 'DB_FILE', path)
    db.init_db()
    db.add_job('1', 'Role', 'Example AG', '', 'text', 'x')
    db.update_job_status('1', 'to_apply')
    conn = db.get_connection()
    generator._record_failure(conn.cursor(), '1', None, 'model unreachable')
    conn.commit()
    conn.close()
    assert db.get_job_status('1') == 'to_apply'
    notes = [r[0] for r in sqlite3.connect(path).execute("SELECT note FROM job_history WHERE job_id = '1'")]
    assert 'The documents could not be written: model unreachable' in notes


def test_swiss_german_has_no_eszett(tmp_path):
    path = tmp_path / 'letter.docx'
    doc = Document()
    p = doc.add_paragraph()
    p.add_run('Mit großem Interesse').bold = True
    p.add_run(' und freundlichen Grüßen')
    doc.save(path)
    generator.apply_spelling(str(path), generator.spelling_for('German', 'Zurich, Switzerland'))
    runs = Document(path).paragraphs[0].runs
    assert [(r.text, r.bold) for r in runs] == [('Mit grossem Interesse', True), (' und freundlichen Grüssen', None)]


def test_national_spelling_follows_the_jobs_country():
    assert generator.spelling_for('German', 'Zurich, Switzerland')
    assert generator.spelling_for('German', '', 'Bern, Schweiz')
    assert not generator.spelling_for('German', 'Berlin, Germany', None)
    assert ('ß', 'ss') not in generator.spelling_for('French', 'Geneva, Switzerland'), \
        'French gets its typography only'
    assert not generator.spelling_for('German', 'Bern', 'Bern')           # no country named


def test_review_summary_counts_open_forms_apart():
    import applier
    results = ([{'status': 'ready_to_submit'}] * 2 + [{'status': 'easy_apply'}] * 22
               + [{'status': 'applied'}] * 1 + [{'status': 'failed'}] * 2)
    assert applier.review_summary(results) == ('2 form(s) left open for review, 22 Easy Apply '
                                               'left for you, 1 submitted, 2 failed')


def test_regenerating_shows_its_steps(tmp_path, monkeypatch):
    import app as dashboard
    path = str(tmp_path / 'jobs.db')
    monkeypatch.setattr(db, 'DB_FILE', path)
    monkeypatch.setattr(dashboard, 'DB_FILE', path)
    db.init_db()
    db.add_job('1', 'Role', 'Example AG', '', 'text', 'x')
    monkeypatch.setattr('importlib.reload', lambda module: module)
    client = dashboard.app.test_client()
    seen = {}

    async def generate_for_job(job_id, instructions, final_status=None, cv_language=None,
                               cl_language=None, on_progress=None):
        on_progress('Writing the CV and cover letter texts')
        on_progress('Translating the CV into French')
        seen['during'] = client.get('/api/jobs/1').get_json()
    monkeypatch.setattr(generator, 'generate_for_job', generate_for_job)
    dashboard.bg_generate('1', None)
    during = seen['during']
    assert during['writing_assets'] is True
    assert [m for _, m in during['writing_steps']] == ['Writing the CV and cover letter texts',
                                                        'Translating the CV into French']
    after = client.get('/api/jobs/1').get_json()
    assert after['writing_assets'] is False and after['writing_steps'] == []


def test_semicolons_never_reach_a_document(monkeypatch):
    assert generator.no_semicolons('I led it; however, it grew. A ; b;c') == 'I led it. However, it grew. A. B,c'
    monkeypatch.setattr(generator.llm, 'chat_json', lambda prompt, schema, **kw: {
        'cv_summary': 'Architect; advisor.', 'cv_replacements': [{'old': 'x', 'new': 'Led teams; built tools'}],
        'cv_removals': [], 'cover_letter_body': 'I apply; I fit.', 'company_hq': 'h', 'display_company': 'd'})
    job = ('1', 'Role', 'Example AG', 'Bern', 'desc', 'x', 8, '', 'approved', '', 0, '', 0, None, 'English', '')
    texts = generator.generate_tailored_texts(None, None, job, 'cv', 'dossier')
    assert ';' not in texts['cv_summary'] + texts['cover_letter_body'] + texts['cv_replacements'][0]['new']
    assert texts['cover_letter_body'] == 'I apply. I fit.'


def test_only_the_scorers_pros_reach_the_writer(monkeypatch):
    reasoning = ('Pros:\n- Fits your EA track\n- French is required and you are C1\n\n'
                 'Cons:\n- No banking background\n\nThe salary is a guess.\n\nNationals only.')
    assert generator.fit_pros(reasoning) == ['Fits your EA track', 'French is required and you are C1']
    assert generator.fit_hints('One old paragraph of reasoning.') == ''
    assert generator.fit_hints('Pros:\n- None\nCons:\n- Far away') == ''
    seen = []
    monkeypatch.setattr(generator.llm, 'chat_json', lambda prompt, schema, **kw: seen.append((prompt, kw)) or {
        'cv_summary': 's', 'cv_replacements': [], 'cv_removals': [], 'cover_letter_body': 'b',
        'company_hq': 'h', 'display_company': 'd'})
    job = ('1', 'Role', 'Example AG', 'Bern', 'desc', 'x', 8, reasoning, 'approved', '', 0, '', 0, None,
           'English', '')
    generator.generate_tailored_texts(None, None, job, 'cv', 'dossier')
    prompt, kw = seen[0]
    assert '- Fits your EA track' in prompt and 'banking' not in prompt and 'salary is a guess' not in prompt
    assert 'Fits your EA track' not in kw.get('cache_prefix', ''), 'job-specific text stays out of the cached start'


def test_the_file_names_take_the_company_the_instructions_ask_for():
    long = 'Ville de Exemple - Logement, environnement et architecture - Service informatique'
    assert generator.file_company({'file_company': 'Exemple'}, long) == 'Exemple'
    assert generator.file_company({'file_company': None}, long) == generator.short_company(long)
    assert generator.file_company({}, 'Example AG') == 'Example'


def test_a_contact_named_in_the_advert_becomes_the_addressee(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    db.init_db()
    db.add_job('1', 'Architect', 'Example', '', 'text', 'x')
    assert generator.addressee('1', None, {'addressee_name': 'Jean Exemple'}) == 'Jean Exemple'
    conn = db.get_connection()
    assert conn.execute("SELECT hiring_manager_name FROM jobs WHERE job_id = '1'").fetchone()[0] == 'Jean Exemple'
    conn.close()
    assert generator.addressee('1', 'Jane Doe', {'addressee_name': 'Jean Exemple'}) == 'Jane Doe'   # scorer's wins
    assert generator.addressee('1', None, {'addressee_name': 'Recrutement'}) is None              # not a full name


def test_a_conversion_that_writes_no_pdf_is_retried_then_raises(tmp_path, monkeypatch):
    import subprocess
    docx = tmp_path / 'cv.docx'
    docx.write_bytes(b'x')
    calls = []

    def run(cmd, **kw):
        calls.append(cmd)
        if len(calls) == 2:
            (tmp_path / 'cv.pdf').write_bytes(b'%PDF')
    monkeypatch.setattr(subprocess, 'run', run)
    monkeypatch.setattr(generator, 'pdf_fallback_fonts', lambda path: [])
    monkeypatch.setattr('time.sleep', lambda s: None)
    assert generator.convert_to_pdf_libreoffice(str(docx)).endswith('cv.pdf') and len(calls) == 2
    (tmp_path / 'cv.pdf').unlink()
    calls.clear()
    monkeypatch.setattr(subprocess, 'run', lambda cmd, **kw: calls.append(cmd))
    with pytest.raises(RuntimeError):
        generator.convert_to_pdf_libreoffice(str(docx))
    assert len(calls) == generator.SOFFICE_ATTEMPTS


def test_fitting_stops_and_restores_the_cv_when_no_pdf_can_be_made(tmp_path):
    docx = tmp_path / 'cv.docx'
    doc = Document()
    doc.add_paragraph('text')
    doc.save(docx)
    before = docx.read_bytes()

    def fail(path):
        raise RuntimeError('no PDF')
    assert generator.fit_to_pages(str(docx), 2, convert=fail, count=lambda p: 3) == (None, None)
    assert docx.read_bytes() == before


def test_a_stopped_generation_puts_the_earlier_documents_back(tmp_path, monkeypatch):
    import asyncio
    monkeypatch.setattr(generator, 'OUTPUT_DIR', str(tmp_path))
    old = tmp_path / '20260101_Example_1'
    old.mkdir()
    (old / 'cv.pdf').write_text('old')

    async def stopped_midway(job_id, *args):
        generator.set_aside_previous(job_id)
        (tmp_path / '20260102_Example_1').mkdir()          # the new, unfinished folder
        raise generator.Stopped()
    monkeypatch.setattr(generator, '_generate_for_job', stopped_midway)
    with pytest.raises(generator.Stopped):
        asyncio.run(generator.generate_for_job('1'))
    assert (old / 'cv.pdf').read_text() == 'old'
    assert not (tmp_path / '20260102_Example_1').exists()

    async def finished(job_id, *args):
        generator.set_aside_previous(job_id)
        (tmp_path / '20260102_Example_1').mkdir()
        return True
    monkeypatch.setattr(generator, '_generate_for_job', finished)
    assert asyncio.run(generator.generate_for_job('1')) is True
    assert sorted(p.name for p in tmp_path.iterdir()) == ['.previous', '20260102_Example_1']
    assert list((tmp_path / '.previous').iterdir()) == []


def test_stop_is_asked_only_of_a_job_being_written(monkeypatch):
    import app
    client = app.app.test_client()
    assert client.post('/api/jobs/x/stop-writing').status_code == 409
    monkeypatch.setattr(app, 'WRITING', {'x'})
    monkeypatch.setattr(app, 'STOP_WRITING', set())
    assert client.post('/api/jobs/x/stop-writing').get_json() == {'success': True}
    assert app.STOP_WRITING == {'x'}


def test_a_document_not_asked_for_is_carried_over(tmp_path, monkeypatch):
    monkeypatch.setattr(generator, 'OUTPUT_DIR', str(tmp_path))
    old = tmp_path / '20260101_Example_1'
    old.mkdir()
    for name in ('20260101_Example_CV.docx', '20260101_Example_CV.pdf', '20260101_Example_CoverLetter.docx',
                 '20260101_Example_CoverLetter.pdf', '20260101_Example_CoverLetter.md', '01_form.png'):
        (old / name).write_text(name)
    assert len(generator._previous_files('1', 'cover_letter')) == 3
    generator.set_aside_previous('1')
    new = tmp_path / '20260102_Example_1'
    new.mkdir()
    docx = generator.carry_over('1', 'cover_letter', str(new))
    assert docx == str(new / '20260101_Example_CoverLetter.docx')
    assert sorted(p.name for p in new.iterdir()) == ['20260101_Example_CoverLetter.docx',
                                                     '20260101_Example_CoverLetter.md',
                                                     '20260101_Example_CoverLetter.pdf']
    assert generator.carry_over('2', 'cv', str(new)) is None


def test_regenerate_takes_the_documents_to_write(tmp_path, monkeypatch):
    import app as dashboard
    path = str(tmp_path / 'jobs.db')
    monkeypatch.setattr(db, 'DB_FILE', path)
    monkeypatch.setattr(dashboard, 'DB_FILE', path)
    db.init_db()
    db.add_job('1', 'Role', 'Example AG', '', 'text', 'x')
    calls = []

    class Inline:
        def __init__(self, target, args, kwargs):
            calls.append(kwargs)

        def start(self):
            pass
    monkeypatch.setattr('threading.Thread', Inline)
    monkeypatch.setattr(dashboard, 'WRITING', set())
    client = dashboard.app.test_client()
    assert client.post('/api/jobs/1/regenerate', json={'documents': []}).status_code == 400
    for asked in (['cover_letter'], ['cv', 'cover_letter']):
        dashboard.WRITING.clear()
        assert client.post('/api/jobs/1/regenerate', json={'documents': asked}).status_code == 200
    assert calls[0]['documents'] == ['cover_letter'] and 'documents' not in calls[1]
    conn = db.get_connection()
    notes = [r[0] for r in conn.execute("SELECT note FROM job_history WHERE job_id = '1' "
                                        "AND event_type = 'regenerate_requested' ORDER BY id")]
    conn.close()
    assert notes == ['Documents: the cover letter only', None]


def test_the_town_is_left_out_beyond_commuting_distance(tmp_path, monkeypatch):
    from docx import Document
    monkeypatch.setenv('HOME_CITY', 'Sion, Switzerland')
    monkeypatch.setenv('HOME_COUNTRY', 'Switzerland')
    monkeypatch.delenv('COMMUTE_REGIONS', raising=False)
    assert generator.town_hidden('Switzerland', 'ZH', 'hybrid') is False, 'off until the regions are set'
    monkeypatch.setenv('COMMUTE_REGIONS', 'VS, VD')
    assert generator.town_hidden('Switzerland', 'ZH', 'hybrid') is True
    assert generator.town_hidden('Switzerland', 'VD', 'on-site') is False
    assert generator.town_hidden('Switzerland', 'ZH', 'remote') is False
    assert generator.town_hidden('Germany', '', 'hybrid') is True
    assert generator.town_hidden(None, None, None, 'Paris, France') is True
    assert generator.town_hidden('Switzerland', '', 'on-site') is True, 'an unknown region'

    path = str(tmp_path / 'letter.docx')
    doc = Document()
    p = doc.add_paragraph()
    for part in ('Sion (', 'Switzerland', ')'):
        p.add_run(part).bold = True
    doc.add_paragraph('Example AG, Sion, Switzerland')
    doc.add_paragraph('Jane Doe\nExample AG\n\nSion, le 1er décembre 2026')
    doc.add_paragraph('From Sion, I follow your work closely.')
    doc.save(path)
    assert generator.hide_home_town(path) is True
    doc = Document(path)
    assert [p.text for p in doc.paragraphs] == [
        'Switzerland', 'Example AG, Switzerland', 'Jane Doe\nExample AG\n\nLe 1er décembre 2026',
        'From Sion, I follow your work closely.']
    assert all(r.bold for r in doc.paragraphs[0].runs)
    assert generator.hide_home_town(path) is False


def test_refresh_dates_changes_the_letter_and_the_names(tmp_path, monkeypatch):
    """Refresh dates: today's date in the letter and in the file and folder
    names; the CV is only renamed, and only the letter is converted again."""
    import datetime
    import os
    from docx import Document
    import generator
    monkeypatch.setattr(generator, 'OUTPUT_DIR', str(tmp_path))
    folder = tmp_path / '20260105_Example_job-1'
    folder.mkdir()
    old, new = datetime.date(2026, 1, 5), datetime.date(2026, 2, 1)
    letter = Document()
    letter.add_paragraph('Example AG\n\nSion, le 5 janvier 2026')
    letter.add_paragraph('Madame, Monsieur,')
    letter.save(str(folder / '20260105_Example_CoverLetter.docx'))
    Document().save(str(folder / '20260105_Example_CV.docx'))
    (folder / '20260105_Example_CV.pdf').write_bytes(b'cv')
    (folder / '20260105_Example_CoverLetter.pdf').write_bytes(b'old')
    (folder / 'job-1_run.json').write_text('{}')
    converted = []

    def convert(path):
        converted.append(os.path.basename(path))
        open(os.path.splitext(path)[0] + '.pdf', 'wb').write(b'new')

    result = generator.refresh_dates('job-1', today=new, convert=convert)
    assert result['changed'] and result['folder'] == '20260201_Example_job-1' and not result['note']
    assert converted == ['20260105_Example_CoverLetter.docx']
    now = tmp_path / '20260201_Example_job-1'
    assert sorted(os.listdir(now)) == ['20260201_Example_CV.docx', '20260201_Example_CV.pdf',
                                       '20260201_Example_CoverLetter.docx', '20260201_Example_CoverLetter.pdf',
                                       'job-1_run.json']
    assert (now / '20260201_Example_CoverLetter.pdf').read_bytes() == b'new'
    assert (now / '20260201_Example_CV.pdf').read_bytes() == b'cv'
    text = Document(str(now / '20260201_Example_CoverLetter.docx')).paragraphs[0].text
    assert text.endswith('Sion, le 1er février 2026') and 'janvier' not in text
    # A second time the same day: nothing to do.
    assert generator.refresh_dates('job-1', today=new, convert=convert)['changed'] is False
    assert len(converted) == 1


def test_refresh_dates_numeric_date_and_no_documents(tmp_path, monkeypatch):
    import datetime
    from docx import Document
    import pytest
    import generator
    monkeypatch.setattr(generator, 'OUTPUT_DIR', str(tmp_path))
    with pytest.raises(ValueError):
        generator.refresh_dates('job-2')
    path = tmp_path / 'letter.docx'
    doc = Document()
    doc.add_paragraph('05.01.2026')
    doc.add_paragraph('I started on 05.01.2025.')
    doc.save(str(path))
    assert generator.redate_docx(str(path), datetime.date(2026, 1, 5), datetime.date(2026, 2, 1)) == 1
    assert [p.text for p in Document(str(path)).paragraphs] == ['01.02.2026', 'I started on 05.01.2025.']


def test_convert_existing_only_converts_the_word_documents(tmp_path, monkeypatch):
    import os
    import pytest
    import generator
    monkeypatch.setattr(generator, 'OUTPUT_DIR', str(tmp_path))
    with pytest.raises(ValueError):
        generator.convert_existing('job-3')
    folder = tmp_path / '20260105_Example_job-3'
    folder.mkdir()
    for name in ('20260105_Example_CV.docx', '20260105_Example_CoverLetter.docx', 'notes.docx',
                 '~$260105_Example_CV.docx', '20260105_Example_CV.md'):
        (folder / name).write_bytes(b'x')
    seen = []
    result = generator.convert_existing('job-3', convert=lambda path: seen.append(os.path.basename(path)))
    assert seen == result['converted'] == ['20260105_Example_CV.docx', '20260105_Example_CoverLetter.docx']
    assert not result['note']
    assert sorted(os.listdir(folder)) == sorted(['20260105_Example_CV.docx', '20260105_Example_CoverLetter.docx',
                                                 'notes.docx', '~$260105_Example_CV.docx', '20260105_Example_CV.md'])
