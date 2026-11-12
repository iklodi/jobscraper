"""A letter in another language gets its greeting and closing in that language too."""
from generator import localise_letter_formulas, sanitize_generated_texts

BODY = "Dear Oliver,\n\nJe souhaite postuler au poste.\n\nSincerely,\nJane Doe"


def test_french_letter_translates_greeting_and_closing():
    out = localise_letter_formulas(BODY, 'French', 'switzerland')
    lines = out.split('\n')
    assert lines[0] == 'Madame, Monsieur,', 'a stranger is never greeted by first name in French'
    assert 'Meilleures salutations,' in lines
    assert 'Sincerely,' not in out and lines[-1] == 'Jane Doe'


def test_german_generic_addressee():
    out = localise_letter_formulas("Dear Hiring Team,\n\nText.\n\nBest regards,\nJane Doe", 'German', 'switzerland')
    assert out.startswith('Sehr geehrte Damen und Herren,')
    assert 'Freundliche Grüsse,' in out


def test_each_country_its_own_usage():
    letter = "Dear Hiring Team,\n\nText.\n\nBest regards,\nJane Doe"
    assert 'Mit freundlichen Grüßen' in localise_letter_formulas(letter, 'German', 'germany')
    assert 'Cordialement,' in localise_letter_formulas(letter, 'French', 'france')
    assert 'Cordialement,' in localise_letter_formulas(letter, 'French')         # country unknown
    assert 'Met vriendelijke groet,' in localise_letter_formulas(letter, 'Dutch', 'netherlands')


def test_the_letter_follows_the_office_it_is_addressed_to(monkeypatch):
    monkeypatch.setenv('HOME_COUNTRY', 'Switzerland')
    letter = "Dear Hiring Team,\n\nText.\n\nBest regards,\nJane Doe"
    texts = {'cover_letter_body': letter, 'display_company': 'X', 'company_hq': 'Berlin, Germany'}
    sanitize_generated_texts(texts, 'X', 'Berlin', 'German', 'German')
    assert 'Mit freundlichen Grüßen' in texts['cover_letter_body']
    texts = {'cover_letter_body': letter, 'display_company': 'X', 'company_hq': 'Bern'}
    sanitize_generated_texts(texts, 'X', 'Bern', 'German', 'German')      # unknown: home usage
    assert 'Freundliche Grüsse,' in texts['cover_letter_body']


def test_english_letter_untouched():
    assert localise_letter_formulas(BODY, 'English') == BODY
    assert localise_letter_formulas(BODY, None) == BODY


def test_target_language_formulas_kept():
    body = "Madame,\n\nTexte.\n\nCordialement,\nJane Doe"
    assert localise_letter_formulas(body, 'French') == body
    body = "Sehr geehrte Frau Muster,\n\nText.\n\nFreundliche Grüsse,\nJane Doe"
    assert localise_letter_formulas(body, 'German', 'switzerland') == body


def test_a_stranger_is_not_greeted_familiarly():
    for greeting, language, expected in (
            ('Chère Lauraine,', 'French', 'Madame, Monsieur,'),
            ('Cher Monsieur Muster,', 'French', 'Madame, Monsieur,'),
            ('Bonjour Lauraine,', 'French', 'Madame, Monsieur,'),
            ('Monsieur,', 'French', 'Monsieur,'),
            ('Bonjour Madame Muster', 'French', 'Bonjour Madame Muster,'),
            ('Liebe Lauraine Muster,', 'German', 'Guten Tag Lauraine Muster,'),
            ('Lieber Max,', 'German', 'Sehr geehrte Damen und Herren,'),
            ('Cara Laura,', 'Italian', 'Gentili Signore e Signori,')):
        body = f"{greeting}\n\nTexte de la lettre.\n\nCordialement,\nJane Doe"
        assert localise_letter_formulas(body, language).split('\n')[0] == expected, greeting
    # A letter without a greeting keeps its first paragraph.
    body = "Fort d'une expérience de vingt ans, je postule.\n\nCordialement,\nJane Doe"
    assert localise_letter_formulas(body, 'French') == body


def test_the_prompt_states_the_rule():
    import locales
    assert 'Madame, Monsieur' in locales.greeting_note('French')
    assert 'Liebe' in locales.greeting_note('German')
    assert locales.greeting_note('English') == ''


def test_sanitize_applies_it():
    texts = {'cover_letter_body': BODY, 'display_company': 'Example AG', 'company_hq': 'Bern, Switzerland'}
    sanitize_generated_texts(texts, 'Example AG', 'Bern', 'French')
    assert texts['cover_letter_body'].startswith('Madame, Monsieur,')


ENGLISH_ON_FRENCH_AD = ("Dear Oliver,\n\nI am writing to apply for the role of product manager with your team. "
                        "My experience in enterprise architecture and the work I have done with clients "
                        "is a good match for the position, and I would welcome the chance to discuss it.\n\n"
                        "Sincerely,\nJane Doe")


def test_english_letter_asked_for_on_a_french_advert_stays_english():
    texts = {'cover_letter_body': ENGLISH_ON_FRENCH_AD, 'display_company': 'Example AG', 'company_hq': 'Bern'}
    sanitize_generated_texts(texts, 'Example AG', 'Bern', 'French')
    assert texts['cover_letter_body'] == ENGLISH_ON_FRENCH_AD


def test_french_letter_detected(monkeypatch):
    monkeypatch.setenv('HOME_COUNTRY', 'Switzerland')
    from generator import letter_language
    body = ("Dear Oliver,\n\nJe souhaite postuler au poste de chef de produit. Mon parcours combine une expertise "
            "technique et une vision stratégique, et je suis convaincu que mes compétences sont un atout pour votre "
            "équipe dans le cadre de vos projets.\n\nSincerely,\nJane Doe")
    assert letter_language(body) == 'French'
    texts = {'cover_letter_body': body, 'display_company': 'Example AG', 'company_hq': 'Bern'}
    sanitize_generated_texts(texts, 'Example AG', 'Bern', 'English')
    assert texts['cover_letter_body'].startswith('Madame, Monsieur,')
    assert 'Meilleures salutations,' in texts['cover_letter_body']


def test_the_letter_names_the_company_without_its_legal_form():
    from generator import without_legal_form
    for name, short in (('Example Group Services AG', 'Example Group Services'), ('Example S.A.', 'Example'),
                        ('Example GmbH & Co. KG', 'Example'), ('Example Services, Inc.', 'Example Services'),
                        ('Example Sàrl', 'Example'), ('Banque Example Vaudoise', 'Banque Example Vaudoise'),
                        ('SA', 'SA')):
        assert without_legal_form(name) == short, name
    texts = {'cover_letter_body': 'Madame, Monsieur,\n\nJe postule chez Example AG.\n\nCordialement,\nJane Doe',
             'display_company': 'Example AG', 'company_hq': 'Bern, Switzerland'}
    sanitize_generated_texts(texts, 'Example AG', 'Bern', 'French', 'French')
    assert texts['display_company'] == 'Example', 'the header reads "Example Hiring Team"'
    assert 'chez Example.' in texts['cover_letter_body'] and 'Example AG' not in texts['cover_letter_body']
