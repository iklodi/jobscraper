"""The scorer's hard location rules and its list of past applications."""
import pytest

import db
import evaluate
import scoring


@pytest.fixture
def rules(monkeypatch):
    monkeypatch.delenv('HOME_COUNTRY', raising=False)
    monkeypatch.setenv('ONSITE_REGIONS', 'VD,VS,FR')
    monkeypatch.setenv('HYBRID_COUNTRIES', 'Switzerland')


@pytest.mark.parametrize('facts, broken', [
    ({'work_arrangement': 'on-site', 'country': 'Switzerland', 'region': 'GE'}, True),
    ({'work_arrangement': 'on-site', 'country': 'Switzerland', 'region': 'VD'}, False),
    ({'work_arrangement': 'on-site', 'country': 'Switzerland', 'region': None}, True),
    ({'work_arrangement': 'hybrid', 'country': 'Switzerland', 'region': 'ZH'}, False),
    ({'work_arrangement': 'hybrid', 'country': 'Germany', 'region': None}, True),
    ({'work_arrangement': 'remote', 'country': 'United Kingdom', 'region': None}, False),
    ({'work_arrangement': 'unknown', 'country': None, 'region': None}, False),
    ({}, False),                                     # a model that sent no facts
])
def test_location_gate(rules, facts, broken):
    assert bool(evaluate.location_gate(facts)) is broken


def test_no_settings_no_rule(monkeypatch):
    monkeypatch.delenv('HOME_COUNTRY', raising=False)
    monkeypatch.delenv('ONSITE_REGIONS', raising=False)
    monkeypatch.delenv('HYBRID_COUNTRIES', raising=False)
    assert evaluate.location_gate({'work_arrangement': 'on-site', 'region': 'GE'}) is None


def test_a_broken_rule_caps_the_score_whatever_the_model_said(rules, monkeypatch):
    monkeypatch.setattr(evaluate, '_ask_evaluator', lambda *a, **k: {
        'score': 9, 'reasoning': 'Exceptional fit.', 'work_arrangement': 'on-site',
        'country': 'Switzerland', 'region': 'GE'})
    result = evaluate.evaluate_job(None, None, 'Role', 'Example AG', 'Geneva (On-site)', 'text',
                                   'cv', [], 'rules', False)
    assert result['score'] == 2
    assert result['reasoning'] == 'Exceptional fit.\n\nLocation mismatch: on-site in GE.'


def test_only_real_applications_at_the_same_company_are_listed(tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    db.init_db()
    for job_id, company, status in [('1', 'Example AG', 'applied'), ('2', 'Example AG', 'rejected'),
                                    ('3', 'Other AG', 'applied'), ('4', 'Example AG', 'to_apply')]:
        db.add_job(job_id, f'Role {job_id}', company, '', 'text', 'x')
        if status == 'rejected':
            db.update_job_status(job_id, 'applied')      # applied, then declined
        db.update_job_status(job_id, status)
    db.add_job('5', 'Role 5', 'Example AG', '', 'text', 'x')
    db.update_job_status('5', 'rejected')                # rejected by hand: never applied
    previous = evaluate.get_previous_applications()
    assert sorted(previous) == [('Example AG', 'Role 1'), ('Example AG', 'Role 2'), ('Other AG', 'Role 3')]
    assert evaluate.applications_at('Example AG', previous) == ['Example AG - Role 1', 'Example AG - Role 2']
    assert evaluate.applications_at('Unrelated SA', previous) == ['(none at this company)']


@pytest.fixture
def relocation(rules, monkeypatch):
    monkeypatch.setenv('RELOCATION_COUNTRIES', 'Germany,United Kingdom,United Arab Emirates')
    monkeypatch.setenv('RELOCATION_MIN_SALARY', '150000')
    monkeypatch.setenv('SALARY_CURRENCY', 'CHF')


@pytest.mark.parametrize('facts, broken', [
    # Abroad, in a country worth a move: the pay decides.
    ({'work_arrangement': 'on-site', 'country': 'Germany', 'salary_annual': 160000}, False),
    ({'work_arrangement': 'hybrid', 'country': 'United Kingdom', 'salary_annual': 150000}, False),
    ({'work_arrangement': 'on-site', 'country': 'Germany', 'salary_annual': 120000}, True),
    ({'work_arrangement': 'on-site', 'country': 'United Arab Emirates', 'salary_annual': None}, True),
    # Not on the list: no pay is enough.
    ({'work_arrangement': 'on-site', 'country': 'Singapore', 'salary_annual': 400000}, True),
    # The ordinary rules still apply at home.
    ({'work_arrangement': 'on-site', 'country': 'Switzerland', 'region': 'VD'}, False),
])
def test_a_move_abroad_needs_the_pay(relocation, facts, broken):
    assert bool(evaluate.location_gate(facts)) is broken


def test_the_reason_says_what_pay_was_needed(relocation):
    reason = evaluate.location_gate({'work_arrangement': 'on-site', 'country': 'Germany',
                                     'salary_annual': 120000})
    assert reason == 'Location mismatch: on-site in Germany, worth a move only from CHF 150,000 a year (estimated: CHF 120,000)'


@pytest.fixture
def penalties(relocation, monkeypatch):
    monkeypatch.setenv('HOME_COUNTRY', 'Switzerland')
    monkeypatch.setenv('RELOCATION_PENALTY', '1')
    monkeypatch.setenv('HOME_REGIONS', 'VD,VS,FR')
    monkeypatch.setenv('REGION_MOVE_PENALTY', '0')


@pytest.mark.parametrize('facts, points', [
    ({'work_arrangement': 'hybrid', 'country': 'United Kingdom'}, 1),
    ({'work_arrangement': 'on-site', 'country': 'United Arab Emirates'}, 1),
    ({'work_arrangement': 'unknown', 'country': 'Germany'}, 1),
    ({'work_arrangement': 'remote', 'country': 'United Kingdom'}, 0),     # no move
    ({'work_arrangement': 'hybrid', 'country': 'Switzerland', 'region': 'ZH'}, 0),
    ({'work_arrangement': 'on-site', 'country': 'Switzerland', 'region': 'VD'}, 0),
])
def test_a_move_abroad_costs_points(penalties, facts, points):
    assert evaluate.location_penalty(facts)[0] == points


def test_a_move_within_switzerland_can_cost_points_too(penalties, monkeypatch):
    monkeypatch.setenv('REGION_MOVE_PENALTY', '1')
    assert evaluate.location_penalty({'work_arrangement': 'hybrid', 'country': 'Switzerland',
                                      'region': 'ZH'})[0] == 1
    assert evaluate.location_penalty({'work_arrangement': 'hybrid', 'country': 'Switzerland',
                                      'region': 'VD'})[0] == 0


def test_the_penalty_comes_off_the_score_and_says_so(penalties, monkeypatch):
    monkeypatch.setattr(evaluate, '_ask_evaluator', lambda *a, **k: {
        'score': 9, 'reasoning': 'Strong fit.', 'work_arrangement': 'hybrid',
        'country': 'United Kingdom', 'salary_annual': 200000})
    monkeypatch.setattr(evaluate, 'get_tracks', lambda: [])
    result = evaluate.evaluate_job(None, None, 'Role', 'Example Ltd', 'London', 'text', 'cv', [], 'rules', False)
    assert result['score'] == 8
    assert result['reasoning'] == 'Strong fit.\n\nA move to United Kingdom: -1 (fit 9.00).'


def test_a_broken_rule_is_not_penalised_twice(penalties):
    result = evaluate.apply_location_rules({'score': 8, 'reasoning': '', 'work_arrangement': 'on-site',
                                            'country': 'Germany', 'salary_annual': 100000})
    assert result['score'] == 2


def test_jobs_already_scored_get_the_penalty_once(penalties, tmp_path, monkeypatch):
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    monkeypatch.setenv('MIN_PASS_SCORE', '7')
    db.init_db()
    for job_id, score in [('uk9', 9), ('uk7', 7), ('ch9', 9)]:
        db.add_job(job_id, 'Role', 'Example', '', 'text', 'x')
        db.update_job_score(job_id, score, 'Fit.')
    facts = {'uk9': ('hybrid', 'United Kingdom', None), 'uk7': ('on-site', 'United Kingdom', None),
             'ch9': ('hybrid', 'Switzerland', 'VD')}
    order = iter(['uk9', 'uk7', 'ch9'])
    ask = lambda prompt: dict(zip(('work_arrangement', 'country', 'region'), facts[next(order)]))
    assert evaluate.apply_move_penalty(ask=ask) == {'checked': 3, 'lowered': 2, 'dropped': 1}
    conn = db.get_connection()
    rows = dict((r[0], r[1:]) for r in conn.execute('SELECT job_id, score, status, country FROM jobs'))
    conn.close()
    assert rows == {'uk9': (8, 'to_apply', 'United Kingdom'), 'uk7': (6, 'scored', 'United Kingdom'),
                    'ch9': (9, 'to_apply', 'Switzerland')}
    # A second run finds nothing left to do.
    assert evaluate.apply_move_penalty(ask=lambda p: 1 / 0) == {'checked': 0, 'lowered': 0, 'dropped': 0}


@pytest.fixture
def germany(monkeypatch):
    """Another candidate's setup: based in Germany, on-site only in two states."""
    for name in ('HYBRID_COUNTRIES', 'RELOCATION_COUNTRIES', 'HOME_REGIONS'):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv('HOME_COUNTRY', 'Germany')
    monkeypatch.setenv('ONSITE_REGIONS', 'BE,BB')
    monkeypatch.setenv('REGION_TYPE', 'federal state, as its ISO code (BY, BE, HH, ...)')


@pytest.mark.parametrize('facts, broken', [
    ({'work_arrangement': 'on-site', 'country': 'Germany', 'region': 'BE'}, False),
    ({'work_arrangement': 'on-site', 'country': 'Germany', 'region': 'BY'}, True),
    ({'work_arrangement': 'on-site', 'country': 'Austria', 'region': None}, True),
    ({'work_arrangement': 'hybrid', 'country': 'Germany', 'region': 'BY'}, False),    # anywhere at home
    ({'work_arrangement': 'hybrid', 'country': 'Switzerland', 'region': 'ZH'}, True),
])
def test_the_home_country_is_a_setting(germany, facts, broken):
    assert bool(evaluate.location_gate(facts)) is broken


def test_without_regions_the_whole_home_country_is_fine(germany, monkeypatch):
    monkeypatch.delenv('ONSITE_REGIONS')
    assert evaluate.location_gate({'work_arrangement': 'on-site', 'country': 'Germany', 'region': 'BY'}) is None
    assert evaluate.location_gate({'work_arrangement': 'on-site', 'country': 'France', 'region': None})


def test_the_prompt_asks_for_the_region_in_the_home_countrys_terms(germany, monkeypatch):
    assert evaluate.region_fact() == ('- "region": for a job in Germany, its federal state, '
                                      'as its ISO code (BY, BE, HH, ...); else null.')
    monkeypatch.delenv('HOME_COUNTRY')
    monkeypatch.delenv('REGION_TYPE')
    assert evaluate.region_fact().startswith('- "region": for any job, its first-level region')


def test_a_move_abroad_from_germany_costs_points(germany, monkeypatch):
    monkeypatch.setenv('RELOCATION_PENALTY', '1')
    assert evaluate.location_penalty({'work_arrangement': 'hybrid', 'country': 'Switzerland'})[0] == 1
    assert evaluate.location_penalty({'work_arrangement': 'hybrid', 'country': 'Germany', 'region': 'BY'})[0] == 0


def test_the_pay_bar_is_in_any_currency(relocation, monkeypatch):
    monkeypatch.setenv('SALARY_CURRENCY', 'eur')
    monkeypatch.setenv('RELOCATION_MIN_SALARY', '90000')
    assert evaluate.location_gate({'work_arrangement': 'on-site', 'country': 'Germany',
                                   'salary_annual': 95000}) is None
    assert evaluate.location_gate({'work_arrangement': 'on-site', 'country': 'Germany', 'salary_annual': 80000}) == \
        'Location mismatch: on-site in Germany, worth a move only from EUR 90,000 a year (estimated: EUR 80,000)'


def test_the_prompt_asks_for_pay_in_the_configured_currency(monkeypatch):
    monkeypatch.setenv('SALARY_CURRENCY', 'GBP')
    assert '{salary_currency}' in evaluate.load_prompt('eval_prompt.txt')
    assert evaluate.salary_currency() == 'GBP'
    monkeypatch.delenv('SALARY_CURRENCY')
    assert evaluate.salary_currency() == 'EUR'


def test_the_prompts_example_answer_uses_the_candidates_own_settings(monkeypatch):
    monkeypatch.setenv('HOME_COUNTRY', 'Germany')
    monkeypatch.setenv('HOME_REGIONS', 'BE,BB')
    monkeypatch.setenv('SALARY_CURRENCY', 'EUR')
    facts = evaluate.prompt_example_facts()
    assert facts == {'{example_country}': '"Germany"', '{example_region}': '"BE"',
                     '{salary_currency}': 'EUR', '{other_currency}': 'USD'}
    monkeypatch.delenv('HOME_COUNTRY')
    assert evaluate.prompt_example_facts()['{example_country}'] == 'null'
    template = evaluate.load_prompt('eval_prompt.txt')
    for placeholder in facts:
        assert placeholder in template


def test_applications_at_a_company_the_advert_names_are_listed():
    """A board posts under its own name and the copy may be in another
    language: the application at the employer the advert names still counts."""
    previous = [('Example SA', 'Enterprise Architect (M/F)'), ('Other AG', 'Architect')]
    advert = "Nous recherchons un Architecte d'entreprise pour Example SA à Lausanne."
    assert evaluate.applications_at('Jobup', previous, advert) == ['Example SA - Enterprise Architect (M/F)']
    assert evaluate.applications_at('Jobup', previous, 'Un poste à Lausanne.') == ['(none at this company)']


def test_nationals_only_adverts_score_1():
    marked = [('Vice President Enterprise Architect (UAEN)', ''), ('Head of IT - UAE National', ''),
              ('Architect - Emirati', ''), ('Saudi National - Data Lead', ''),
              ('Enterprise Architect', 'This role is open to UAE Nationals only.'),
              ('Enterprise Architect', 'Restricted to Emiratis.')]
    assert all(evaluate.nationals_only(t, d) for t, d in marked)
    ordinary = [('UAE Enterprise Architect', 'Support Emiratisation and work with Emirati colleagues.'),
                ('Enterprise Architect', 'Our Saudi national transformation strategy.')]
    assert not any(evaluate.nationals_only(t, d) for t, d in ordinary)
    result = evaluate.rule_out({'score': 8.2, 'reasoning': 'Strong fit.'}, evaluate.NATIONALS_ONLY_REASON)
    assert result['score'] == 1.0 and result['reasoning'] == 'Strong fit.\n\nNationals only.'


def test_a_fully_location_is_a_fully_remote_job(monkeypatch):
    """"Fully Remote" arrives as the village of Fully; it is scored as remote."""
    import db
    for place in ('Fully', 'Fully (Remote)', 'Fully, Valais, Switzerland (Remote)', 'fully remote'):
        assert db.clean_location(place) == 'Fully remote'
    assert db.clean_location('Fullinsdorf, Switzerland') == 'Fullinsdorf, Switzerland'
    seen = {}

    def ask(groq, gemini, title, company, location, *rest):
        seen['location'] = location
        return {'factors': dict.fromkeys(scoring.FACTORS, 80), 'rule_reason': None, 'reasoning': 'Fit.',
                'work_arrangement': 'on-site', 'country': 'Switzerland', 'region': 'Valais'}
    monkeypatch.setattr(evaluate, '_ask_evaluator', ask)
    monkeypatch.setattr(evaluate, 'get_tracks', lambda: [])
    monkeypatch.setenv('HOME_COUNTRY', 'Switzerland')
    monkeypatch.setenv('ONSITE_REGIONS', 'Vaud')
    result = evaluate.evaluate_job(None, None, 'Architect', 'Example AG', 'Fully, Valais, Switzerland (Remote)',
                                   'text', 'cv', [], '', False)
    assert seen['location'].startswith('Fully remote') and 'Valais' not in seen['location']
    assert result['work_arrangement'] == 'remote' and result['region'] is None
    assert 'Location mismatch' not in result['reasoning'] and result['factors']['location'] == 80


def test_a_recruiters_end_client_guess_is_kept_only_for_recruiters(tmp_path, monkeypatch):
    import db
    assert evaluate.likely_clients({'is_recruiter': True, 'likely_clients': ' Example Energy  or Example Power\n(utility) '}) \
        == 'Example Energy or Example Power (utility)'
    assert evaluate.likely_clients({'is_recruiter': False, 'likely_clients': 'Example Energy'}) is None
    assert evaluate.likely_clients({'is_recruiter': True, 'likely_clients': 'Unknown'}) is None
    assert evaluate.likely_clients({'is_recruiter': True}) is None
    assert 'likely_clients' in evaluate.EVAL_SCHEMA['properties']
    assert '"likely_clients"' in evaluate.load_prompt('eval_prompt.txt')
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    db.init_db()
    db.add_job('1', 'Architect', 'Example Staffing', '', 'text', 'x')
    db.set_likely_clients('1', 'Example Energy (utility)')
    conn = db.get_connection()
    assert conn.execute("SELECT likely_clients FROM jobs WHERE job_id = '1'").fetchone()[0] == 'Example Energy (utility)'
    conn.close()
    db.set_likely_clients('1', None)
    conn = db.get_connection()
    assert conn.execute("SELECT likely_clients FROM jobs WHERE job_id = '1'").fetchone()[0] is None
    conn.close()


def test_a_closing_date_is_checked_and_given_its_year():
    assert evaluate.deadline('2026-12-16', '2026-12-01 03:00:00') == '2026-12-16'
    assert evaluate.deadline('0000-12-16', '2026-12-01') == '2026-12-16', 'no year: the next such day'
    assert evaluate.deadline('0000-01-15', '2026-12-01') == '2027-01-15'
    assert evaluate.deadline('2026-11-20', '2026-12-01') == '2026-11-20', 'already passed when added'
    for bad in (None, '', 'soon', '2026-02-31', '2019-05-01', '2031-01-01'):
        assert evaluate.deadline(bad, '2026-12-01') is None
    assert 'application_deadline' in evaluate.EVAL_SCHEMA['properties']
    assert '"application_deadline"' in evaluate.load_prompt('eval_prompt.txt')


def test_deadlines_are_filled_for_adverts_that_announce_one(tmp_path, monkeypatch):
    import db
    monkeypatch.setattr(db, 'DB_FILE', str(tmp_path / 'jobs.db'))
    db.init_db()
    db.add_job('1', 'Architect', 'Example AG', '', 'Great role. ' * 30 + 'Délai de candidature : 13.12.2026.', 'x')
    db.add_job('2', 'Manager', 'Example SA', '', 'You plan projects and meet their goals.', 'y')
    db.add_job('3', 'Lead', 'Example Ltd', '', 'Apply by 16 December.', 'z')
    conn = db.get_connection()
    conn.execute("UPDATE jobs SET status = 'approved', created_at = '2026-12-01 03:00:00'")
    conn.commit()
    conn.close()
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return {'deadlines': [{'id': '1', 'date': '2026-12-13'}, {'id': '3', 'date': '0000-12-16'},
                              {'id': '2', 'date': '2026-12-20'}, {'id': '9', 'date': '2026-12-20'}]}
    assert evaluate.fill_deadlines(('approved',), ask=ask) == 2
    assert len(asked) == 1 and 'id: 2' not in asked[0], 'only adverts with deadline wording are asked about'
    conn = db.get_connection()
    assert dict(conn.execute('SELECT job_id, deadline FROM jobs')) == {'1': '2026-12-13', '2': None, '3': '2026-12-16'}
    conn.close()
    assert evaluate.fill_deadlines(('approved',), ask=ask) == 0 and len(asked) == 1


def test_salary_stated_only_when_the_advert_writes_the_figure():
    import evaluate
    stated = evaluate.salary_stated
    assert stated('130k-170k CHF', "Salary: CHF 130'000 - 170'000 per year")
    assert stated('130k-170k CHF', 'We offer 130k to 170k CHF.')
    assert not stated('45k-65k AED/month', 'A combined workforce of nearly 45,000 individuals.')
    assert stated('CHF 950-1,150/day', 'Day rate CHF 950 - 1150, 12 months')
    assert stated('60k-80k GBP (about 70k-90k CHF)', 'Pay: £60,000 to £80,000')
    assert stated('115.5k CHF', 'Jahreslohn 115 500 Franken')
    # An estimate: its figures are nowhere in the advert, or only by chance.
    assert not stated('130k-160k CHF', 'A senior role in Zurich, 100% workload.')
    assert not stated('100k-120k CHF', 'Workload 100%, team of 120 people, 100 clients.')
    # One end of a range is enough.
    assert stated('130k-170k CHF', 'Up to 170k CHF for the right person.')
    assert stated('700-900 EUR/day', 'Day rate up to EUR 900')
    assert not stated('700-900 EUR/day', 'A firm of 900 people in 12 countries.')
    assert not stated('Unknown', 'Salary 100k') and not stated('130k CHF', '')
