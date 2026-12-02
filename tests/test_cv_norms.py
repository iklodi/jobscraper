"""Regional CV norms: which apply to a job, and what they change in the CV."""
import os
import base64
import io

import pytest
import PyPDF2
from docx import Document

import cv_norms
import generator

PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==')


@pytest.mark.parametrize('location, region, photo', [
    ('London, United Kingdom', 'uk_ireland', 'no'),
    ('New York, USA', 'north_america', 'no'),
    ('Zurich, Switzerland', 'dach', 'expected'),
    ('Amsterdam, Netherlands', 'southern_europe_benelux', 'optional'),
    ('Paris, France', 'southern_europe_benelux', 'expected'),
    ('Dubai, UAE', 'middle_east', 'expected'),
    ('Tokyo, Japan', 'japan', 'mandatory'),
])
def test_the_jobs_country_picks_the_norms(location, region, photo):
    norms = cv_norms.for_job(location, home='')
    assert (norms['region'], norms['photo']) == (region, photo)


def test_the_first_place_naming_a_country_decides():
    # The scorer's country, then the location line, then the addressed office.
    assert cv_norms.for_job('United Kingdom', 'London (Hybrid)', home='switzerland')['region'] == 'uk_ireland'
    assert cv_norms.for_job(None, 'London (Hybrid)', 'London, United Kingdom', home='switzerland')['region'] == 'uk_ireland'


def test_an_unknown_place_falls_back_to_the_home_country():
    assert cv_norms.for_job('Lausanne', home='switzerland')['region'] == 'dach'
    assert cv_norms.for_job('Lausanne', home='') is None


def test_a_us_employer_hiring_in_english_keeps_its_photo_free_standard():
    norms = cv_norms.for_job('Berlin, Germany', hq_country='United States', language='English', home='')
    assert norms['photo'] == 'no' and 'careers page' in norms['reasons'][0]
    # In German, or for a German employer, the local standard holds.
    assert cv_norms.for_job('Berlin, Germany', hq_country='United States', language='German', home='')['photo'] == 'expected'
    assert cv_norms.for_job('Berlin, Germany', hq_country='Germany', language='English', home='')['photo'] == 'expected'


def test_page_target_never_exceeds_the_template():
    assert cv_norms.page_target(cv_norms.for_job('London, UK', home=''), 3) == 2
    assert cv_norms.page_target(cv_norms.for_job('Sydney, Australia', home=''), 3) == 3
    assert cv_norms.page_target(None, 3) == 3


def test_the_prompt_gets_the_regions_instructions():
    block = cv_norms.prompt_block(cv_norms.for_job('Chicago, United States', home=''), 2)
    assert 'résumé' in block and 'fit on 2 pages' in block and 'age, date of birth' in block
    assert cv_norms.prompt_block(None) == ''


def cv(tmp_path, *lines, photo=True):
    doc = Document()
    first = doc.add_paragraph('Jane Doe')
    if photo:
        first.add_run().add_picture(io.BytesIO(PNG))
    for line in lines:
        doc.add_paragraph(line)
    doc.add_paragraph('')
    doc.add_paragraph('Summary ' * 20)
    path = tmp_path / 'cv.docx'
    doc.save(path)
    return str(path)


def texts(path):
    return [p.text for p in Document(path).paragraphs if p.text.strip()]


def test_uk_cv_loses_its_photo_and_date_of_birth(tmp_path):
    path = cv(tmp_path, '+41 12 345 67 89', 'Date of birth: 01.01.1990', 'Example (Switzerland)')
    done = generator.apply_cv_norms(path, cv_norms.for_job('London, UK', home=''))
    assert done == ['photo removed', 'date of birth left out']
    assert not generator._pictures(Document(path))
    assert 'Date of birth: 01.01.1990' not in texts(path)


def test_dach_cv_keeps_its_photo_or_flags_its_absence(tmp_path):
    norms = cv_norms.for_job('Zurich, Switzerland', home='')
    path = cv(tmp_path, 'Date of birth: 01.01.1990')
    assert generator.apply_cv_norms(path, norms) == []
    assert generator._pictures(Document(path)) and 'Date of birth: 01.01.1990' in texts(path)
    bare = cv(tmp_path, 'x', photo=False)
    assert generator.apply_cv_norms(bare, norms) == ['a photo is expected there, and the CV template has none']


def test_gulf_cv_states_nationality_from_the_profile(tmp_path):
    path = cv(tmp_path, '+41 12 345 67 89', 'Work permit: C')
    profile = {'work_authorization': {'nationality': 'Examplish'}}
    done = generator.apply_cv_norms(path, cv_norms.for_job('Dubai, UAE', home=''), profile)
    assert 'nationality added from profile.yaml' in done
    assert texts(path)[:4] == ['Jane Doe', '+41 12 345 67 89', 'Work permit: C', 'Nationality: Examplish']


def test_australian_cv_ends_with_referees(tmp_path):
    path = cv(tmp_path, 'x', photo=False)
    generator.apply_cv_norms(path, cv_norms.for_job('Sydney, Australia', home=''))
    assert texts(path)[-1] == 'Referees available upon request.'


def test_japan_says_what_is_not_generated(tmp_path):
    done = generator.apply_cv_norms(cv(tmp_path, 'x'), cv_norms.for_job('Tokyo, Japan', home=''))
    assert any('Rirekisho' in line for line in done)


def pdf(path, pages):
    writer = PyPDF2.PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(width=100, height=100)
    with open(path, 'wb') as f:
        writer.write(f)
    return str(path)


def test_the_dossier_joins_letter_cv_and_chosen_attachments(tmp_path, monkeypatch):
    monkeypatch.setattr(generator, 'CVS_DIR', str(tmp_path))
    (tmp_path / 'attach').mkdir()
    pdf(tmp_path / 'attach' / 'diplomas.pdf', 3)
    pdf(tmp_path / 'attach' / 'reference.pdf', 1)
    profile = {'attachments': {'diplomas': 'attach/diplomas.pdf', 'reference_letter': 'attach/reference.pdf'},
               'dossier': ['diplomas']}
    out = tmp_path / 'dossier.pdf'
    included = generator.build_dossier(str(out), pdf(tmp_path / 'cl.pdf', 1), pdf(tmp_path / 'cv.pdf', 2), profile)
    assert included == ['diplomas'] and len(PyPDF2.PdfReader(str(out)).pages) == 6
    del profile['dossier']                         # default: every attachment
    assert generator.build_dossier(str(out), str(tmp_path / 'cl.pdf'), str(tmp_path / 'cv.pdf'),
                                   profile) == ['diplomas', 'reference_letter']


def test_the_dossier_is_only_built_when_asked_for(monkeypatch):
    swiss = cv_norms.for_job('Zurich, Switzerland', home='switzerland')
    monkeypatch.delenv('BUILD_DOSSIER', raising=False)
    assert not cv_norms.dossier_wanted(swiss)
    assert 'enclosed' not in cv_norms.prompt_block(swiss), 'the letter must not promise enclosures'
    monkeypatch.setenv('BUILD_DOSSIER', '1')
    assert cv_norms.dossier_wanted(swiss)
    assert 'enclosed' in cv_norms.prompt_block(swiss)
    assert not cv_norms.dossier_wanted(cv_norms.for_job('London, United Kingdom', home='switzerland'))


def test_document_names_follow_the_setting(monkeypatch):
    import applier
    monkeypatch.delenv('DOCUMENT_NAME', raising=False)
    assert generator.document_name('CV', 'Example', '20260101', '.pdf') == '20260101_Example_CV.pdf'
    monkeypatch.setenv('DOCUMENT_NAME', 'Surname_{doc}_{company}_{date}')
    assert generator.document_name('CoverLetter', 'Example', '20260101', '.docx') == \
        'Surname_CoverLetter_Example_20260101.docx'
    monkeypatch.setenv('DOCUMENT_NAME', 'no doc here {date}')
    assert generator.document_name('CV', 'Example', '20260101', '.pdf') == '20260101_Example_CV.pdf'
    for name, kind in (('Surname_CV_Example_20260101.pdf', 'CV'), ('20260101_Example_CV.pdf', 'CV'),
                       ('Surname_CoverLetter_Example_20260101.pdf', 'CoverLetter'),
                       ('20260101_Example_Resume.pdf', 'Resume'), ('20260101_Example_Dossier.pdf', 'Dossier'),
                       ('20260101_CVS_Health_CV.pdf', 'CV'), ('1234_CVS_Pharmacist.pdf', None)):
        assert applier.document_kind(name) == kind, name


def test_the_applier_finds_documents_under_either_naming(tmp_path, monkeypatch):
    import applier
    folder = tmp_path / '20260101_Example_job1'
    folder.mkdir()
    for name in ('Surname_CV_Example_20260101.pdf', 'Surname_CoverLetter_Example_20260101.pdf',
                 'job1_Example_Advert.pdf'):
        (folder / name).write_bytes(b'%PDF-1.4')
    monkeypatch.setattr(applier, 'OUTPUT_DIR', str(tmp_path))
    cv, cl, _ = applier.application_files('job1')
    assert cv.endswith('Surname_CV_Example_20260101.pdf')
    assert cl.endswith('Surname_CoverLetter_Example_20260101.pdf')


def test_file_names_carry_a_short_company_name():
    for name, short in (("Office de l'exemple professionnel OEXP - Amt für Beispiele ABS", 'OEXP'),
                        ('International Example Committee (IXC)', 'IXC'),
                        ('Example Group Services AG', 'ExampleServices'),
                        ('Banque Exemplaire Internationale', 'BEI'),
                        ('Zürcher Beispielbank', 'ZurcherBeispielbank'),
                        ('Example AG', 'Example'),
                        ('', 'Company')):
        assert generator.short_company(name) == short, name


def test_a_removal_never_empties_a_section(tmp_path):
    doc = Document()
    for text in ('Summary of a long career, ' * 6, 'EXPERIENCE', 'Did one thing well.', 'Did another thing.',
                 'INTERESTS', 'Cycling, swimming, languages.', 'LANGUAGES', 'English (fluent)'):
        doc.add_paragraph(text)
    base, out = tmp_path / 'base.docx', tmp_path / 'out.docx'
    doc.save(base)
    generator.adapt_cv(str(base), str(out), {'cv_summary': 'New summary. ' * 10, 'cv_replacements': [],
                                             'cv_removals': ['Cycling, swimming', 'Did another thing']})
    texts = [p.text for p in Document(out).paragraphs]
    assert 'Cycling, swimming, languages.' in texts, 'the only line under INTERESTS stays'
    assert 'Did another thing.' not in texts, 'a bullet with others beside it can go'
    generator.adapt_cv(str(base), str(out), {'cv_summary': 'x' * 120, 'cv_replacements': [],
                                             'cv_removals': ['INTERESTS', 'Cycling, swimming']})
    texts = [p.text for p in Document(out).paragraphs]
    assert 'INTERESTS' not in texts and 'Cycling, swimming, languages.' not in texts, 'heading and all: allowed'


def test_french_typography_keeps_the_colon_with_its_word():
    import locales
    pairs = dict(locales.spelling('French', 'switzerland'))
    assert pairs[' :'] == ' :' and pairs[' ?'] == ' ?'
    assert ('ß', 'ss') in locales.spelling('German', 'switzerland')
    assert locales.spelling('English', 'switzerland') == ()


def test_a_long_cv_is_shrunk_until_it_fits(tmp_path):
    from docx.shared import Pt
    doc = Document()
    run = doc.add_paragraph().add_run('Text')
    run.font.size = Pt(10)
    doc.styles['Normal'].font.size = Pt(10)
    path = str(tmp_path / 'cv.docx')
    doc.save(path)
    sizes = []

    def count(pdf):                      # fits once the text is at 90% or less
        size = Document(path).paragraphs[0].runs[0].font.size.pt
        sizes.append(size)
        return 2 if size <= 9 else 3
    scale, pages = generator.fit_to_pages(path, 2, convert=lambda p: None, count=count)
    assert (scale, pages) == (0.9, 2) and sizes == [9.5, 9.0], 'each try from the original, not compounded'
    assert Document(path).styles['Normal'].font.size.pt == 9.0, 'styles shrink too'
    assert not os.path.exists(path + '.unscaled')
    scale, pages = generator.fit_to_pages(path, 1, convert=lambda p: None, count=lambda pdf: 3)
    assert scale is None and pages == 3, 'nothing fits: says so'


def test_the_page_cap_is_a_setting(monkeypatch):
    monkeypatch.setenv('CV_MAX_PAGES', '2')
    assert generator.max_cv_pages() == 2
    for value in ('', '0', 'two'):
        monkeypatch.setenv('CV_MAX_PAGES', value)
        assert generator.max_cv_pages() is None


def test_shortening_starts_with_the_summary_and_the_skills():
    norms = cv_norms.for_job('Zurich, Switzerland', home='switzerland')
    block = cv_norms.prompt_block(norms, page_limit=2)
    assert block.index('summary') < block.index('skills') < block.index('bullet points') < block.index('cv_removals')


def test_a_remote_jobs_cv_never_takes_the_headquarters_norms(monkeypatch):
    import generator
    monkeypatch.setenv('HOME_COUNTRY', 'Switzerland')
    texts = {'company_hq': 'San Francisco, United States', 'headquarters_country': 'United States'}
    assert generator.job_cv_norms(texts, None, 'Fully remote', 'remote', 'German')['region'] == 'dach'
    assert generator.job_cv_norms(texts, None, 'Remote, United Kingdom', None, 'English')['region'] == 'uk_ireland'
    assert generator.job_cv_norms(texts, None, 'Zurich, Switzerland', 'hybrid', 'English')['region'] == 'dach'   # place first
    assert generator.job_cv_norms(texts, None, '', 'onsite', 'English')['region'] == 'north_america'


def test_the_norms_the_instructions_ask_for_win(monkeypatch):
    import generator
    monkeypatch.setenv('HOME_COUNTRY', 'Switzerland')
    texts = {'company_hq': 'San Francisco, United States', 'norms_country': 'Europe'}
    norms = generator.job_cv_norms(texts, 'united states', 'New York', 'onsite', 'English')
    assert norms['region'] == 'dach' and 'as the instructions asked' in norms['reasons']
    texts['norms_country'] = 'France'
    assert generator.job_cv_norms(texts, None, 'New York', None, 'English')['country'] == 'france'
    monkeypatch.setenv('HOME_COUNTRY', 'United States')
    assert generator.asked_norms_country('Europe') is None               # home not European
