import db
import os
import json
import re
import datetime
from docx import Document
from docx.shared import Pt
import subprocess
import sys
from groq import Groq
from google import genai
import time
import progress_tracker
import locales
import cv_norms
import llm
from evaluate import any_model_configured
from playwright.async_api import async_playwright
import PyPDF2

CVS_DIR = os.environ.get('CVS_DIR', 'cvs')

def get_pdf_page_count(pdf_path):
    try:
        with open(pdf_path, 'rb') as f:
            reader = PyPDF2.PdfReader(f)
            return len(reader.pages)
    except Exception as e:
        print(f"Error reading PDF page count for {pdf_path}: {e}")
        return None

def load_prompt(filename):
    path = os.path.join(os.path.dirname(__file__), 'prompts', filename)
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()

# Models
CV_TEMPLATE_NAME = os.environ.get('CV_TEMPLATE_NAME', 'Base_CV_Template.docx')
DOSSIER_NAME = os.environ.get('DOSSIER_NAME', 'Career_Dossier.md')
CL_TEMPLATE_NAME = os.environ.get('CL_TEMPLATE_NAME', 'Base_CL_Template.docx')

CV_PATH = os.path.join(CVS_DIR, 'docs', CV_TEMPLATE_NAME)
DOSSIER_PATH = os.path.join(CVS_DIR, 'docs', DOSSIER_NAME)
CL_PATH = os.path.join(CVS_DIR, 'docs', CL_TEMPLATE_NAME)
OUTPUT_DIR = os.path.join(CVS_DIR, 'applications')
# Fallback cascades are shared with evaluate.py. This file used to pin one model
# of each, and the Groq one was retired, so generation had no working fallback.

# Infomaniak only accepts response_format 'json_schema', so Task 1-5 of the
# generator prompt are restated here as a shape.
GEN_SCHEMA = {
    'type': 'object',
    'properties': {
        'cv_summary': {'type': 'string'},
        'cv_replacements': {
            'type': 'array',
            'items': {'type': 'object',
                      'properties': {'old': {'type': 'string'},
                                     'new': {'type': 'string'}},
                      'required': ['old', 'new']},
        },
        'cv_removals': {'type': 'array', 'items': {'type': 'string'}},
        'cover_letter_body': {'type': 'string'},
        'company_hq': {'type': 'string'},
        'display_company': {'type': 'string'},
        # Where the employer is headquartered, for cv_norms' multinational rule.
        'headquarters_country': {'type': ['string', 'null']},
        # The addressee block: the named person's title, and the office's
        # street and postcode when the advert states them.
        'hiring_manager_gender': {'type': ['string', 'null']},
        'office_street': {'type': ['string', 'null']},
        'office_postcode': {'type': ['string', 'null']},
        # The company in the file names, when the candidate's instructions name one.
        'file_company': {'type': ['string', 'null']},
        # The person the advert names, when the scorer recorded none.
        'addressee_name': {'type': ['string', 'null']},
        # CV norms the candidate's instructions ask for.
        'norms_country': {'type': ['string', 'null']},
    },
    'required': ['cv_summary', 'cv_replacements', 'cv_removals',
                 'cover_letter_body', 'company_hq', 'display_company', 'headquarters_country',
                 'hiring_manager_gender', 'office_street', 'office_postcode', 'file_company',
                 'addressee_name', 'norms_country'],
}


def get_groq_client():
    api_key = os.environ.get("GROQ_API_KEY")
    if not api_key:
        return None
    return Groq(api_key=api_key)

def get_gemini_client():
    api_key = os.environ.get("GEMINI_API_KEY")
    if not api_key:
        return None
    return genai.Client(api_key=api_key)

def track_vocabulary(job_id):
    """A line for the prompt naming the job's search track, so the CV and the
    letter speak that track's language - requirements and user stories for a
    business analyst, not architecture. Empty for a job with no track."""
    conn = db.get_connection()
    row = conn.execute('SELECT track FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
    conn.close()
    track = row[0] if row else None
    if not track or track == 'Other':
        return ''
    import scraper
    about = dict(scraper.get_tracks()).get(track, '')
    return (f"\nThis role belongs to my '{track}' job-search track"
            + (f" ({about})" if about else '')
            + ". Present my experience in the vocabulary and priorities of that kind of role, "
              "from what the Career Dossier actually contains.\n")


def fit_pros(reasoning):
    """The points under "Pros:" in the scorer's reasoning. The Cons and any
    remark after the lists are never passed on: a letter must not start
    defending gaps the employer has not raised."""
    pros, inside = [], False
    for line in (reasoning or '').splitlines():
        line = line.strip().replace('**', '')
        if re.fullmatch(r'(pros|cons)\s*:?', line, re.I):
            inside = line.lower().startswith('pros')
        elif inside and re.match(r'[-•*]\s+', line):
            point = re.sub(r'^[-•*]\s+', '', line)
            if point.lower().rstrip('.') != 'none':
                pros.append(point)
        elif line:
            inside = False
    return pros


def fit_hints(reasoning):
    """The prompt block that hands the writer the scorer's Pros, or ''."""
    pros = fit_pros(reasoning)
    if not pros:
        return ''
    return ("\nWHY THIS JOB FITS ME, from my own screening of the advert (the notes address me as \"you\"). "
            "Treat them as hints for what to bring forward in the summary and the letter. Use a point only "
            "where my CV and dossier support it, say it in my own words, and never mention a screening, "
            "a score or these notes:\n" + '\n'.join(f'- {p}' for p in pros) + '\n')


def generate_tailored_texts(groq_client, gemini_client, job, cv_text, dossier_text, custom_instructions=None,
                            cl_language=None, norms_text=''):
    job_id, title, company, location, description, link, score, reasoning, status, created_at, is_promoted, estimated_salary, is_recruiter, hiring_manager_name, jd_language, application_notes = job
    
    address_name = hiring_manager_name.split()[0] if hiring_manager_name else "the hiring manager"
    if cl_language:
        language_instruction = f"- Language Instruction: The user asked for the cover letter in {cl_language}. YOU MUST WRITE THE COVER LETTER ENTIRELY IN {cl_language}, the greeting and the closing formula included, whatever language the job description is in."
    else:
        language_instruction = f"- Language Instruction: The job description is in {jd_language}. Unless the user's custom instructions ask for another language, YOU MUST WRITE THE COVER LETTER ENTIRELY IN {jd_language}, the greeting and the closing formula included (never \"Dear\" or \"Sincerely\" in a letter that is not in English)." if jd_language else ""
    # How a stranger is greeted in the letter's language (locales.py).
    note = locales.greeting_note(cl_language or jd_language)
    if note and language_instruction:
        language_instruction += ' ' + note
    
    candidate_name = os.environ.get('CANDIDATE_NAME', 'Jane Doe')
    
    track_instruction = track_vocabulary(job_id)
    # Whether the company is an agency: the scorer decided it once (the card's
    # Recruiter tag), so the letter follows it instead of deciding again.
    if is_recruiter:
        recruiter_fact = (f"Already established for this job: '{company}' is a recruiting agency or job board "
                          f"advertising for a client, not the employer.")
    elif is_recruiter is not None and is_recruiter != '':
        recruiter_fact = (f"Already established for this job: '{company}' is the employer itself, "
                          f"not a recruiting agency.")
    else:
        recruiter_fact = ''

    custom_block = f"\nCRITICAL CUSTOM INSTRUCTIONS FROM THE USER (these override any conflicting rules below, including Task 5; an instruction about the file names concerns Task 8 only):\n{custom_instructions}\n" if custom_instructions else ""

    prompt_template = load_prompt('generator_prompt.txt')
    prompt = prompt_template.replace('{custom_instructions}', custom_block) \
                            .replace('{title}', title) \
                            .replace('{company}', company) \
                            .replace('{location}', location or '') \
                            .replace('{description}', description) \
                            .replace('{cv_text}', cv_text) \
                            .replace('{dossier_text}', dossier_text) \
                            .replace('{address_name}', address_name) \
                            .replace('{hiring_manager}', hiring_manager_name or 'not known') \
                            .replace('{candidate_name}', candidate_name) \
                            .replace('{language_instruction}', language_instruction) \
                            .replace('{track_instruction}', track_instruction) \
                            .replace('{recruiter_fact}', recruiter_fact) \
                            .replace('{fit_hints}', fit_hints(reasoning)) \
                            .replace('{cv_norms}', norms_text)
    # The CV and dossier are the same for every job: the cacheable start.
    cache_prefix = prompt_template[:prompt_template.index("I am applying for the '{title}'")] \
        .replace('{cv_text}', cv_text).replace('{dossier_text}', dossier_text)
        
    # Every provider, in LLM_PROVIDERS order (llm.py); a round where none
    # answers is usually a quota, so wait and try again before giving up.
    result = None
    for attempt in range(4):
        result = llm.chat_json(prompt, GEN_SCHEMA, task='writing', cache_prefix=cache_prefix)
        if result:
            break
        if not llm.configured():
            break
        if attempt < 3:
            print(f"No provider answered; trying again in {10 * (attempt + 1)} seconds...")
            time.sleep(10 * (attempt + 1))
    if not result:
        raise Exception('Failed to generate documents: no model provider answered '
                        '(see the log above for each one\'s error).')

    # Aggressive post-processing fallback just in case the AI ignores the prompt
    for key in ('cv_summary', 'cover_letter_body'):
        result[key] = no_semicolons(result[key].replace('—', ' - ').replace('–', ' - '))
    for item in result.get('cv_replacements') or []:
        if isinstance(item, dict) and isinstance(item.get('new'), str):
            item['new'] = no_semicolons(item['new'])
    return result


def no_semicolons(text):
    """The candidate never writes semicolons: one between two clauses becomes
    a full stop and a capital, any other a comma."""
    text = re.sub(r'\s*;[ \t]+(\w)', lambda m: '. ' + m.group(1).upper(), text or '')
    return re.sub(r'\s*;', ',', text)

def extract_text(file_path):
    doc = Document(file_path)
    return "\n".join([p.text for p in doc.paragraphs])

def adapt_cv(base_cv_path, new_cv_path, texts):
    doc = Document(base_cv_path)
    summary_text = texts.get('cv_summary', '')
    replacements = texts.get('cv_replacements', [])
    removals = texts.get('cv_removals', [])
    
    # Removals never empty a section: the only text under a heading
    # ("INTERESTS", "LANGUAGES") stays unless the heading itself is removed -
    # asked to shorten the CV, the model took the interests line and left
    # the heading standing alone.
    paragraphs = [p for p in doc.paragraphs if p.text.strip()]
    is_heading = lambda t: len(t) <= 40 and t.upper() == t and any(c.isalpha() for c in t)
    section_of, current = {}, None
    for p in paragraphs:
        text = p.text.strip()
        if is_heading(text):
            current = p
        else:
            section_of[p._p] = current
    removed = set()
    wanted = lambda text: any(rem.strip() and rem.strip() in text for rem in removals)

    def only_text_left(p):
        heading = section_of.get(p._p)
        if heading is None or wanted(heading.text.strip()):
            return False
        # Keyed by the XML element: python-docx makes new paragraph objects
        # on every access, so the objects themselves never compare equal.
        return not any(section_of.get(q._p) is heading and q._p is not p._p and q._p not in removed
                       for q in paragraphs)

    replaced_summary = False
    for p in doc.paragraphs:
        p_text = p.text.strip()
        if not p_text:
            continue
            
        # 1. Replace Summary
        if len(p_text) > 100 and not replaced_summary:
            if p.runs:
                p.runs[0].text = summary_text
                for r in p.runs[1:]:
                    r.text = ""
            else:
                p.text = summary_text
            replaced_summary = True
            continue
            
        # 2. Check Removals
        if wanted(p_text) and not only_text_left(p):
            removed.add(p._p)
            delete_paragraph(p)
            continue
            
        # 3. Check Replacements
        for rep in list(replacements):
            old_val = rep.get('old', '').strip()
            new_val = rep.get('new', '')
            if old_val and new_val and old_val in p_text:
                import re
                # Use regex with word boundaries to prevent partial word replacements like "Architect" replacing inside "Architecture"
                # If old_val contains special characters, re.escape handles them.
                pattern = r'\b' + re.escape(old_val) + r'\b'
                if re.search(pattern, p.text):
                    full_text = re.sub(pattern, new_val, p.text)
                    font_name = "Verdana"
                    font_size = None
                    if p.runs:
                        if p.runs[0].font.name:
                            font_name = p.runs[0].font.name
                        if p.runs[0].font.size:
                            font_size = p.runs[0].font.size
                            
                    p.clear()
                    run = p.add_run(full_text)
                    run.font.name = font_name
                    if font_size:
                        run.font.size = font_size
                    
                    replacements.remove(rep)
                    break
                elif old_val == p_text:
                    # Fallback for exact matches where word boundaries might fail (e.g. symbols)
                    replace_text_in_paragraph(p, old_val, new_val)
                    replacements.remove(rep)
                    break
                
    doc.save(new_cv_path)

PERSONAL_DETAILS = {
    'date_of_birth': r'date of birth|\bborn\b|\bDOB\b|geburtsdatum|date de naissance|data di nascita|'
                     r'fecha de nacimiento',
    'age': r'^\s*(age|alter|âge|età|edad)\s*[:\-]',
    'marital_status': r'marital status|civil status|état civil|zivilstand|familienstand|stato civile|estado civil',
    'nationality': r'nationality|nationalit[éäà]|staatsangehörigkeit|citizenship|nacionalidad',
    'gender': r'\bgender\b|^\s*sex\s*:|geschlecht|^\s*sexe\s*:',
}
DETAIL_LABELS = {'date_of_birth': 'date of birth', 'age': 'age', 'marital_status': 'marital status',
                 'nationality': 'nationality', 'gender': 'gender'}
PICTURE = '{http://schemas.openxmlformats.org/drawingml/2006/main}blip'
DRAWING = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}drawing'


def _pictures(doc):
    return [d for d in doc.element.body.iter(DRAWING) if next(d.iter(PICTURE), None) is not None]


def _insert_after(paragraph, text):
    """A new paragraph after `paragraph`, in its formatting."""
    import copy
    new = copy.deepcopy(paragraph._p)
    for drawing in list(new.iter(DRAWING)):
        drawing.getparent().remove(drawing)
    paragraph._p.addnext(new)
    from docx.text.paragraph import Paragraph
    added = Paragraph(new, paragraph._parent)
    runs = added.runs
    if runs:
        runs[0].text = text
        for run in runs[1:]:
            run.text = ''
    else:
        added.add_run(text)
    return added


def load_profile():
    """CVS_DIR/profile.yaml, or {} when there is none."""
    import yaml
    path = os.path.join(CVS_DIR, 'profile.yaml')
    if not os.path.exists(path):
        return {}
    with open(path, encoding='utf-8') as f:
        return yaml.safe_load(f) or {}


def apply_cv_norms(path, norms, profile=None):
    """Apply the job's regional CV norms (cv_norms.py) to a written CV: the
    photo, personal-detail lines, the referees line. Returns what was done and
    what the candidate should know, as sentences for the job's history."""
    import re
    if not norms:
        return []
    profile = profile or {}
    doc = Document(path)
    done = []
    pictures = _pictures(doc)
    if norms['photo'] == 'no' and pictures:
        for drawing in pictures:
            drawing.getparent().remove(drawing)
        done.append('photo removed')
    elif norms['photo'] in ('expected', 'mandatory') and not pictures:
        done.append(f"a photo is {norms['photo']} there, and the CV template has none")
    paragraphs = [p for p in doc.paragraphs if p.text.strip()]
    for detail in norms.get('omit', ()):
        pattern = re.compile(PERSONAL_DETAILS[detail], re.I)
        for p in paragraphs:
            if len(p.text) < 120 and pattern.search(p.text) and p._p.getparent() is not None:
                delete_paragraph(p)
                done.append(f'{DETAIL_LABELS[detail]} left out')
        paragraphs = [p for p in doc.paragraphs if p.text.strip()]
    text = '\n'.join(p.text for p in paragraphs)
    if 'nationality' in norms.get('include', ()) and not re.search(PERSONAL_DETAILS['nationality'], text, re.I):
        nationality = ((profile.get('work_authorization') or {}).get('nationality') or '').strip()
        # The header block: the short lines before the first blank paragraph.
        header = None
        for p in doc.paragraphs:
            if not p.text.strip():
                break
            header = p
        if nationality and header is not None:
            _insert_after(header, f'Nationality: {nationality}')
            done.append('nationality added from profile.yaml')
        else:
            done.append('nationality is expected there - add work_authorization.nationality to profile.yaml')
    if 'visa_status' in norms.get('include', ()) and not re.search(r'visa|permit|residen|bewilligung|permis',
                                                                    text, re.I):
        done.append('visa or residence status is expected there, and the CV states none')
    if norms.get('referees') and not re.search(r'referee', text, re.I) and paragraphs:
        _insert_after(paragraphs[-1], 'Referees available upon request.')
        done.append('"Referees available upon request" added')
    doc.save(path)
    if norms.get('warning'):
        done.append(norms['warning'])
    done += norms.get('reasons', [])
    return done


DEFAULT_DOCUMENT_NAME = '{date}_{company}_{doc}'
SHORT_COMPANY_LENGTH = 20
LEGAL_FORMS = {'ag', 'sa', 'gmbh', 'sarl', 'sagl', 'ltd', 'limited', 'inc', 'llc', 'llp', 'plc', 'se',
               'nv', 'bv', 'spa', 'srl', 'sas', 'kg', 'co', 'corp', 'corporation', 'group', 'holding'}
NAME_FILLERS = {'de', 'du', 'des', 'la', 'le', 'les', 'l', 'd', 'of', 'the', 'and', 'for', 'fur', 'und',
                'der', 'die', 'das', 'et', 'di', 'del', 'della', 'y', 'en'}


def file_company(texts, company):
    """The company as the file names carry it: the name the candidate's
    instructions asked for (the model's `file_company`), else the job's."""
    asked = str((texts or {}).get('file_company') or '').strip()
    if asked.lower() in ('', 'null', 'none'):
        asked = ''
    return short_company(asked or company)


def short_company(company, limit=SHORT_COMPANY_LENGTH):
    """The company as file names carry it: letters and digits only, plain
    ASCII ("für" -> "fur": some upload forms reject the rest), and short.
    Its acronym whenever it has one - a word of 3-8 capitals, one in
    brackets included ("Office de l'exemple professionnel OEXP - Amt für
    Beispiele ABS" -> "OEXP", "International Example Committee (IXC)" ->
    "IXC", "XYZ Group Services AG" -> "XYZ"); else the name CamelCased
    without its legal form when that fits in `limit`, else the initials of
    its significant words ("Banque Exemplaire Internationale" -> "BEI")."""
    import re
    import unicodedata
    text = unicodedata.normalize('NFKD', company or '').encode('ascii', 'ignore').decode()
    every = re.findall(r'[A-Za-z0-9]+', text)
    acronyms = [w for w in every if w.isupper() and w.isalpha() and 3 <= len(w) <= 8
                and w.lower() not in LEGAL_FORMS | NAME_FILLERS]
    if acronyms:
        return acronyms[0]
    words = [w for w in every if w.lower() not in LEGAL_FORMS] or every
    camel = lambda ws: ''.join(w[:1].upper() + w[1:] for w in ws)
    if not words:
        return 'Company'
    if len(camel(words)) <= limit:
        return camel(words)
    # Too long and no acronym: make one from the significant words' initials
    # ("Banque Exemplaire Internationale" -> "BEI"); a single long word is cut.
    significant = [w for w in words if w.lower() not in NAME_FILLERS] or words
    if len(significant) >= 2:
        return ''.join(w[0].upper() for w in significant)[:8]
    return camel(significant)[:limit]


def document_name(doc, company, date, ext):
    """A generated document's file name, from DOCUMENT_NAME in .env: a
    pattern with {doc} (CV, Resume, CoverLetter, Dossier), {company} (letters
    and digits only) and {date} (YYYYMMDD), e.g. "Surname_{doc}_{company}_{date}".
    {doc} is required - the applier and the dashboard tell the files apart by
    it - so a pattern without it falls back to the default. Characters a file
    name cannot hold are dropped."""
    import re
    pattern = os.environ.get('DOCUMENT_NAME', '').strip() or DEFAULT_DOCUMENT_NAME
    if '{doc}' not in pattern:
        pattern = DEFAULT_DOCUMENT_NAME
    name = pattern.replace('{doc}', doc).replace('{company}', company).replace('{date}', date)
    name = re.sub(r'[\\/:*?"<>|\s]+', '_', name).strip('._') or f'{date}_{company}_{doc}'
    return name + ext


def build_dossier(dossier_path, cl_pdf, cv_pdf, profile):
    """One PDF of the letter, the CV and the profile's dossier attachments
    (profile.yaml `dossier:` - attachment keys - else every attachment), as
    DACH employers expect. Returns the attachment keys included, or None."""
    files = [f for f in (cl_pdf, cv_pdf) if f and os.path.exists(f)]
    if len(files) < 2:
        return None
    attachments = profile.get('attachments') or {}
    keys = profile.get('dossier') or list(attachments)
    included = []
    for key in keys:
        rel = attachments.get(key)
        path = rel if rel and os.path.isabs(rel) else os.path.join(CVS_DIR, rel or '')
        if rel and path.lower().endswith('.pdf') and os.path.exists(path):
            files.append(path)
            included.append(key)
    merger = PyPDF2.PdfMerger()
    for f in files:
        merger.append(f)
    with open(dossier_path, 'wb') as out:
        merger.write(out)
    merger.close()
    return included


def delete_paragraph(paragraph):
    p = paragraph._element
    p.getparent().remove(p)
    paragraph._p = paragraph._element = None

def replace_text_in_paragraph(paragraph, old_text, new_text):
    if old_text in paragraph.text:
        full_text = paragraph.text.replace(old_text, new_text)
        font_name = "Verdana"
        font_size = None
        if paragraph.runs:
            if paragraph.runs[0].font.name:
                font_name = paragraph.runs[0].font.name
            if paragraph.runs[0].font.size:
                font_size = paragraph.runs[0].font.size
                
        paragraph.clear()
        run = paragraph.add_run(full_text)
        run.font.name = font_name
        if font_size:
            run.font.size = font_size

TRANSLATE_SCHEMA = {
    'type': 'object',
    'properties': {'translations': {'type': 'array', 'items': {'type': 'string'}}},
    'required': ['translations'],
}
TRANSLATE_BATCH = 40


def is_english(language):
    return not language or language.strip().lower() in ('english', 'en')


def ask_json(prompt, schema):
    """One JSON answer from the first provider that gives one; None if none does."""
    return llm.chat_json(prompt, schema, task='writing')


def translate_texts(items, language):
    """Translate each string into `language`; the list comes back the same length.

    Raises when a batch cannot be translated, so a half-translated document is
    never passed off as a translated one.
    """
    out = []
    for start in range(0, len(items), TRANSLATE_BATCH):
        batch = items[start:start + TRANSLATE_BATCH]
        prompt = (
            f"Translate each string in this JSON list into {language}. These are fragments of a CV "
            "or a cover letter, in order; a fragment may be a heading, a label or part of a sentence.\n"
            "- Return exactly one translation per input string, in the same order, as "
            '{"translations": [...]}.\n'
            "- Keep unchanged: personal names, company and organisation names, product and technology "
            "names, e-mail addresses, phone numbers, URLs, dates and numbers, and anything in square "
            "brackets such as [COMPANY].\n"
            "- Translate place names and country names into their usual form in the target language.\n"
            "- Never use a semicolon: end the sentence, or use a comma.\n"
            "- Use the vocabulary of a professional CV in that language. Keep punctuation, a trailing "
            "colon and capitalisation style. A string that needs no translation comes back as it is.\n\n"
            + json.dumps(batch, ensure_ascii=False))
        result = ask_json(prompt, TRANSLATE_SCHEMA)
        translated = (result or {}).get('translations')
        if not isinstance(translated, list) or len(translated) != len(batch):
            raise RuntimeError(f"Translation into {language} failed")
        out.extend(str(t) for t in translated)
    return out


def _run_format(run):
    f = run.font
    return (run.bold, run.italic, run.underline, f.size, f.name,
            str(f.color.rgb) if f.color is not None and f.color.type is not None else None)


def _segments(paragraph):
    """A paragraph's runs, grouped into stretches of the same formatting."""
    from docx.oxml.ns import qn
    embedded = {qn('w:drawing'), qn('w:pict'), qn('w:object'),
                '{http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent'}
    groups = []
    for run in paragraph.runs:
        # A run holding a picture or a text box is left alone: setting its
        # text would delete what it holds. The box's own paragraphs are
        # translated separately.
        if any(child.tag in embedded for child in run._r):
            groups.append(None)
            continue
        if groups and groups[-1] is not None and _run_format(run) == _run_format(groups[-1][-1]):
            groups[-1].append(run)
        else:
            groups.append([run])
    return [g for g in groups if g]


def all_paragraphs(doc):
    """Body, text-box, header and footer paragraphs: everything a reader sees."""
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph
    paragraphs = list(doc.paragraphs)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                paragraphs.extend(cell.paragraphs)
    # Text boxes (the letter's sender band is one); Word keeps a fallback copy too.
    for box in doc.element.body.iter(qn('w:txbxContent')):
        paragraphs.extend(Paragraph(p, doc) for p in box.iter(qn('w:p')))
    for section in doc.sections:
        for part in (section.header, section.footer):
            paragraphs.extend(part.paragraphs)
    return paragraphs


def translate_paragraphs(paragraphs, language, extra=()):
    """Translate paragraphs in place, keeping each stretch of formatting where it was.

    `extra` strings ride along in the same request; their translations are returned.
    """
    import re
    targets = []
    for p in paragraphs:
        for group in _segments(p):
            text = ''.join(r.text for r in group)
            if re.search(r'[^\W\d_]{2,}', text):
                targets.append((group, text))
    extra = list(extra)
    if not targets and not extra:
        return []
    translated = translate_texts([t.strip() for _, t in targets] + extra, language)
    for (group, text), new in zip(targets, translated):
        lead = text[:len(text) - len(text.lstrip())]
        trail = text[len(text.rstrip()):]
        group[0].text = lead + new.strip() + trail
        for r in group[1:]:
            r.text = ''
    return translated[len(targets):]


def apply_spelling(path, pairs):
    """National spelling, as (from, to) replacements from locales.py - Swiss
    German has no ß: "grossem", not "großem"."""
    if not pairs:
        return
    doc = Document(path)
    changed = False
    for p in all_paragraphs(doc):
        for run in p.runs:
            text = run.text
            for old, new in pairs:
                text = text.replace(old, new)
            if text != run.text:
                run.text = text
                changed = True
    if changed:
        doc.save(path)


def home_town():
    """The candidate's town: HOME_CITY up to its comma."""
    return os.environ.get('HOME_CITY', '').split(',')[0].strip()


def town_hidden(country, region, arrangement, location=''):
    """True when the documents should give the candidate's country and not
    the town: COMMUTE_REGIONS (.env; empty = always the town) lists the
    regions within commuting distance, and the job is abroad or in another
    region, or in one that is not known. A remote job shows the town."""
    near = {r.strip().lower() for r in os.environ.get('COMMUTE_REGIONS', '').split(',') if r.strip()}
    if not near or not home_town() or (arrangement or '').strip().lower() == 'remote':
        return False
    home = locales.home_country()
    where = locales.country_of(country, location, default=None)
    if home and where and where != home:
        return True
    return (region or '').strip().lower() not in near


def without_town(text, town, countries=()):
    """(text, changed): `text` with the town taken out where it is part of
    an address or a date line - "Town (Country)", "Town, Country", and a
    line starting "Town, " - as the characters to keep. A sentence that
    merely names the town is left alone."""
    import re
    name = re.escape(town)
    drop, upper = set(), set()
    for m in re.finditer(rf'\b{name}\s*\(\s*[^()\n]*?(\s*\))', text):
        drop.update(range(m.start(), text.index('(', m.start()) + 1))
        drop.update(range(m.start(1), m.end(1)))
    for m in re.finditer(rf'^[ \t]*{name}\s*,[ \t]*', text, re.M):
        drop.update(range(m.start(), m.end()))
        upper.add(m.end())
    if countries:
        names = '|'.join(re.escape(c) for c in countries)
        for m in re.finditer(rf'\b{name}\s*,\s*(?=(?:{names})\b)', text, re.I):
            drop.update(range(m.start(), m.end()))
    keep = [(c.upper() if i in upper else c) if i not in drop else None for i, c in enumerate(text)]
    return keep, bool(drop)


def hide_home_town(path):
    """Take the candidate's town out of a document's addresses and date
    line (`without_town`), run by run so the formatting stays. True if
    anything changed."""
    town = home_town()
    if not town:
        return False
    home = locales.home_country()
    countries = ((home,) + tuple(locales.COUNTRIES.get(home, {}).get('names', ()))) if home else ()
    doc = Document(path)
    changed = False
    for p in all_paragraphs(doc):
        runs = list(p.runs)
        text = ''.join(r.text for r in runs)
        if town not in text:
            continue
        keep, hit = without_town(text, town, countries)
        if not hit:
            continue
        at = 0
        for run in runs:
            size = len(run.text)
            new = ''.join(c for c in keep[at:at + size] if c is not None)
            if new != run.text:
                run.text = new
            at += size
        changed = True
    if changed:
        doc.save(path)
    return changed


def spelling_for(language, *places):
    """The spelling rules of any country named in `places`, for `language`."""
    pairs = []
    for place in places:
        for pair in locales.spelling(language, locales.country_of(place)):
            if pair not in pairs:
                pairs.append(pair)
    return pairs


def translate_docx(path, language):
    """Translate a finished document into `language`, formatting kept."""
    doc = Document(path)
    translate_paragraphs(all_paragraphs(doc), language)
    doc.save(path)


# Legal forms at the end of a company's name, as written in adverts.
LEGAL_FORM_RE = None


def without_legal_form(name):
    """The company's name without its legal form at the end ("Example Schweiz
    AG" -> "Example Schweiz", "Example S.A." -> "Example", "Example GmbH & Co.
    KG" -> "Example"); a name that is nothing but one is left alone."""
    import re
    global LEGAL_FORM_RE
    if LEGAL_FORM_RE is None:
        forms = (r'AG', r'SA', r'S\.?\s?A\.?', r'GmbH', r'S[aà]rl', r'S\.?\s?[aà]\.?\s?r\.?\s?l\.?', r'Sagl',
                 r'Ltd\.?', r'Limited', r'Inc\.?', r'LLC', r'L\.?L\.?P\.?', r'plc', r'PLC', r'SE', r'N\.?V\.?',
                 r'B\.?V\.?', r'S\.?p\.?A\.?', r'S\.?r\.?l\.?', r'SAS', r'KG', r'KGaA', r'AB', r'ASA', r'Oy',
                 r'Corp\.?', r'Co\.?', r'&\s*Co\.?')
        LEGAL_FORM_RE = re.compile(r'(?:[\s,]+(?:' + '|'.join(forms) + r'))+\s*$')
    text = (name or '').strip()
    short = LEGAL_FORM_RE.sub('', text).strip(' ,-')
    return short or text


def sanitize_generated_texts(texts, company, location, jd_language, requested=None):
    """Deterministic guards for AI output fields that end up verbatim in the documents."""
    import re

    # Header company: the posting company beats a generic punt. If it's an agency,
    # "<Agency> Hiring Team" is still a correct addressee.
    dc = (texts.get('display_company') or '').strip()
    if not dc or dc.lower() in ('hiring team', 'unknown', 'n/a', 'none'):
        texts['display_company'] = company
    # A letter names the company without its legal form: "Example Hiring
    # Team", "my interest in Example", never "Example AG Hiring Team".
    texts['display_company'] = without_legal_form(texts['display_company'])
    body = texts.get('cover_letter_body') or ''
    for name in {company or '', dc}:
        short = without_legal_form(name)
        if name and short != name:
            body = body.replace(name, short)
    texts['cover_letter_body'] = body

    # HQ: drop 'Unknown'-style fragments; fall back to the job's location
    hq = (texts.get('company_hq') or '').strip()
    parts = [p.strip() for p in hq.split(',')
             if p.strip() and p.strip().lower() not in ('unknown', 'n/a', 'none')]
    texts['company_hq'] = ', '.join(parts) if parts else re.sub(r'\s*\([^)]*\)', '', location or '').strip()

    # The letter's own language decides, not the advert's: the user may have
    # asked for another one in the custom instructions.
    # A language picked on the dashboard is certain; otherwise read it off the letter.
    jd_language = requested or letter_language(texts.get('cover_letter_body') or '') or jd_language

    # Greeting: the first line must be a well-formed salutation, never a bare name
    lines = (texts.get('cover_letter_body') or '').split('\n')
    starters = ('dear', 'hi', 'hello', 'greetings', 'bonjour', 'cher', 'chère',
                'madame', 'monsieur', 'sehr geehrte', 'guten tag', 'hallo', 'liebe')
    for i, line in enumerate(lines):
        first = line.strip()
        if not first:
            continue
        if any(first.lower().startswith(s) for s in starters):
            if first[-1] not in ',:':
                lines[i] = f"{first},"
        elif len(first) <= 40 and len(first.split()) <= 4 and first[-1] not in '.!?:':
            forms = locales.letter_formulas(jd_language)
            if forms and forms['dear'] is None:
                lines[i] = forms['team']
            else:
                prefix = forms['dear'] if forms else 'Dear'
                lines[i] = f"{prefix} {first.rstrip(',')},"
        break
    # The country's usage: the office the letter is addressed to, else the
    # job's location, else the candidate's own country.
    country = locales.country_of(texts['company_hq'], location, default=locales.home_country())
    texts['cover_letter_body'] = localise_letter_formulas('\n'.join(lines), jd_language, country)
    return jd_language


# The model sometimes writes a French or German letter and still opens it with
# "Dear" and signs off "Sincerely". The replacements, by language and by the
# country's own usage, are in locales.py.
ENGLISH_CLOSINGS = ('sincerely', 'yours sincerely', 'sincerely yours', 'yours faithfully',
                    'best regards', 'kind regards', 'warm regards', 'warmest regards',
                    'regards', 'best', 'with best regards', 'with kind regards',
                    'best wishes', 'respectfully', 'thank you')


LANGUAGE_MARKERS = {
    'english': {'the', 'and', 'of', 'to', 'in', 'my', 'with', 'your', 'have', 'for', 'is', 'that'},
    'french': {'le', 'la', 'les', 'et', 'de', 'des', 'je', 'mon', 'ma', 'mes', 'vos', 'votre', 'pour', 'une', 'est', 'dans'},
    'german': {'der', 'die', 'das', 'und', 'ich', 'mit', 'für', 'ihre', 'ihr', 'meine', 'ist', 'eine', 'nicht', 'bei'},
    'italian': {'il', 'gli', 'e', 'di', 'della', 'che', 'mia', 'mio', 'per', 'con', 'sono', 'una', 'nel', 'vostra'},
}


def letter_language(body):
    """The language a letter is written in, from its common words; None when unclear."""
    import re
    words = re.findall(r"[a-zà-ÿß]+", body.lower())
    if len(words) < 20:
        return None
    counts = {lang: sum(w in marks for w in words) for lang, marks in LANGUAGE_MARKERS.items()}
    lang, best = max(counts.items(), key=lambda kv: kv[1])
    return lang.capitalize() if best >= 5 else None


def localise_letter_formulas(body, jd_language, country=None):
    """Translate an English greeting and closing in a letter written in another
    language, as they are written in `country` (a locales.py key)."""
    import re
    forms = locales.letter_formulas(jd_language, country)
    if not forms:
        return body
    lines = body.split('\n')
    for i, line in enumerate(lines):
        first = line.strip()
        if not first:
            continue
        m = re.match(r'(?i)dear\s+(.+?)[,:]?$', first)
        if m:
            name = m.group(1).strip()
            generic = re.search(r'(?i)\b(hiring|team|manager|sir|madam|recruit|whom)', name)
            lines[i] = forms['team'] if generic or forms['dear'] is None else f"{forms['dear']} {name},"
        else:
            # Written in the language already, but maybe too familiar for a
            # stranger ("Chère Lauraine," - locales.formal_greeting).
            lines[i] = locales.formal_greeting(first, forms)
        break
    for i in range(len(lines) - 1, max(len(lines) - 5, -1), -1):
        last = lines[i].strip().rstrip(',').strip().lower()
        if last in ENGLISH_CLOSINGS:
            lines[i] = forms['closing']
            break
    return '\n'.join(lines)

def addressee(job_id, stored, texts):
    """The person the letter goes to: the one the scorer recorded, else the
    one the writer found in the advert (`addressee_name`), which is then
    recorded on the job too."""
    if (stored or '').strip():
        return stored
    found = str((texts or {}).get('addressee_name') or '').strip()
    if found.lower() in ('', 'null', 'none') or len(found.split()) < 2 or len(found) > 80:
        return stored
    conn = db.get_connection()
    conn.execute("UPDATE jobs SET hiring_manager_name = ? WHERE job_id = ? AND "
                 "COALESCE(hiring_manager_name, '') = ''", (found, job_id))
    conn.commit()
    conn.close()
    return found


EUROPEAN_REGIONS = ('dach', 'uk_ireland', 'southern_europe_benelux', 'nordics')


def asked_norms_country(value):
    """The locales country whose CV norms the instructions asked for (the
    model's `norms_country`): a country, or "Europe" - the candidate's home
    country when it is European. None when nothing usable was asked."""
    value = str(value or '').strip()
    if value.lower() in ('', 'null', 'none'):
        return None
    if value.lower() in ('europe', 'eu', 'european', 'european union'):
        home = locales.home_country()
        return home if cv_norms.region_of(home) in EUROPEAN_REGIONS else None
    return locales.country_of(value)


def job_cv_norms(texts, stored_country, location, arrangement, language):
    """The CV norms once the model has answered. Norms the instructions ask
    for win. Otherwise the job's country, then its location, then the office
    the letter goes to - except for a remote job, whose letter goes to the
    headquarters: a remote job's CV follows where it says it is, else
    HOME_COUNTRY, never the headquarters' country."""
    asked = asked_norms_country((texts or {}).get('norms_country'))
    if asked:
        norms = cv_norms.for_job(asked, language=language)
        if norms:
            norms['reasons'].append('as the instructions asked')
        return norms
    remote = arrangement == 'remote' or bool(re.search(r'\bremote\b', location or '', re.I))
    places = (stored_country, location) + (() if remote else ((texts or {}).get('company_hq'),))
    return cv_norms.for_job(*places, hq_country=(texts or {}).get('headquarters_country'), language=language)


def gender_of(value):
    value = str(value or '').strip().lower()
    return value if value in ('female', 'male') else None


def named_greeting(body, language, name, gender):
    """A letter in French or German to a named person: the greeting with
    their title and surname ("Madame Doe,", "Sehr geehrte Frau Doe,").
    In French, a named person whose title is unknown gets "Madame,
    Monsieur," rather than a guessed one."""
    forms = locales.letter_formulas(language) or {}
    last = locales.surname(name)
    if 'named' not in forms or not last:
        return body
    gender = gender_of(gender)
    if gender:
        greeting = forms['named'][gender].format(surname=last)
    elif forms.get('dear') is None:
        greeting = forms['team']
    else:
        return body
    lines = body.split('\n')
    for i, line in enumerate(lines):
        if line.strip():
            first = line.strip()
            if len(first) <= 60 and first[-1:] in ',:':
                lines[i] = greeting
            break
    return '\n'.join(lines)


def addressee_lines(language, company, person, gender, street, postcode, place, country_line, department):
    """The addressee block of a letter not in English, line by line: the
    person (with their title where the language has one) or the HR
    department, the company, the street, postcode and town, and the country
    only when it is abroad."""
    forms = locales.letter_formulas(language) or {}
    lines = []
    if locales.surname(person):
        title = forms.get('titles', {}).get(gender_of(gender))
        lines.append(f'{title} {person}' if title else person)
    if company:
        lines.append(company)
    if not locales.surname(person):
        lines.append(department)
    if street:
        lines.append(street)
    town = ' '.join(x for x in (postcode, place) if x)
    if town:
        lines.append(town)
    if country_line:
        lines.append(country_line)
    return lines


def adapt_cl(base_cl_path, new_cl_path, body_text, company, display_company, location, hiring_manager_name,
             jd_language, gender=None, street=None, postcode=None):
    doc = Document(base_cl_path)
    # A letter not in English gets the addressee block of continental usage:
    # one line each for the person or HR department, company, street,
    # postcode and town, then "Sion, le 30 novembre 2026". The department's
    # name is translated with the header, the date written out by Babel.
    block = not is_english(jd_language) and locales.letter_date(jd_language, datetime.date.today()) is not None
    department = 'Human Resources'
    person = (hiring_manager_name or '').strip()
    
    start_idx = -1
    for i, p in enumerate(doc.paragraphs):
        if p.text.strip().lower().startswith("dear "):
            start_idx = i
            break
            
    if start_idx != -1:
        import re
        company_location_clean = re.sub(r'\s*\([^)]*\)', '', location or '').strip()

        # A letter in another language gets its header in that language too:
        # "Hiring Team", the country names, the sender's own address. Done on
        # the template, so the company's name never goes through a translator.
        if not is_english(jd_language):
            from docx.oxml.ns import qn
            header = [p for p in doc.paragraphs[:start_idx] if not (block and '[DATE]' in p.text)]
            boxes = [p for p in all_paragraphs(doc) if p._p.getparent().tag == qn('w:txbxContent')]
            try:
                extra = ([company_location_clean] if company_location_clean else []) + [department]
                done = translate_paragraphs(header + boxes, jd_language, extra)
                department = done[-1]
                if company_location_clean:
                    company_location_clean = done[0]
            except Exception as e:
                print(f"Letter header left in English: {e}")
        
        # Replace the hard-coded addressee info in the header (paragraphs before "Dear ")
        # The date as the addressee's country writes it.
        country = locales.country_of(location, default=locales.home_country())
        today_str = datetime.datetime.now().strftime(locales.letter_date_format(country))
        home_city = os.environ.get('HOME_CITY', '')
        local_city = locales.home_city(jd_language) if jd_language and not is_english(jd_language) else None
        today = datetime.date.today()
        for p in doc.paragraphs[:start_idx]:
            if block and '[DATE]' in p.text:
                place, _, country_name = (part.strip() for part in company_location_clean.partition(','))
                abroad = country and country != locales.home_country()
                sender = (local_city or home_city or '').split(',')[0].strip() or None
                lines = addressee_lines(jd_language,
                                        display_company if (display_company or '').lower() != 'hiring team' else '',
                                        person, gender, (street or '').strip() or None,
                                        (postcode or '').strip()[:10] or None, place,
                                        country_name if abroad else None, department)
                replace_text_in_paragraph(p, p.text, '\n'.join(lines + ['', locales.letter_date(jd_language, today, sender)]))
                continue
            if locales.surname(person):
                # A named addressee heads the block: "Jane Doe" above the company.
                replace_text_in_paragraph(p, '[COMPANY] Hiring Team', f'{person}\n[COMPANY]')
            if home_city and local_city:
                # The sender's own city line, in the letter's language
                # (HOME_CITY_FR for French, HOME_CITY_DE for German...).
                replace_text_in_paragraph(p, home_city, local_city)
                
            if display_company and display_company.lower() != "hiring team":
                replace_text_in_paragraph(p, "[COMPANY]", display_company)
            else:
                # Template already reads "[COMPANY] Hiring Team" — drop the
                # placeholder (and its trailing space) instead of injecting
                # another "Hiring Team" in front of it.
                replace_text_in_paragraph(p, "[COMPANY] ", "")
                replace_text_in_paragraph(p, "[COMPANY]", "")
                
            replace_text_in_paragraph(p, "[DATE]", today_str)
            
            if location:
                replace_text_in_paragraph(p, "[LOCATION]", company_location_clean)
            else:
                replace_text_in_paragraph(p, "\n[LOCATION]", "")
                replace_text_in_paragraph(p, "[LOCATION]\n", "")
                replace_text_in_paragraph(p, "[LOCATION]", "")

        # Find the reference paragraph for styling (the first actual body paragraph)
        ref_p = doc.paragraphs[start_idx]
        for i in range(start_idx, len(doc.paragraphs)):
            if len(doc.paragraphs[i].text) > 50:
                ref_p = doc.paragraphs[i]
                break
                
        style = ref_p.style
        alignment = ref_p.alignment
        font_name = "Verdana"
        font_size = None
        if ref_p.runs:
            if ref_p.runs[0].font.name:
                font_name = ref_p.runs[0].font.name
            if ref_p.runs[0].font.size:
                font_size = ref_p.runs[0].font.size
        
        # Delete old letter body
        paragraphs_to_delete = doc.paragraphs[start_idx:]
        for p in paragraphs_to_delete:
            delete_paragraph(p)
            
        # Append new tailored letter body
        for text_block in body_text.split('\n'):
            text_block = text_block.strip()
            if not text_block:
                continue
            new_p = doc.add_paragraph(style=style)
            if alignment is not None:
                new_p.alignment = alignment
            run = new_p.add_run(text_block)
            run.font.name = font_name
            if font_size:
                run.font.size = font_size

    doc.save(new_cl_path)

# LibreOffice's last-resort fonts. Seeing one of these in an exported PDF
# means it could not find the font the document asked for and fell back,
# which silently changes the layout - the failure this guards against.
FALLBACK_FONT_MARKERS = ('LinuxLibertine', 'FrankRuhlHofshi')


def soffice_env():
    """Environment for a headless LibreOffice run.

    On macOS the headless backend goes through fontconfig, which does not see
    the system fonts, so every Microsoft font gets substituted: Arial becomes
    Liberation Sans, and Verdana - which has no metric-compatible clone -
    becomes Linux Libertine, a serif. Forcing the native osx backend makes
    LibreOffice read the real fonts and the PDF match Word again.
    Override with SOFFICE_VCLPLUGIN; on Linux the default backend is correct,
    so nothing is set.
    """
    env = os.environ.copy()
    plugin = os.environ.get('SOFFICE_VCLPLUGIN',
                            'osx' if sys.platform == 'darwin' else '')
    if plugin:
        env['SAL_USE_VCLPLUGIN'] = plugin
    return env


def pdf_fallback_fonts(pdf_path):
    """Names of substituted fonts in a PDF, empty when the real ones were used."""
    found = set()
    try:
        with open(pdf_path, 'rb') as f:
            reader = PyPDF2.PdfReader(f)
            for page in reader.pages:
                fonts = page['/Resources'].get_object().get('/Font')
                if not fonts:
                    continue
                for ref in fonts.get_object().values():
                    name = str(ref.get_object().get('/BaseFont') or '')
                    if any(m in name for m in FALLBACK_FONT_MARKERS):
                        found.add(name.split('+')[-1])
    except Exception:
        pass
    return sorted(found)


SOFFICE_ATTEMPTS = 3


def soffice_lock():
    """One LibreOffice conversion at a time, across threads, module reloads
    and processes (the dashboard and the nightly run): a second headless
    soffice started while one runs on the same user profile exits without
    writing anything. A file lock, released when the file closes."""
    import contextlib
    import tempfile

    @contextlib.contextmanager
    def held():
        try:
            import fcntl
        except ImportError:                  # Windows: no lock
            yield
            return
        with open(os.path.join(tempfile.gettempdir(), 'jobscraper-soffice.lock'), 'w') as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            yield
    return held()


def convert_to_pdf_libreoffice(docx_path):
    """The .docx as a PDF beside it. Raises RuntimeError when LibreOffice
    wrote none, after SOFFICE_ATTEMPTS tries."""
    import time
    pdf_dir = os.path.dirname(docx_path)
    soffice_path = os.environ.get('SOFFICE_PATH', '/Applications/LibreOffice.app/Contents/MacOS/soffice')
    pdf_path = os.path.splitext(docx_path)[0] + '.pdf'
    with soffice_lock():
        for attempt in range(SOFFICE_ATTEMPTS):
            started = time.time()
            subprocess.run([soffice_path, '--headless', '--convert-to', 'pdf', '--outdir', pdf_dir, docx_path],
                           env=soffice_env(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # A PDF left from an earlier run does not count.
            if os.path.exists(pdf_path) and os.path.getmtime(pdf_path) >= started - 1:
                break
            time.sleep(2)
        else:
            raise RuntimeError(f'LibreOffice wrote no PDF of {os.path.basename(docx_path)}')
    substituted = pdf_fallback_fonts(pdf_path)
    if substituted:
        print(f"  -> WARNING: {os.path.basename(pdf_path)} fell back to "
              f"{', '.join(substituted)}. The PDF will not match the Word layout. "
              f"LibreOffice cannot see the template's fonts on this machine.")
    return pdf_path

FIT_SCALES = (0.95, 0.9, 0.85, 0.8)


def max_cv_pages():
    """CV_MAX_PAGES in .env: the most pages a CV may run to, whatever the
    region's norm; None when unset."""
    try:
        value = int(os.environ.get('CV_MAX_PAGES', '').strip() or 0)
    except ValueError:
        return None
    return value if value > 0 else None


def scale_docx(path, scale, source=None):
    """Write `source` (default: `path` itself) to `path` with every font
    size and paragraph spacing - in the document, its styles and their
    defaults - multiplied by `scale`. Pictures and margins are left alone."""
    from docx.oxml.ns import qn
    doc = Document(source or path)
    roots = [doc.element, doc.styles.element]
    for root in roots:
        for tag in ('w:sz', 'w:szCs'):
            for el in root.iter(qn(tag)):
                val = el.get(qn('w:val'))
                if val and val.isdigit():
                    el.set(qn('w:val'), str(max(2, round(int(val) * scale))))
        for el in root.iter(qn('w:spacing')):
            for attr in ('w:before', 'w:after'):
                val = el.get(qn(attr))
                if val and val.lstrip('-').isdigit():
                    el.set(qn(attr), str(round(int(val) * scale)))
            # An exact or minimum line height is a length: it shrinks too.
            # "auto" is a multiple of the font size, which already shrank.
            line, rule = el.get(qn('w:line')), el.get(qn('w:lineRule'))
            if line and line.isdigit() and rule in ('exact', 'atLeast'):
                el.set(qn('w:line'), str(round(int(line) * scale)))
    doc.save(path)


def fit_to_pages(docx_path, pages, convert=None, count=None, on_try=None):
    """Shrink a document that runs over `pages`: text and spacing scaled down
    in steps (FIT_SCALES) until its PDF fits. Returns (scale used or None,
    pages). Keeps the smallest try when none fits."""
    import shutil
    convert = convert or convert_to_pdf_libreoffice
    count = count or get_pdf_page_count
    pdf = os.path.splitext(docx_path)[0] + '.pdf'
    original = docx_path + '.unscaled'
    shutil.copyfile(docx_path, original)
    got = None
    try:
        for scale in FIT_SCALES:
            if on_try:
                on_try(round(scale * 100))
            scale_docx(docx_path, scale, source=original)
            try:
                convert(docx_path)
            except Exception:
                # No PDF to measure: the document goes back as it was.
                shutil.copyfile(original, docx_path)
                return None, None
            got = count(pdf)
            if got and got <= pages:
                return scale, got
        return None, got
    finally:
        os.remove(original)


def _record_failure(cursor, job_id, failure_status, why):
    """A generation that failed: the job moves to `failure_status`, or with
    None stays where it is with a note in its history saying so."""
    if failure_status is not None:
        cursor.execute('UPDATE jobs SET status = ? WHERE job_id = ?', (failure_status, job_id))
    else:
        cursor.execute("INSERT INTO job_history (job_id, event_type, note, created_at) "
                       "VALUES (?, 'note_added', ?, ?)",
                       (job_id, f'The documents could not be written: {why}', datetime.datetime.now()))


class Stopped(BaseException):
    """Raised by `on_progress` to stop a generation at its next step. A
    BaseException, so the generator's own `except Exception` guards (a failed
    translation, a failed conversion) never swallow it."""


PREVIOUS_DIR = '.previous'


def _previous_dir():
    return os.path.join(OUTPUT_DIR, PREVIOUS_DIR)


def set_aside_previous(job_id):
    """Move the job's earlier documents out of the way (not delete them),
    so a generation that does not finish can put them back."""
    import shutil
    if not os.path.isdir(OUTPUT_DIR):
        return
    os.makedirs(_previous_dir(), exist_ok=True)
    for d in os.listdir(OUTPUT_DIR):
        if d.endswith(f'_{job_id}'):
            target = os.path.join(_previous_dir(), d)
            if os.path.exists(target):
                shutil.rmtree(target, ignore_errors=True)
            try:
                shutil.move(os.path.join(OUTPUT_DIR, d), target)
            except Exception as ex:
                print(f"Could not set aside old directory {d}: {ex}")


def restore_previous(job_id):
    """A generation that did not finish: its partial folder goes, and the
    documents set aside come back. Nothing happens when none were set aside."""
    import shutil
    held = [d for d in os.listdir(_previous_dir()) if d.endswith(f'_{job_id}')] \
        if os.path.isdir(_previous_dir()) else []
    if not held:
        return False
    for d in os.listdir(OUTPUT_DIR):
        if d.endswith(f'_{job_id}'):
            shutil.rmtree(os.path.join(OUTPUT_DIR, d), ignore_errors=True)
    for d in held:
        shutil.move(os.path.join(_previous_dir(), d), os.path.join(OUTPUT_DIR, d))
    return True


DOCUMENT_KINDS = {'cv': ('CV', 'Resume'), 'cover_letter': ('CoverLetter',)}


def _previous_files(job_id, kind):
    """The files of the job's earlier CV ('cv') or cover letter
    ('cover_letter'), in its current folder or the one set aside."""
    words = '|'.join(DOCUMENT_KINDS[kind])
    found = []
    for base in (_previous_dir(), OUTPUT_DIR):
        for d in (os.listdir(base) if os.path.isdir(base) else []):
            folder = os.path.join(base, d)
            if d.endswith(f'_{job_id}') and os.path.isdir(folder):
                found += [os.path.join(folder, f) for f in os.listdir(folder)
                          if re.search(rf'(?:^|_)(?:{words})(?=_|\.)', f)]
        if found:
            break
    return found


def carry_over(job_id, kind, job_dir):
    """Copy the earlier document of that kind, set aside, into `job_dir`: it
    was not asked to be rewritten. Returns its .docx there (None without one)."""
    import shutil
    docx = None
    for path in _previous_files(job_id, kind):
        target = os.path.join(job_dir, os.path.basename(path))
        if os.path.abspath(path) != os.path.abspath(target):
            shutil.copy2(path, target)
        if target.endswith('.docx'):
            docx = target
    return docx


def date_forms():
    """Every way a letter's date is written, as functions of a day: each
    country's numeric format, and each language's written-out form."""
    formats = {locales.DEFAULT_DATE} | {c['date'] for c in locales.COUNTRIES.values() if c.get('date')}
    forms = [lambda day, f=f: day.strftime(f) for f in sorted(formats)]

    def written(language):
        def form(day):
            text = locales.letter_date(language, day, 'X')
            return text[3:] if text else None           # without the "X, " place
        return form
    return forms + [written(language) for language in locales.LANGUAGE_CODES]


def redate_docx(path, old, new):
    """Replace the date `old` by `new` wherever the document writes it, in
    the form it has there. Returns how many places changed."""
    doc = Document(path)
    pairs = []
    for form in date_forms():
        try:
            before, after = form(old), form(new)
        except Exception:
            continue
        if before and after and (before, after) not in pairs:
            pairs.append((before, after))
    pairs.sort(key=lambda pair: -len(pair[0]))
    changed = 0
    for paragraph in all_paragraphs(doc):
        for before, after in pairs:
            if before not in paragraph.text:
                continue
            runs = [r for r in paragraph.runs if before in r.text]
            if runs:                         # within one run: its formatting stays
                for run in runs:
                    run.text = run.text.replace(before, after)
            else:
                replace_text_in_paragraph(paragraph, before, after)
            changed += 1
            break
    if changed:
        doc.save(path)
    return changed


def _name_date(name):
    """The day a generated file or folder is named after (its YYYYMMDD)."""
    for digits in re.findall(r'(?<!\d)(\d{8})(?!\d)', name):
        try:
            return datetime.datetime.strptime(digits, '%Y%m%d').date()
        except ValueError:
            continue
    return None


def refresh_dates(job_id, today=None, convert=None, on_progress=None):
    """Give a job's existing documents today's date without writing them
    again: the date in the cover letter, the date in every file name and in
    the folder's. Only the letter's PDF is converted again (and the dossier
    PDF rebuilt when there is one). Returns {'changed', 'folder', 'note'};
    raises ValueError when the job has no documents."""
    today = today or datetime.date.today()
    stamp = today.strftime('%Y%m%d')
    convert = convert or convert_to_pdf_libreoffice
    step = on_progress or (lambda message: None)
    folders = [d for d in (os.listdir(OUTPUT_DIR) if os.path.isdir(OUTPUT_DIR) else [])
               if d.endswith(f'_{job_id}') and os.path.isdir(os.path.join(OUTPUT_DIR, d))]
    if not folders:
        raise ValueError('This job has no documents yet.')
    folder = sorted(folders)[-1]
    job_dir = os.path.join(OUTPUT_DIR, folder)
    words = {kind: '|'.join(terms) for kind, terms in DOCUMENT_KINDS.items()}
    is_kind = lambda name, kind: re.search(rf'(?:^|_)(?:{words[kind]})(?=_|\.)', name)

    notes, changed = [], False
    letters = [f for f in os.listdir(job_dir) if f.endswith('.docx') and is_kind(f, 'cover_letter')]
    for name in letters:
        path = os.path.join(job_dir, name)
        days = [d for d in (_name_date(name), _name_date(folder)) if d and d != today]
        step('Changing the date in the cover letter')
        done = 0
        for day in dict.fromkeys(days):
            done = redate_docx(path, day, today)
            if done:
                break
        if done:
            changed = True
            step('Converting the cover letter to PDF')
            try:
                convert(path)
            except Exception as e:
                notes.append(f'no new PDF of the cover letter ({e})')
        elif days:
            notes.append('the date was not found in the cover letter, which is unchanged')

    # The names: every file carrying an earlier date, then the folder.
    step('Renaming the files')
    renamed = {}
    for name in sorted(os.listdir(job_dir)):
        day = _name_date(name)
        if not day or day == today or not (is_kind(name, 'cv') or is_kind(name, 'cover_letter')
                                           or re.search(r'(?:^|_)Dossier(?=_|\.)', name)):
            continue
        target = name.replace(day.strftime('%Y%m%d'), stamp)
        if os.path.exists(os.path.join(job_dir, target)):
            os.remove(os.path.join(job_dir, target))
        os.rename(os.path.join(job_dir, name), os.path.join(job_dir, target))
        renamed[name] = target
        changed = True
    day = _name_date(folder)
    if day and day != today:
        target = folder.replace(day.strftime('%Y%m%d'), stamp, 1)
        if not os.path.exists(os.path.join(OUTPUT_DIR, target)):
            os.rename(job_dir, os.path.join(OUTPUT_DIR, target))
            folder, job_dir, changed = target, os.path.join(OUTPUT_DIR, target), True

    # A dossier PDF holds the letter: build it again from the new one.
    files = os.listdir(job_dir)
    pdf_of = lambda kind: next((os.path.join(job_dir, f) for f in files
                                if f.endswith('.pdf') and is_kind(f, kind)), None)
    for name in [f for f in files if f.endswith('.pdf') and re.search(r'(?:^|_)Dossier(?=_|\.)', f)]:
        if pdf_of('cover_letter') and pdf_of('cv'):
            step('Building the application dossier PDF again')
            try:
                build_dossier(os.path.join(job_dir, name), pdf_of('cover_letter'), pdf_of('cv'), load_profile())
            except Exception as e:
                notes.append(f'the dossier PDF was not rebuilt ({e})')
    return {'changed': changed, 'folder': folder, 'renamed': renamed, 'note': '; '.join(notes)}


def convert_existing(job_id, convert=None, on_progress=None):
    """Convert the job's existing .docx documents (the CV and the letter,
    as they are now - edited by hand, say) to PDF again, writing nothing
    else; a dossier PDF, when there is one, is rebuilt from them. Returns
    {'converted': [names], 'note'}; raises ValueError without documents."""
    convert = convert or convert_to_pdf_libreoffice
    step = on_progress or (lambda message: None)
    folders = [d for d in (os.listdir(OUTPUT_DIR) if os.path.isdir(OUTPUT_DIR) else [])
               if d.endswith(f'_{job_id}') and os.path.isdir(os.path.join(OUTPUT_DIR, d))]
    job_dir = os.path.join(OUTPUT_DIR, sorted(folders)[-1]) if folders else None
    words = '|'.join(term for terms in DOCUMENT_KINDS.values() for term in terms)
    names = sorted(f for f in (os.listdir(job_dir) if job_dir else [])
                   if f.endswith('.docx') and not f.startswith(('~', '.'))
                   and re.search(rf'(?:^|_)(?:{words})(?=_|\.)', f))
    if not names:
        raise ValueError('This job has no Word documents to convert.')
    converted, notes = [], []
    for name in names:
        step(f'Converting {name} to PDF')
        try:
            convert(os.path.join(job_dir, name))
            converted.append(name)
        except Exception as e:
            notes.append(f'no PDF of {name} ({e})')
    files = os.listdir(job_dir)
    pdf_of = lambda kind: next((os.path.join(job_dir, f) for f in files if f.endswith('.pdf') and re.search(
        rf"(?:^|_)(?:{'|'.join(DOCUMENT_KINDS[kind])})(?=_|\.)", f)), None)
    for name in [f for f in files if f.endswith('.pdf') and re.search(r'(?:^|_)Dossier(?=_|\.)', f)]:
        if converted and pdf_of('cover_letter') and pdf_of('cv'):
            step('Building the application dossier PDF again')
            try:
                build_dossier(os.path.join(job_dir, name), pdf_of('cover_letter'), pdf_of('cv'), load_profile())
            except Exception as e:
                notes.append(f'the dossier PDF was not rebuilt ({e})')
    return {'converted': converted, 'note': '; '.join(notes)}


def drop_previous(job_id):
    import shutil
    if os.path.isdir(_previous_dir()):
        for d in os.listdir(_previous_dir()):
            if d.endswith(f'_{job_id}'):
                shutil.rmtree(os.path.join(_previous_dir(), d), ignore_errors=True)


async def generate_for_job(job_id, custom_instructions=None, final_status='generated',
                           cv_language=None, cl_language=None, on_progress=None, documents=None):
    """Write the job's CV and cover letter (see `_generate_for_job`). The
    earlier documents are kept aside while it runs: dropped when it
    finishes, put back when it fails or is stopped (`Stopped`)."""
    try:
        ok = await _generate_for_job(job_id, custom_instructions, final_status,
                                     cv_language, cl_language, on_progress,
                                     **({'documents': documents} if documents else {}))
    except BaseException:
        restore_previous(job_id)
        raise
    if ok:
        drop_previous(job_id)
    else:
        restore_previous(job_id)
    return ok


async def _generate_for_job(job_id, custom_instructions=None, final_status='generated',
                            cv_language=None, cl_language=None, on_progress=None, documents=None):
    """Write the job's CV and cover letter.

    By default both follow the advert's language: the CV is written in English
    and translated when the advert is in another language. `cv_language` /
    `cl_language` ask for a specific one (the dashboard's Regenerate dropdowns;
    "English" there keeps an English CV for a French advert).
    `on_progress(message)` hears each step as it starts (the dashboard shows
    them in the job's detail view). `documents` names the ones to write
    ('cv', 'cover_letter'; both when empty): the other is kept as it was,
    carried into the new folder - or written after all when there is none.
    """
    import db

    def step(message):
        print(f'  -> {message}')
        if on_progress:
            try:
                on_progress(message)
            except Exception:
                pass
    conn = db.get_connection()
    cursor = conn.cursor()
    cursor.execute('''SELECT job_id, title, company, location, description, link, score, reasoning, status,
                             created_at, is_promoted, estimated_salary, is_recruiter, hiring_manager_name,
                             jd_language, application_notes
                      FROM jobs WHERE job_id = ?''', (job_id,))
    job = cursor.fetchone()
    # A failed regeneration of an approved or applied job leaves it where it was;
    # Failed is for jobs that never got as far as a person's decision.
    # final_status=None (the dashboard: Approve, Regenerate) never touches the
    # status: a failure is noted in the job's history instead.
    failure_status = (None if final_status is None
                      else final_status if final_status in db.PROTECTED_STATUSES else 'failed')
    if not job:
        print(f"Job {job_id} not found.")
        conn.close()
        return False

    # No addressee yet? A LinkedIn posting often names its poster in the
    # "Meet the hiring team" card, which the description does not include.
    # One logged-out look at the public page, in either mode.
    if not job[13] and str(job_id).isdigit():
        import public_jobs
        step('Looking up who posted the job on LinkedIn')
        poster = await public_jobs.fetch_poster(job_id)
        if poster:
            print(f"  -> Job poster: {poster}")
            job = tuple(job[:13]) + (poster,) + tuple(job[14:])

    groq_client = get_groq_client()
    gemini_client = get_gemini_client()
    
    if not any_model_configured(groq_client, gemini_client):
        print("Error: no model configured - set INFOMANIAK_API_TOKEN, ANTHROPIC_API_KEY, GEMINI_API_KEY or GROQ_API_KEY.")
        conn.close()
        return False
        
    cv_text = extract_text(CV_PATH)
    try:
        with open(DOSSIER_PATH, 'r', encoding='utf-8') as f:
            dossier_text = f.read()
    except Exception as e:
        print(f"Error reading Career Dossier: {e}")
        conn.close()
        return False
        
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    
    job_id, title, company, location, description, link, score, reasoning, status, created_at, is_promoted, estimated_salary, is_recruiter, hiring_manager_name, jd_language, application_notes = job
    print(f"Generating documents for {company}: {title}...")
    
    baseline_pdf_path = CV_PATH.replace('.docx', '.pdf')
    if not os.path.exists(baseline_pdf_path):
        print("Converting baseline CV to PDF for page counting...")
        convert_to_pdf_libreoffice(CV_PATH)
    baseline_page_count = get_pdf_page_count(baseline_pdf_path) or 3
    # The job's regional CV norms (cv_norms.py): first from its location; the
    # employer's headquarters, known once the model has answered, can still
    # drop the photo. CV_PAGE_LIMIT=template keeps the template's own length.
    stored = conn.execute('SELECT country, work_arrangement, region FROM jobs WHERE job_id = ?',
                          (job_id,)).fetchone()
    stored_country, arrangement, stored_region = stored if stored else (None, None, None)
    if not jd_language:
        # The scorer left the advert's language blank: read it off the advert,
        # or both documents would come out in English.
        jd_language = letter_language(description or '')
        job = tuple(job[:14]) + (jd_language,) + tuple(job[15:])
    norms = cv_norms.for_job(stored_country, location, language=jd_language)
    page_limit = baseline_page_count
    if os.environ.get('CV_PAGE_LIMIT', 'norms').strip().lower() != 'template':
        page_limit = cv_norms.page_target(norms, baseline_page_count)
    # CV_MAX_PAGES is a hard cap: asked of the model, then enforced by
    # shrinking the type if the CV still runs over (fit_to_pages).
    hard_limit = max_cv_pages()
    if hard_limit:
        page_limit = min(page_limit, hard_limit)
    norms_text = cv_norms.prompt_block(norms, page_limit if page_limit < baseline_page_count else None)
    # Outside commuting distance the documents give the country, not the town.
    hide_town = town_hidden(stored_country, stored_region, arrangement, location)
    if hide_town:
        norms_text = (norms_text + '\n' if norms_text else '') + (
            f"- Do not name the candidate's home town ({home_town()}) anywhere: say the country only.")
    profile = load_profile()
    norm_notes = []
    wanted = set(documents or ()) & set(DOCUMENT_KINDS) or set(DOCUMENT_KINDS)
    write_cv = 'cv' in wanted or not any(f.endswith('.docx') for f in _previous_files(job_id, 'cv'))
    write_cl = 'cover_letter' in wanted or not any(f.endswith('.docx')
                                                   for f in _previous_files(job_id, 'cover_letter'))
    writing = ' and '.join(n for n, on in (('CV', write_cv), ('cover letter', write_cl)) if on)

    max_attempts = 2
    for attempt in range(1, max_attempts + 1):
        try:
            step(f'Writing the {writing} text' + ('s' if write_cv and write_cl else '') + (' - second try, shorter' if attempt > 1 else ''))
            texts = generate_tailored_texts(groq_client, gemini_client, job, cv_text, dossier_text,
                                            custom_instructions, cl_language, norms_text)
            if not texts:
                print(f"AI returned empty result for job {job_id}")
                _record_failure(cursor, job_id, failure_status, 'no model returned the documents')
                conn.commit()
                conn.close()
                return False
        except Exception as e:
            print(f"Error generating texts for job {job_id}: {e}")
            _record_failure(cursor, job_id, failure_status, str(e)[:200])
            conn.commit()
            conn.close()
            return False
            
        today = datetime.datetime.now().strftime("%Y%m%d")
        safe_company = file_company(texts, company)
        job_dir = os.path.join(OUTPUT_DIR, f"{today}_{safe_company}_{job_id}")
        
        # The first attempt sets the earlier documents aside; a retry for
        # length replaces its own folder.
        if attempt == 1:
            set_aside_previous(job_id)
        else:
            import shutil
            for d in os.listdir(OUTPUT_DIR):
                if d.endswith(f"_{job_id}"):
                    shutil.rmtree(os.path.join(OUTPUT_DIR, d), ignore_errors=True)
        os.makedirs(job_dir, exist_ok=True)
        
        job_norms = job_cv_norms(texts, stored_country, location, arrangement, jd_language) or norms
        cv_term = (job_norms or {}).get('file_term', 'CV')            # "Resume" in North America
        new_cv_docx = os.path.join(job_dir, document_name(cv_term, safe_company, today, '.docx'))
        new_cl_docx = os.path.join(job_dir, document_name('CoverLetter', safe_company, today, '.docx'))
        new_cv_md = os.path.join(job_dir, document_name(cv_term, safe_company, today, '.md'))
        new_cl_md = os.path.join(job_dir, document_name('CoverLetter', safe_company, today, '.md'))
        
        # A document not asked for is the earlier one, as it was.
        if not write_cv:
            step('Keeping the CV as it was')
            new_cv_docx = carry_over(job_id, 'cv', job_dir) or new_cv_docx
        if not write_cl:
            step('Keeping the cover letter as it was')
            new_cl_docx = carry_over(job_id, 'cover_letter', job_dir) or new_cl_docx

        # Adapt DOCX files
        if write_cv:
            step('Filling in the CV template')
            adapt_cv(CV_PATH, new_cv_docx, texts)
            norm_notes = apply_cv_norms(new_cv_docx, job_norms, profile)
        cv_language = cv_language or jd_language
        if write_cv and not is_english(cv_language):
            print(f"Translating the CV into {cv_language}...")
            try:
                step(f'Translating the CV into {cv_language}')
                translate_docx(new_cv_docx, cv_language)
            except Exception as e:
                print(f"CV left in English: {e}")
                cursor.execute("""INSERT INTO job_history (job_id, event_type, note, created_at)
                                  VALUES (?, 'note_added', ?, ?)""",
                               (job_id, f"The CV could not be translated into {cv_language}; it is in English.",
                                datetime.datetime.now()))
                conn.commit()
        letter_lang = sanitize_generated_texts(texts, company, location, jd_language, cl_language)
        company_hq = texts['company_hq']
        display_company = texts['display_company']
        if write_cl:
            step('Laying out the cover letter' + (f' ({letter_lang})' if letter_lang else ''))
            hiring_manager_name = addressee(job_id, hiring_manager_name, texts)
            texts['cover_letter_body'] = named_greeting(texts['cover_letter_body'], letter_lang,
                                                        hiring_manager_name, texts.get('hiring_manager_gender'))
            adapt_cl(CL_PATH, new_cl_docx, texts['cover_letter_body'], company, display_company, company_hq,
                     hiring_manager_name, letter_lang, gender=texts.get('hiring_manager_gender'),
                     street=texts.get('office_street'), postcode=texts.get('office_postcode'))
        written = [(path, lang, md) for on, path, lang, md in (
            (write_cv, new_cv_docx, cv_language, new_cv_md), (write_cl, new_cl_docx, letter_lang, new_cl_md)) if on]
        for path, lang, md in written:
            if hide_town:
                hide_home_town(path)
            apply_spelling(path, spelling_for(lang, location, company_hq))
            with open(md, 'w') as f:               # the text, as Markdown
                f.write(extract_text(path))
        
        # Convert to PDF
        print(f"Converting DOCX to PDF for {company} (Attempt {attempt})...")
        try:
            if write_cv:
                step('Converting the CV to PDF')
                convert_to_pdf_libreoffice(new_cv_docx)
            if write_cl:
                step('Converting the cover letter to PDF')
                convert_to_pdf_libreoffice(new_cl_docx)
        except Exception as e:
            print(f"PDF conversion failed: {e}")
            
        new_cv_pdf = new_cv_docx.replace('.docx', '.pdf')
        new_page_count = get_pdf_page_count(new_cv_pdf) if write_cv else None      # a kept CV is not refitted
        
 
        if new_page_count and new_page_count > page_limit:
            if attempt < max_attempts:
                print(f"Generated CV is {new_page_count} pages (limit {page_limit}). Retrying...")
                step(f'The CV is {new_page_count} pages, over {page_limit}: asking for a shorter version')
                custom_instructions = (custom_instructions or "") + f"\n\nCRITICAL: The previous generation was too long ({new_page_count} pages). It MUST fit on {page_limit} page{'s' if page_limit > 1 else ''}. " + cv_norms.SHORTEN_ORDER
                continue
            elif hard_limit:
                step(f'The CV is still {new_page_count} pages: shrinking the text to fit {page_limit}')
                scale, fitted = fit_to_pages(new_cv_docx, page_limit,
                                             on_try=lambda pct: step(f'Fitting the CV to {page_limit} pages: '
                                                                     f'text at {pct}%'))
                if scale:
                    print(f"Fitted the CV to {fitted} page(s): text at {round(scale * 100)}%.")
                    norm_notes.append(f'fitted to {page_limit} page{"s" if page_limit > 1 else ""}: '
                                      f'text and spacing at {round(scale * 100)}%')
                elif fitted is None:
                    norm_notes.append('the CV could not be fitted to the page limit: its PDF could not be made')
                else:
                    norm_notes.append(f'the CV is {fitted} pages even with text at '
                                      f'{round(FIT_SCALES[-1] * 100)}%, over the {page_limit} set in CV_MAX_PAGES')
                break
            else:
                print(f"Generated CV is still too long after {max_attempts} attempts. Keeping it.")
                if page_limit < baseline_page_count:
                    norm_notes.append(f'the CV is {new_page_count} pages, over the {page_limit} expected there')
                break
        else:
            break

    # Every document must have its PDF: one a failed conversion left out is
    # made again, and one that still fails is said in the job's history,
    # never passed over as finished.
    for docx in (new_cv_docx, new_cl_docx):
        pdf = os.path.splitext(docx)[0] + '.pdf'
        if not os.path.exists(docx):
            continue
        if not os.path.exists(pdf) or os.path.getmtime(pdf) < os.path.getmtime(docx):
            try:
                step(f'Converting {os.path.basename(docx)} to PDF again')
                convert_to_pdf_libreoffice(docx)
            except Exception as e:
                print(f"PDF conversion failed again: {e}")
                cursor.execute("""INSERT INTO job_history (job_id, event_type, note, created_at)
                                  VALUES (?, 'note_added', ?, ?)""",
                               (job_id, f"No PDF of {os.path.basename(docx)}: LibreOffice did not convert it. "
                                        f"Regenerate, or export it from Word.", datetime.datetime.now()))
                conn.commit()

    if cv_norms.dossier_wanted(job_norms):
        dossier = os.path.join(job_dir, document_name('Dossier', safe_company, today, '.pdf'))
        try:
            step('Building the application dossier PDF')
            included = build_dossier(dossier, new_cl_docx.replace('.docx', '.pdf'), new_cv_pdf, profile)
            if included is not None:
                norm_notes.append('application dossier PDF built (cover letter, CV'
                                  + ''.join(f', {k}' for k in included) + ')')
        except Exception as e:
            norm_notes.append(f'the dossier PDF could not be built ({e})')
    if job_norms and write_cv:
        cursor.execute("""INSERT INTO job_history (job_id, event_type, note, created_at)
                          VALUES (?, 'note_added', ?, ?)""",
                       (job_id, f"CV norms for {job_norms['country'].title()} ({job_norms['label']}): "
                                + ('; '.join(norm_notes) if norm_notes else 'nothing to change') + '.',
                        datetime.datetime.now()))
        conn.commit()
            
        
    # Save Job Description as PDF using Playwright
    step('Saving the advert as PDF')
    pdf_dir = os.path.join(CVS_DIR, 'jobs')
    os.makedirs(pdf_dir, exist_ok=True)
    safe_title = "".join(x for x in title if x.isalnum() or x in " -_")
    jd_pdf_filename = f"{job_id}_{safe_company}_{safe_title}.pdf"
    jd_pdf_path = os.path.join(pdf_dir, jd_pdf_filename)
    
    try:
        async with async_playwright() as p:
            browser = await p.chromium.launch()
            page = await browser.new_page()
            html_content = f"<h1>{title} at {company}</h1><p>{location}</p><hr><pre style='white-space: pre-wrap;'>{description}</pre>"
            await page.set_content(html_content)
            await page.pdf(path=jd_pdf_path)
            await browser.close()
    except Exception as pdf_err:
        print(f"Failed to generate JD PDF for {job_id}: {pdf_err}")
        
    # Update status
    # Generation triggered from the Approve button must leave the job in the
    # Approved column, not bounce it back to To Do.
    if final_status is not None:
        cursor.execute('UPDATE jobs SET status = ? WHERE job_id = ?', (final_status, job_id))
    conn.commit()
    conn.close()
    print(f"Finished generating assets for {company}.")
    return True

async def run_generator():
    import db
    conn = db.get_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT job_id, title, company, description, reasoning, location FROM jobs WHERE status = "to_apply"')
    unprocessed_jobs = cursor.fetchall()
    conn.close()
    
    if not unprocessed_jobs:
        print("No jobs ready for document generation.")
        return
        
    total_jobs = len(unprocessed_jobs)
    for idx, job in enumerate(unprocessed_jobs, 1):
        if progress_tracker.is_stop_requested():
            print("Stop requested during generation!")
            break
        progress_tracker.set_status("Generating Assets", idx, total_jobs)
        
        job_id = job[0]
        print(f"[{idx}/{total_jobs}] Processing job {job_id}...")
        await generate_for_job(job_id)

if __name__ == '__main__':
    import asyncio
    asyncio.run(run_generator())
