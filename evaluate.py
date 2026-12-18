import db
import os
import json
import re
from groq import Groq
from google import genai
from docx import Document
import time
import progress_tracker
import llm
import scoring

CVS_DIR = os.environ.get('CVS_DIR', 'cvs')


def min_pass_score():
    """The score at or above which a job goes to To Do - and from which the
    prompt asks for recruiter, hiring manager and language. The salary
    estimate is asked for every job."""
    return db.min_pass_score()


def format_min_score():
    """The pass mark for the prompt: "7", or "6.5" when set so."""
    mark = min_pass_score()
    return f'{mark:g}'

DOSSIER_NAME = os.environ.get('DOSSIER_NAME', 'Career_Dossier.md')
DOSSIER_PATH = os.path.join(CVS_DIR, 'docs', DOSSIER_NAME)

def load_prompt(filename):
    path = os.path.join(os.path.dirname(__file__), 'prompts', filename)
    with open(path, 'r', encoding='utf-8') as f:
        return f.read()
# The cascades live in llm.py; named here for the modules importing them.
GEMINI_MODELS = llm.GEMINI_MODELS
GROQ_MODELS = llm.GROQ_MODELS

# Infomaniak's endpoint only accepts response_format 'json_schema', so the
# shapes the prompts ask for have to be spelled out. Fields the prompt lets
# the model skip below a score of 8 are nullable rather than omitted.
EVAL_SCHEMA = {
    'type': 'object',
    'properties': {
        # Each factor 0-100; the score itself is computed from them in code
        # (scoring.composite), with the model's weights.
        'factors': scoring.schema(),
        # A rule that rules the job out entirely ("Already applied"): only the
        # reasons in HARD_RULES cap the score; every other rule works through
        # the factors.
        'rule_reason': {'type': ['string', 'null']},
        # The model's own 1-10 verdict, kept for comparison; not the score.
        'overall': {'type': ['integer', 'null']},
        'reasoning': {'type': 'string'},
        'missing_skills': {'type': 'array', 'items': {'type': 'string'}},
        'salary_estimate': {'type': ['string', 'null']},
        # The same estimate as one figure, for the relocation rule in code.
        'salary_annual': {'type': ['integer', 'null']},
        'is_recruiter': {'type': ['boolean', 'null']},
        'hiring_manager_name': {'type': ['string', 'null']},
        # A recruiter's unnamed end client: a best guess, for the candidate only.
        'likely_clients': {'type': ['string', 'null']},
        # The advert's closing date, YYYY-MM-DD (year 0000 when it gives none).
        'application_deadline': {'type': ['string', 'null']},
        'jd_language': {'type': ['string', 'null']},
        # Facts, not judgements: location_gate() applies the rules to them.
        'work_arrangement': {'type': 'string', 'enum': ['on-site', 'hybrid', 'remote', 'unknown']},
        'country': {'type': ['string', 'null']},
        'region': {'type': ['string', 'null']},
        'track': {'type': ['string', 'null']},
    },
    'required': ['factors', 'rule_reason', 'work_arrangement', 'country', 'region', 'reasoning'],
}

COMPARE_SCHEMA = {
    'type': 'object',
    'properties': {
        'preferred_job': {'type': 'string'},
        'reasoning': {'type': 'string'},
    },
    'required': ['preferred_job', 'reasoning'],
}


def compare_jobs(groq_client, gemini_client, comp_prompt):
    """The clients are unused: llm.py asks every provider, in LLM_PROVIDERS order."""
    delay = 2
    for attempt in range(3):
        result = llm.chat_json(comp_prompt, COMPARE_SCHEMA, task='scoring')
        if result:
            return result
        time.sleep(delay)
        delay *= 2
    return None

def get_previous_applications():
    """(company, title) of every application actually sent: Applied,
    Interviewing, Offer or Declined, or Rejected after having been Applied (a
    decline recorded before the Declined column existed).
    Plain 'rejected' also covers jobs turned down by hand or by the
    same-company comparison - never applied to - and listing those told the
    model they were applications."""
    conn = db.get_connection()
    rows = conn.execute('''
        SELECT company, title FROM jobs j
        WHERE status IN ('applied', 'interviewing', 'offer', 'declined')
           OR (status = 'rejected' AND EXISTS (SELECT 1 FROM job_history h
                WHERE h.job_id = j.job_id AND h.new_status = 'applied'))''').fetchall()
    conn.close()
    return [(company or '', title or '') for company, title in rows]


def applications_at(company, previous_applications, description=''):
    """The past applications that could be duplicates of a job at `company` -
    only that company's, and those at a company the advert itself names: a
    board or an agency posts under its own name ("Jobup"), and the copy may be
    in another language, so neither the title nor the company matches. The
    whole list was 40,000+ characters that buried the rules."""
    from dedupe import company_key
    from folding import fold
    key = company_key(company)
    text = ' ' + re.sub(r'\W+', ' ', fold(description or '')) + ' '

    def named(c):
        k = company_key(c)
        # The name as whole words, and long enough not to be a common word.
        return len(k.replace(' ', '')) >= 3 and f' {fold(k)} ' in text

    same = [f'{c} - {t}' for c, t in previous_applications
            if (key and (company_key(c) == key or key in company_key(c) or company_key(c) in key))
            or named(c)]
    return same or ['(none at this company)']


def _allowed(setting):
    return {v.strip().lower() for v in os.environ.get(setting, '').split(',') if v.strip()}


DEFAULT_REGION_TYPE = 'first-level region (state, province, canton, department...), as its usual short code'


def region_fact():
    """The prompt's line asking for the job's region, in the home country's terms."""
    home = os.environ.get('HOME_COUNTRY', '').strip()
    kind = os.environ.get('REGION_TYPE', '').strip() or DEFAULT_REGION_TYPE
    where = f'for a job in {home}' if home else 'for any job'
    return f'- "region": {where}, its {kind}; else null.'


def salary_currency():
    """The currency pay is compared in (SALARY_CURRENCY, an ISO code)."""
    return os.environ.get('SALARY_CURRENCY', '').strip().upper() or 'EUR'


def prompt_example_facts():
    """The example answer's location and currencies, from the candidate's own
    settings, so the example points to no particular country."""
    home = os.environ.get('HOME_COUNTRY', '').strip()
    regions = [r.strip() for r in (os.environ.get('HOME_REGIONS', '') or os.environ.get('ONSITE_REGIONS', '')).split(',')
               if r.strip()]
    currency = salary_currency()
    return {
        '{example_country}': json.dumps(home) if home else 'null',
        '{example_region}': json.dumps(regions[0]) if home and regions else 'null',
        '{salary_currency}': currency,
        '{other_currency}': 'USD' if currency == 'EUR' else 'EUR',
    }


def _home():
    return os.environ.get('HOME_COUNTRY', '').strip().lower()


def location_gate(result):
    """The hard location rules, applied in code to the facts the model reports.
    The model knows a town's region, but it does not reliably apply a rule
    such as "on-site only in these three regions": asked directly, it called
    an on-site role outside them compliant. Settings (.env, empty = no rule):
    HOME_COUNTRY - on-site and hybrid jobs are fine anywhere in it;
    ONSITE_REGIONS - on-site jobs only in these regions (of HOME_COUNTRY when
    set); HYBRID_COUNTRIES - hybrid jobs also in these countries; and for a
    move abroad RELOCATION_COUNTRIES with RELOCATION_MIN_SALARY: a job there
    that breaks the other rules passes when the model's annual pay estimate
    (salary_annual, in SALARY_CURRENCY) reaches the bar. Returns the reason when a
    rule is broken, else None."""
    arrangement = (result.get('work_arrangement') or '').lower()
    country = (result.get('country') or '').strip()
    region = (result.get('region') or '').strip()
    home, regions = _home(), _allowed('ONSITE_REGIONS')
    hybrid = _allowed('HYBRID_COUNTRIES') | ({home} if home else set())
    broken = None
    if arrangement == 'on-site':
        if home and country.lower() != home:
            broken = f"Location mismatch: on-site in {country or 'an unknown place'}"
        elif regions and region.lower() not in regions:
            broken = f"Location mismatch: on-site in {region or country or 'an unknown place'}"
    elif arrangement == 'hybrid' and hybrid and country.lower() not in hybrid:
        broken = f"Location mismatch: hybrid in {country or 'an unknown country'}"
    if broken and country.lower() in _allowed('RELOCATION_COUNTRIES'):
        bar = int(os.environ.get('RELOCATION_MIN_SALARY', '0') or 0)
        pay, cur = result.get('salary_annual'), salary_currency()
        if isinstance(pay, (int, float)) and pay >= bar:
            return None
        return (f"Location mismatch: {arrangement} in {country}, worth a move only from "
                f"{cur} {bar:,} a year (estimated: {f'{cur} {int(pay):,}' if isinstance(pay, (int, float)) else 'unknown'})")
    return broken


def location_penalty(result):
    """Points off a job that passes the rules but means moving: (points, why).
    Without it a London role and one near home with the same fit both scored
    9. Settings (.env, 0 = none): RELOCATION_PENALTY for a job outside
    HOME_COUNTRY that is not remote; REGION_MOVE_PENALTY for an on-site or
    hybrid job in HOME_COUNTRY outside HOME_REGIONS."""
    arrangement = (result.get('work_arrangement') or '').lower()
    country = (result.get('country') or '').strip()
    region = (result.get('region') or '').strip()
    home = _home()
    if arrangement == 'remote' or not home or not country:
        return 0, None
    if country.lower() != home:
        points = int(os.environ.get('RELOCATION_PENALTY', '0') or 0)
        return (points, f'A move to {country}: -{points}') if points else (0, None)
    regions = _allowed('HOME_REGIONS')
    if regions and region and arrangement in ('on-site', 'hybrid') and region.lower() not in regions:
        points = int(os.environ.get('REGION_MOVE_PENALTY', '0') or 0)
        return (points, f'{arrangement.capitalize()} in {region}, away from home: -{points}') if points else (0, None)
    return 0, None


def with_note(reasoning, note):
    """The reasoning with a note from the code after it, as its own
    paragraph: the model's Pros and Cons lists come first."""
    reasoning = (reasoning or '').strip()
    if note in reasoning:
        return reasoning
    return f"{reasoning}\n\n{note}.".strip()


def apply_location_rules(result):
    """The location gate, then the move penalty, on a model's answer (in place)."""
    score = result.get('score') or 0
    broken = location_gate(result)
    if broken:
        if score > 2:
            result['score'] = 2.0
            result['reasoning'] = with_note(result.get('reasoning'), broken)
        return result
    points, why = location_penalty(result)
    if points and score > 1:
        result['score'] = round(max(1, score - points), 2)
        result['reasoning'] = with_note(result.get('reasoning'), f"{why} (fit {format_score(score)})")
    return result


def format_score(score):
    """A score as the board shows it: two decimals (7.25), whole numbers too."""
    try:
        return f'{float(score):.2f}'
    except (TypeError, ValueError):
        return str(score)


DEFAULT_HARD_RULES = 'Already applied,Blacklisted company'
# What the location factor becomes when a job breaks the location rules.
LOCATION_BROKEN = 0


def hard_rules():
    """Rule reasons that still rule a job out (score 1): HARD_RULES in .env,
    comma-separated. Facts, not judgements - an application already sent, a
    company never to apply to. Everything else is weighed in the factors."""
    setting = os.environ.get('HARD_RULES')
    setting = DEFAULT_HARD_RULES if setting is None else setting
    return [r.strip().lower() for r in setting.split(',') if r.strip()]


# Adverts open only to a country's own citizens (Gulf nationalisation
# programmes). Any of these in the title marks one; in the advert's text only an
# explicit restriction does - "Emirati" alone also appears in ordinary adverts.
NATIONALS_ONLY_REASON = 'Nationals only'
_NATIONALS = r'(?:uae|emirati|saudi)\s+nationals?|emiratis?'
NATIONALS_TITLE = re.compile(r'\b(?:uaen|' + _NATIONALS + r'|saudi\s+nationals?)\b', re.I)
NATIONALS_TEXT = re.compile(
    r'\b(?:(?:' + _NATIONALS + r')\s+only|only\s+(?:open\s+to\s+|for\s+)?(?:' + _NATIONALS + r')'
    r'|(?:open|restricted|limited|exclusive(?:ly)?)\s+(?:only\s+)?(?:to|for)\s+(?:' + _NATIONALS + r'))\b', re.I)


def nationals_only(title, description=''):
    """Whether the advert is open only to UAE or Saudi nationals."""
    return bool(NATIONALS_TITLE.search(title or '') or NATIONALS_TEXT.search(description or ''))


def rule_out(result, reason):
    """Score 1 with the reason noted after the reasoning (in place)."""
    result['score'] = 1.0
    result['rule_reason'] = reason
    result['reasoning'] = with_note(result.get('reasoning'), reason)
    return result


def deadline(value, added=None):
    """The advert's closing date as the model gave it, checked: 'YYYY-MM-DD'
    or None. A date without a year (the model writes 0000) is the first such
    day on or after the day the job was added (`added`, else today); a date
    more than a year before that, or two years after, is not believed."""
    import datetime
    match = re.match(r'^\s*(\d{4})-(\d{1,2})-(\d{1,2})', str(value or ''))
    if not match:
        return None
    year, month, day = (int(g) for g in match.groups())
    try:
        start = datetime.date.fromisoformat(str(added or '')[:10])
    except ValueError:
        start = datetime.date.today()
    try:
        if year == 0:
            found = datetime.date(start.year, month, day)
            if found < start:
                found = datetime.date(start.year + 1, month, day)
        else:
            found = datetime.date(year, month, day)
    except ValueError:
        return None
    if not -366 <= (found - start).days <= 731:
        return None
    return found.isoformat()


# Wording that announces a closing date, for finding the adverts worth asking about.
DEADLINE_WORDS = re.compile(
    r"deadline|closing date|apply by|apply before|applications? (?:close|until|by|must be)|no later than|closes? on"
    r"|date limite|d[ée]lai de (?:candidature|postulation)|jusqu'au|au plus tard|postuler avant"
    r"|bewerbungsfrist|bis zum|bis sp[äa]testens|einsendeschluss|scadenza|entro il", re.I)
DEADLINES_SCHEMA = {
    'type': 'object',
    'properties': {'deadlines': {'type': 'array', 'items': {
        'type': 'object',
        'properties': {'id': {'type': 'string'}, 'date': {'type': ['string', 'null']}},
        'required': ['id', 'date']}}},
    'required': ['deadlines'],
}
DEADLINES_PROMPT = """Each block below is an excerpt of a job advert. For each, give "date": the last
day applications are accepted, as "YYYY-MM-DD", only if the excerpt states one.
Use the year 0000 when it gives the day and month without a year. null when no
closing date is stated: a start date, a project deadline or the posting date is
not one. Answer as {{"deadlines": [{{"id": ..., "date": ...}}, ...]}}.

{blocks}
"""


def fill_deadlines(statuses=None, batch=15, ask=None):
    """Store the closing date of jobs scored before it was read, for the
    adverts whose text announces one (DEADLINE_WORDS): the passages around
    that wording go to the model, many per prompt. Returns how many were set."""
    ask = ask or (lambda prompt: llm.chat_json(prompt, DEADLINES_SCHEMA, task='scoring'))
    conn = db.get_connection()
    where, args = "deadline IS NULL AND COALESCE(description, '') != ''", ()
    if statuses:
        where += f" AND status IN ({','.join('?' * len(statuses))})"
        args = tuple(statuses)
    rows = conn.execute(f'SELECT job_id, description, created_at FROM jobs WHERE {where}', args).fetchall()
    conn.close()
    found = []
    for job_id, text, added in rows:
        spots = [m.start() for m in DEADLINE_WORDS.finditer(text)][:3]
        if spots:
            excerpt = ' ... '.join(' '.join(text[max(0, at - 150):at + 250].split()) for at in spots)
            found.append((str(job_id), excerpt, added))
    filled = 0
    for start in range(0, len(found), batch):
        chunk = found[start:start + batch]
        blocks = '\n\n'.join(f'id: {job_id}\n{excerpt}' for job_id, excerpt, _ in chunk)
        answer = ask(DEADLINES_PROMPT.format(blocks=blocks)) or {}
        added_on = {job_id: added for job_id, _, added in chunk}
        for item in answer.get('deadlines') or []:
            job_id = str(item.get('id'))
            day = deadline(item.get('date'), added_on.get(job_id)) if job_id in added_on else None
            if day:
                db.set_deadline(job_id, day)
                filled += 1
        print(f'[{min(start + batch, len(found))}/{len(found)}] deadlines found: {filled}')
    return filled


def likely_clients(result):
    """The model's guess at a recruiter's unnamed end client, one short
    line - None for a direct role or when it gave none."""
    guess = ' '.join(str(result.get('likely_clients') or '').split())
    if not result.get('is_recruiter') or guess.lower() in ('', 'null', 'none', 'unknown', 'n/a'):
        return None
    return guess[:200]


def apply_factors(result, model=None):
    """The board score from the model's factors (in place).

    Nothing caps the score: a weak factor is outweighed by strong ones. The
    location rules work through the location factor instead - a job that
    breaks them (location_gate, on the facts the model reported) gets
    location 0, and its reasoning says why. Only a reason in HARD_RULES
    ("Already applied") sets the score to 1. A reply with no factors (an
    old-style answer) keeps its score and gets the old location rules."""
    result['scored_by'] = model
    if not isinstance(result.get('factors'), dict):
        if 'score' not in result:
            result['score'] = float(result.get('overall') or 0)
        return apply_location_rules(result)
    factors = scoring.clean_factors(result['factors'])
    broken = location_gate(result)
    if broken:
        factors['location'] = min(factors['location'], LOCATION_BROKEN)
        result['reasoning'] = with_note(result.get('reasoning'), f"{broken}: location {LOCATION_BROKEN}")
    result['factors'] = factors
    result['score'] = scoring.composite(factors, model)
    reason = (result.get('rule_reason') or '').strip()
    if reason and any(reason.lower().startswith(rule) for rule in hard_rules()):
        result['score'] = 1.0
        result['reasoning'] = with_note(result.get('reasoning'), reason)
    return result


OTHER_TRACK = 'Other'


def get_tracks():
    # Imported here, as adzuna.py does: scraper pulls in Playwright.
    from scraper import get_tracks as read_tracks
    return read_tracks()


def tracks_text(tracks):
    """The track list for the prompt, one "- Name: description" per line."""
    return '\n'.join(f'- {name}: {about}' if about else f'- {name}' for name, about in tracks)


def normalise_track(value, tracks):
    """The configured track name the model meant (case and spacing aside), or
    "Other" - never a name it made up. None when no tracks are configured."""
    if not tracks:
        return None
    wanted = ' '.join(str(value or '').split()).lower()
    for name, _ in tracks:
        if ' '.join(name.split()).lower() == wanted:
            return name
    return OTHER_TRACK


def get_evaluation_rules():
    rules_path = os.path.join(CVS_DIR, 'rules.md')
    if not os.path.exists(rules_path):
        return ""
    with open(rules_path, 'r') as f:
        return f.read()

def any_model_configured(groq_client=None, gemini_client=None):
    """True when at least one provider in LLM_PROVIDERS can answer. The
    clients are kept for the callers' sake: llm.py makes its own."""
    return bool(llm.configured())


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

# What the model is told for a job whose location field read "Fully Remote"
# and reached us as the village of Fully (db.clean_location).
FULLY_REMOTE_LOCATION = ('Fully remote - the job is done from anywhere and is tied to no town or region. '
                         '(The location field said "Fully Remote"; it does not mean Fully in Switzerland.)')


def evaluate_job(groq_client, gemini_client, job_title, job_company, job_location, job_desc, cv_text, previous_applications, rules_text, is_promoted, custom_instructions=None):
    """Score one job: the model's verdict, then the hard location rules on top."""
    if previous_applications and isinstance(previous_applications[0], tuple):
        previous_applications = applications_at(job_company, previous_applications, job_desc)
    remote = db.is_fully_remote(job_location)
    if remote:
        job_location = FULLY_REMOTE_LOCATION
    result = _ask_evaluator(groq_client, gemini_client, job_title, job_company, job_location, job_desc,
                            cv_text, previous_applications, rules_text, is_promoted, custom_instructions)
    if result:
        if remote:
            # Whatever the model made of it: remote, and in no region.
            result['work_arrangement'], result['region'] = 'remote', None
        result['track'] = normalise_track(result.get('track'), get_tracks())
        apply_factors(result, llm.answered_by()[1])
        if nationals_only(job_title, job_desc):
            rule_out(result, NATIONALS_ONLY_REASON)
    return result


def _ask_evaluator(groq_client, gemini_client, job_title, job_company, job_location, job_desc, cv_text, previous_applications, rules_text, is_promoted, custom_instructions=None):
    prompt_template = load_prompt('eval_prompt.txt')
    for placeholder, value in prompt_example_facts().items():
        prompt_template = prompt_template.replace(placeholder, value)
    # Everything before the job is the same for every job - the CV, the
    # rules, the instructions: the cacheable start of the prompt.
    head = prompt_template.replace('{cv_text}', cv_text) \
                          .replace('{rules_text}', rules_text) \
                          .replace('{factors}', scoring.prompt_lines()) \
                          .replace('{factor_example}', json.dumps({f: 70 for f in scoring.FACTORS})) \
                          .replace('{min_score}', format_min_score()) \
                          .replace('{tracks}', tracks_text(get_tracks()) or '(none configured)') \
                          .replace('{region_fact}', region_fact())
    prompt = head.replace('{job_title}', job_title) \
                 .replace('{job_company}', job_company) \
                 .replace('{job_location}', job_location) \
                 .replace('{is_promoted}', str(is_promoted)) \
                 .replace('{job_desc}', job_desc) \
                 .replace('{previous_applications}', chr(10).join(previous_applications))
    cache_prefix = head[:head.index('THE JOB\nJob Title: {job_title}')]

    if custom_instructions:
        prompt += f"\n\nCRITICAL CUSTOM INSTRUCTIONS FROM USER FOR RE-EVALUATION:\n{custom_instructions}\n"
    
    
    max_retries = 5
    delay = 10

    for attempt in range(max_retries):
        # Every provider, in LLM_PROVIDERS order (llm.py).
        result = llm.chat_json(prompt, EVAL_SCHEMA, task='scoring', cache_prefix=cache_prefix)
        if result:
            return result

        if not any_model_configured(groq_client, gemini_client):
            print("Error: no model configured - set INFOMANIAK_API_TOKEN, ANTHROPIC_API_KEY, GEMINI_API_KEY or GROQ_API_KEY.")
            return None

        # Every provider failed: a hard wall, usually quotas.
        print(f"All models exhausted. Sleeping for {delay} seconds to clear quotas before trying again...")
        time.sleep(delay)
        delay *= 2

    print("Max retries exceeded. Could not evaluate job.")
    return None

def run_evaluation():
    db.init_db()
    unscored_jobs = db.get_unscored_jobs()
    
    if not unscored_jobs:
        print("No unscored jobs found.")
        return
    
    print(f"Found {len(unscored_jobs)} jobs to evaluate.")
    
    groq_client = get_groq_client()
    gemini_client = get_gemini_client()
    
    if not any_model_configured(groq_client, gemini_client):
        print("Error: no model configured - set INFOMANIAK_API_TOKEN, ANTHROPIC_API_KEY, GEMINI_API_KEY or GROQ_API_KEY.")
        return

    print("Loading Career Dossier...")
    try:
        with open(DOSSIER_PATH, 'r', encoding='utf-8') as f:
            cv_text = f.read()
    except Exception as e:
        print(f"Error reading Career Dossier: {e}")
        return

    previous_applications = get_previous_applications()
    rules_text = get_evaluation_rules()
    
    eval_stats = {'score_counts': {}, 'recent_backlog': [], 'near_misses': [], 'scores': []}

    total_jobs = len(unscored_jobs)
    for idx, job in enumerate(unscored_jobs, 1):
        if progress_tracker.is_stop_requested():
            print("Stop requested during evaluation!")
            break
        progress_tracker.set_status("Evaluating Jobs", idx, total_jobs)
        
        job_id, title, company, location, description, is_promoted = job
        print(f"[{idx}/{total_jobs}] Evaluating: {title} at {company} ({location}) (Promoted: {is_promoted})...")
        
        result = evaluate_job(
            groq_client,
            gemini_client,
            title, company, location, description, cv_text, previous_applications, rules_text, is_promoted)
        if result:
            score = result.get('score', 0)
            reasoning = result.get('reasoning', '')
            estimated_salary = result.get('salary_estimate', None)
            is_recruiter = result.get('is_recruiter', None)
            hiring_manager_name = result.get('hiring_manager_name', None)
            jd_language = result.get('jd_language', None)
            
            print(f"--> Score: {format_score(score)}/10")
            if score >= min_pass_score():
                print(f"--> Salary: {estimated_salary} | Recruiter: {is_recruiter} | HM: {hiring_manager_name} | Lang: {jd_language}")
            
            # One role per company only makes sense for a direct employer. A
            # recruiter or job aggregator posts for many unrelated
            # clients under one name, and comparing those rejected real matches.
            track = result.get('track')
            if score >= min_pass_score() and not is_recruiter:
                competing = db.get_competing_jobs(company, job_id, track)
                if competing:
                    c_id, c_title, c_desc = competing[0]
                    print(f"--> Found competing active job for {company}: '{c_title}'. Invoking AI comparison...")
                    comp_prompt_template = load_prompt('compare_prompt.txt')
                    comp_prompt = comp_prompt_template.replace('{title}', title) \
                                                      .replace('{company}', company) \
                                                      .replace('{description}', description) \
                                                      .replace('{c_title}', c_title) \
                                                      .replace('{c_desc}', c_desc) \
                                                      .replace('{cv_text}', cv_text)
                    comp_result = compare_jobs(groq_client, gemini_client, comp_prompt)
                    if comp_result:
                        # The prompt asks for "new"/"old" in lower case; this
                        # compared against 'NEW' for months, so the new job was
                        # rejected even when the model preferred it.
                        pref = str(comp_result.get('preferred_job', 'old')).strip().lower()
                        comp_reason = comp_result.get('reasoning', '')
                        if pref == 'new':
                            print(f"--> AI prefers the NEW job. Rejecting old job '{c_title}'...")
                            db.update_job_status(c_id, 'rejected')
                        else:
                            print(f"--> AI prefers the OLD job. Rejecting new job '{title}'...")
                            score = 1
                            reasoning = f"Rejected in favor of existing backlog job '{c_title}'. AI Reasoning: {comp_reason}"
            
            # Counted after the comparison, so a job rejected in favour of an
            # existing one is not announced in the summary as a new match.
            bucket = max(1, min(10, int(score)))        # the summary counts whole points
            eval_stats['score_counts'][bucket] = eval_stats['score_counts'].get(bucket, 0) + 1
            eval_stats['scores'].append((job_id, score))      # the run's grand average
            entry = {'job_id': job_id, 'title': title, 'company': company, 'score': score}
            if score >= min_pass_score():
                eval_stats['recent_backlog'].append(entry)
            elif score >= float(os.environ.get('NEAR_MISS_SCORE', 6)):
                # Worth a look even though they did not clear the bar - otherwise a
                # run with nothing over the bar produces a summary with nothing to click.
                eval_stats['near_misses'].append(entry)

            db.update_job_score(job_id, score, reasoning, estimated_salary, is_recruiter,
                                hiring_manager_name, jd_language, track,
                                factors=result.get('factors'), scored_by=result.get('scored_by'),
                                salary_annual=result.get('salary_annual'))
            db.set_location_facts(job_id, result)
            db.set_likely_clients(job_id, likely_clients(result))
            db.set_deadline(job_id, deadline(result.get('application_deadline'), db.job_added(job_id)))
            mark_salary_stated(job_id, estimated_salary)
        else:
            print("--> Failed to evaluate.")
            
        # Dynamic Rate limit sleep
        # We don't want a fixed 4.5s delay if we are using Pro models, but 1.5s should be safe since the cascade handles the rest.
        time.sleep(1.5)
        
    return eval_stats

def evaluate_single_job(job_id, custom_instructions=None):
    db.init_db()
    conn = db.get_connection()
    cursor = conn.cursor()
    cursor.execute('SELECT job_id, title, company, location, description, is_promoted FROM jobs WHERE job_id = ?', (job_id,))
    job = cursor.fetchone()
    conn.close()
    
    if not job:
        print(f"Job {job_id} not found.")
        return False
        
    groq_client = get_groq_client()
    gemini_client = get_gemini_client()
    
    if not any_model_configured(groq_client, gemini_client):
        print("Error: no model configured - set INFOMANIAK_API_TOKEN, ANTHROPIC_API_KEY, GEMINI_API_KEY or GROQ_API_KEY.")
        return False
        
    try:
        with open(DOSSIER_PATH, 'r', encoding='utf-8') as f:
            cv_text = f.read()
    except Exception as e:
        print(f"Error reading Career Dossier: {e}")
        return False
        
    previous_applications = get_previous_applications()
    rules_text = get_evaluation_rules()
    
    job_id, title, company, location, description, is_promoted = job
    print(f"Evaluating: {title} at {company} ({location}) (Promoted: {is_promoted})...")
    
    result = evaluate_job(
        groq_client,
        gemini_client,
        title, company, location, description, cv_text, previous_applications, rules_text, is_promoted, custom_instructions)
        
    if result:
        score = result.get('score', 0)
        reasoning = result.get('reasoning', '')
        estimated_salary = result.get('salary_estimate', None)
        is_recruiter = result.get('is_recruiter', None)
        hiring_manager_name = result.get('hiring_manager_name', None)
        jd_language = result.get('jd_language', None)
        print(f"--> Score: {format_score(score)}/10")
        
        db.update_job_score(job_id, score, reasoning, estimated_salary, is_recruiter,
                            hiring_manager_name, jd_language, result.get('track'),
                            factors=result.get('factors'), scored_by=result.get('scored_by'),
                                salary_annual=result.get('salary_annual'))
        db.set_location_facts(job_id, result)
        db.set_likely_clients(job_id, likely_clients(result))
        db.set_deadline(job_id, deadline(result.get('application_deadline'), db.job_added(job_id)))
        mark_salary_stated(job_id, estimated_salary)
        return True
    else:
        print("Failed to evaluate.")
        return False

TRACK_SCHEMA = {
    'type': 'object',
    'properties': {'track': {'type': 'string'}},
    'required': ['track'],
}
# Columns a person works from; Rejected and Pending Eval are left out unless asked.
ACTIVE_STATUSES = ('to_apply', 'generated', 'approved', 'ready_to_submit', 'easy_apply',
                   'applied', 'interviewing', 'declined', 'failed')


def classify_tracks(statuses=ACTIVE_STATUSES, ask=None):
    """File jobs scored before tracks existed under one, without re-scoring
    them: a short prompt per job. Returns {track: jobs filed}.
    `ask` is for tests; by default the configured providers answer (llm.py)."""
    tracks = get_tracks()
    if not tracks:
        print('No "# Tracks" section in search_criteria.md - nothing to file jobs under.')
        return {}
    ask = ask or (lambda prompt: llm.chat_json(prompt, TRACK_SCHEMA, task='scoring'))
    template = load_prompt('track_prompt.txt')
    conn = db.get_connection()
    marks = ','.join('?' * len(statuses))
    jobs = conn.execute(f"SELECT job_id, title, company, description FROM jobs "
                        f"WHERE track IS NULL AND status IN ({marks})", statuses).fetchall()
    conn.close()
    counts = {}
    for index, (job_id, title, company, description) in enumerate(jobs, 1):
        prompt = template.replace('{tracks}', tracks_text(tracks)) \
                         .replace('{job_title}', title or '') \
                         .replace('{job_company}', company or '') \
                         .replace('{job_desc}', (description or '')[:3000])
        result = ask(prompt)
        if not result:
            print(f'[{index}/{len(jobs)}] {job_id}: no answer, left unfiled')
            continue
        track = normalise_track(result.get('track'), tracks)
        conn = db.get_connection()
        conn.execute('UPDATE jobs SET track = ? WHERE job_id = ?', (track, job_id))
        conn.commit()
        conn.close()
        counts[track] = counts.get(track, 0) + 1
        print(f'[{index}/{len(jobs)}] {title} at {company}: {track}')
    return counts


LOCATION_SCHEMA = {
    'type': 'object',
    'properties': {
        'work_arrangement': {'type': 'string', 'enum': ['on-site', 'hybrid', 'remote', 'unknown']},
        'country': {'type': ['string', 'null']},
        'region': {'type': ['string', 'null']},
    },
    'required': ['work_arrangement', 'country', 'region'],
}
LOCATION_PROMPT = """Where is this job based?

Job title: {title}
Company: {company}
Location line: {location}
Description (start):
{description}

Report, as JSON:
- "work_arrangement": "on-site", "hybrid", "remote" or "unknown", from the location line and the description.
- "country": the country the job is based in, by its common English name (for a remote job, the country it is tied to, if any; else null).
{region_fact}
"""


def apply_move_penalty(statuses=('to_apply', 'generated'), ask=None):
    """Apply location_penalty to jobs scored before it existed, without
    re-scoring them: a short prompt for the location facts, stored, then the
    points off. A job whose facts are already stored is left alone, so the
    penalty is never taken twice. A job that falls below the pass mark moves
    to Discarded's below-the-bar list (scored). Returns {'checked', 'lowered', 'dropped'}."""
    ask = ask or (lambda prompt: llm.chat_json(prompt, LOCATION_SCHEMA, task='scoring'))
    conn = db.get_connection()
    marks = ','.join('?' * len(statuses))
    jobs = conn.execute(f"SELECT job_id, title, company, location, description, score, reasoning, status "
                        f"FROM jobs WHERE country IS NULL AND work_arrangement IS NULL "
                        f"AND status IN ({marks})", statuses).fetchall()
    conn.close()
    stats = {'checked': 0, 'lowered': 0, 'dropped': 0}
    for index, (job_id, title, company, location, description, score, reasoning, status) in enumerate(jobs, 1):
        facts = ask(LOCATION_PROMPT.format(title=title or '', company=company or '', location=location or '',
                                           description=(description or '')[:3000],
                                           region_fact=region_fact()))
        if not facts:
            print(f'[{index}/{len(jobs)}] {job_id}: no answer, left as it was')
            continue
        stats['checked'] += 1
        db.set_location_facts(job_id, facts)
        result = dict(facts, score=score or 0, reasoning=reasoning or '')
        points, why = location_penalty(result)
        if not points or (score or 0) <= 1:
            continue
        new = round(max(1, score - points), 2)
        new_status = status if new >= min_pass_score() else 'scored'
        conn = db.get_connection()
        conn.execute('UPDATE jobs SET score = ?, reasoning = ? WHERE job_id = ?',
                     (new, with_note(reasoning, f'{why} (fit {format_score(score)})'), job_id))
        conn.commit()
        conn.close()
        if new_status != status:
            db.update_job_status(job_id, new_status)
            stats['dropped'] += 1
        stats['lowered'] += 1
        print(f'[{index}/{len(jobs)}] {title} at {company}: {score} -> {new} ({why})')
    return stats


SALARY_FIGURES_SCHEMA = {
    'type': 'object',
    'properties': {'figures': {'type': 'array', 'items': {
        'type': 'object',
        'properties': {'id': {'type': 'string'}, 'annual': {'type': ['integer', 'null']}},
        'required': ['id', 'annual']}}},
    'required': ['figures'],
}
PAY_WORDS = re.compile(r"chf|eur|usd|gbp|aed|sar|fr\.|[€$£]|/\s?(?:day|hour|h|jour|tag|std)\b|per (?:day|hour)|"
                       r"par (?:jour|heure)|pro (?:tag|stunde)|day rate|daily rate|tagessatz|tjm|taux journalier|"
                       r"salary|salaire|lohn|gehalt|\bpay\b|compensa|r[ée]mun[ée]ra|verg[üu]tung|brutto|gross|"
                       r"p\.a\.|per (?:year|annum|month)|par (?:an|mois)|pro (?:jahr|monat)|\bOTE\b", re.I)


def salary_stated(estimate, description):
    """Whether the pay figure is the advert's own: a number of the estimate
    ("130k-170k CHF", "CHF 950-1,150/day"; a conversion in brackets aside)
    is written in the advert, in any usual form (130k, 130'000, 130 000,
    130.000). One end of a range is enough ("up to 170k"). Otherwise the figure is the scorer's estimate, which
    the board marks with "~"."""
    import re
    text = re.sub(r'\(.*?\)', ' ', str(estimate or ''))
    advert = str(description or '').replace('\u00a0', ' ').replace('\u202f', ' ').replace('\u2019', "'")
    found = re.findall(r"(?<![\w.,'])(\d{1,3}(?:[,'.]\d{3})+|\d+(?:\.\d+)?)\s*(k\b)?", text, flags=re.I)
    values = []
    for digits, kilo in found:
        if re.fullmatch(r"\d{1,3}(?:[,'.]\d{3})+", digits):
            number = float(re.sub(r"[,'.]", '', digits))
        else:
            number = float(digits)
        values.append(int(round(number * (1000 if kilo else 1))))
    values = [v for v in values if v >= 10]
    if not values or not advert:
        return False

    def written(value):
        forms = [str(value)]
        if value >= 1000:
            head, tail = divmod(value, 1000)
            forms = [rf"{head}[ ',.]?{tail:03d}"]
            if tail == 0:
                forms.append(rf'{head}\s?k\b')
            elif tail % 100 == 0:
                forms.append(rf'{head}[.,]{tail // 100}\s?k\b')
        for form in forms:
            for hit in re.finditer(rf"(?<![\d.,'])(?:{form})(?![\d%]|[.,']\d)", advert, flags=re.I):
                # Only beside words of pay: "45,000" alone may be a headcount.
                around = advert[max(0, hit.start() - 40):hit.end() + 40]
                if PAY_WORDS.search(around):
                    return True
        return False
    return any(written(v) for v in values)


def mark_salary_stated(job_id, estimate):
    """Store whether the job's salary figure is the advert's own."""
    conn = db.get_connection()
    row = conn.execute('SELECT description FROM jobs WHERE job_id = ?', (job_id,)).fetchone()
    conn.execute('UPDATE jobs SET salary_stated = ? WHERE job_id = ?',
                 (int(salary_stated(estimate, row[0] if row else '')), job_id))
    conn.commit()
    conn.close()


def fill_salary_stated():
    """Mark, for every job with a salary estimate, whether the advert states
    it (`salary_stated`). No model is asked. Returns how many are stated."""
    conn = db.get_connection()
    rows = conn.execute("SELECT job_id, estimated_salary, description FROM jobs "
                        "WHERE COALESCE(TRIM(estimated_salary), '') != ''").fetchall()
    stated = 0
    for job_id, estimate, description in rows:
        flag = salary_stated(estimate, description)
        stated += flag
        conn.execute('UPDATE jobs SET salary_stated = ? WHERE job_id = ?', (int(flag), job_id))
    conn.commit()
    conn.close()
    return f'{stated} of {len(rows)} salary figures come from the advert'


SALARY_FIGURES_PROMPT = """Each line below is a salary estimate for a job, written by a recruiter. For each,
give "annual": one number - the middle of the range, as an annual gross amount
converted to {currency} at current exchange rates (a day rate times 200 working
days; a monthly figure times 12; an hourly one times 1,600). Where a line gives
several figures, use the one in {currency}, else the annual one. null when it
states no amount. Answer as {{"figures": [{{"id": ..., "annual": ...}}, ...]}}, one per line.

{lines}
"""


def fill_salary_figures(statuses=None, batch=40, ask=None):
    """Store salary_annual for jobs scored before it was kept, from their
    salary estimate's text, so the board can sort them by pay. Many
    estimates per prompt: a short task. Returns how many were filled."""
    ask = ask or (lambda prompt: llm.chat_json(prompt, SALARY_FIGURES_SCHEMA, task='scoring'))
    conn = db.get_connection()
    where = "salary_annual IS NULL AND COALESCE(TRIM(estimated_salary), '') NOT IN ('', 'Unknown')"
    args = ()
    if statuses:
        where += f" AND status IN ({','.join('?' * len(statuses))})"
        args = tuple(statuses)
    rows = conn.execute(f'SELECT job_id, estimated_salary FROM jobs WHERE {where}', args).fetchall()
    conn.close()
    filled = 0
    for start in range(0, len(rows), batch):
        chunk = rows[start:start + batch]
        lines = '\n'.join(f'{job_id}: {" ".join(text.split())[:200]}' for job_id, text in chunk)
        answer = ask(SALARY_FIGURES_PROMPT.format(currency=salary_currency(), lines=lines)) or {}
        known = {job_id for job_id, _ in chunk}
        conn = db.get_connection()
        for item in answer.get('figures') or []:
            value = item.get('annual')
            if str(item.get('id')) in known and isinstance(value, (int, float)) and value > 0:
                conn.execute('UPDATE jobs SET salary_annual = ? WHERE job_id = ?', (value, str(item['id'])))
                filled += 1
        conn.commit()
        conn.close()
        print(f'[{min(start + batch, len(rows))}/{len(rows)}] salary figures filled: {filled}')
    return filled


if __name__ == '__main__':
    import sys
    if '--salary-figures' in sys.argv:
        # --all includes every job, Discarded too; by default the active columns.
        from dotenv import load_dotenv
        load_dotenv(override=True)
        db.init_db()
        print(fill_salary_figures(None if '--all' in sys.argv else ACTIVE_STATUSES + ('new',)))
        sys.exit()
    if '--salary-stated' in sys.argv:
        # Which salary figures are the advert's own (no "~" on the board).
        from dotenv import load_dotenv
        load_dotenv(override=True)
        db.init_db()
        print(fill_salary_stated())
        sys.exit()
    if '--deadlines' in sys.argv:
        # Closing dates for jobs scored before they were read; --all for every job.
        from dotenv import load_dotenv
        load_dotenv(override=True)
        db.init_db()
        print(fill_deadlines(None if '--all' in sys.argv else ACTIVE_STATUSES))
        sys.exit()
    if '--move-penalty' in sys.argv:
        from dotenv import load_dotenv
        load_dotenv(override=True)
        db.init_db()
        print(apply_move_penalty())
        sys.exit()
    if '--classify-tracks' in sys.argv:
        # --all includes Pending Eval and Rejected too.
        print(classify_tracks(('new', 'scored', 'rejected') + ACTIVE_STATUSES
                              if '--all' in sys.argv else ACTIVE_STATUSES))
    else:
        run_evaluation()
