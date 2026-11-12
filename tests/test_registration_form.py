"""An application form that also creates the account (SuccessFactors-style) is
filled except its passwords; a plain sign-in page is still a wall."""

import asyncio

import pytest

import applier


def field(idx, type_='text', label=''):
    return {'idx': idx, 'type': type_, 'label': label}


SUCCESSFACTORS = [field(0, 'file', 'Resume / CV'), field(1, 'file', 'Cover Letter'),
                  field(2, 'email', 'Email Address'), field(3, 'email', 'Retype Email Address'),
                  field(4, 'password', 'Choose Password'), field(5, 'password', 'Retype Password'),
                  field(6, 'text', 'First Name'), field(7, 'text', 'Last Name'),
                  field(8, 'text', 'Primary Phone'), field(9, 'text', 'City')]
SIGN_IN = [field(0, 'email', 'Email'), field(1, 'password', 'Password'), field(2, 'checkbox', 'Remember me')]


def test_a_form_with_uploads_and_a_password_is_an_application_form():
    assert applier.registration_form(SUCCESSFACTORS)
    assert not applier.registration_form(SIGN_IN), 'a sign-in page is still a wall'
    assert not applier.registration_form([f for f in SUCCESSFACTORS if f['type'] != 'password']), \
        'no password: an ordinary form'


def test_a_password_field_is_never_filled_by_a_guessed_index():
    class NoTouch:
        def locator(self, selector):
            raise AssertionError(f'touched {selector}')
    shown = [f for f in SUCCESSFACTORS if f['type'] != 'password']
    filled, errors = asyncio.run(applier.apply_actions(
        NoTouch(), [{'action': 'fill', 'idx': 4, 'value': 'Secret1!'}], shown))
    assert (filled, errors) == (0, [])


def test_the_gate_says_the_password_is_the_candidates():
    class Page:
        async def evaluate(self, script):
            return []
    problems = asyncio.run(applier.preflight_problems(Page(), [], [applier.PASSWORD_LEFT]))
    assert problems == ['the account password is yours to choose']


def test_a_step_with_only_password_fields_does_not_crash(monkeypatch, tmp_path):
    class Page:
        url = 'https://careers.example.com/register'

        async def evaluate(self, script):
            return {'fields': [field(0, 'password', 'Choose password'), field(1, 'password', 'Retype password')],
                    'text': 'Create your account'}

    async def nothing(*a, **k):
        return None

    async def no_uploads(*a, **k):
        return [], []
    for name in ('dismiss_cookie_banner', 'find_control', 'try_advance_to_form'):
        monkeypatch.setattr(applier, name, nothing)
    monkeypatch.setattr(applier, 'advance_step', lambda *a, **k: asyncio.sleep(0, result=False))
    monkeypatch.setattr(applier, 'upload_documents', no_uploads)
    monkeypatch.setattr(applier, 'ask_model', lambda *a, **k: pytest.fail('nothing to map: no model call'))
    job = ('1', 'Role', 'Example', 'https://example.com', 'text')
    lines, reached, submitted = asyncio.run(applier.fill_wizard(
        Page(), None, {}, job, str(tmp_path / 'cv.pdf'), str(tmp_path / 'cl.pdf'), {}, str(tmp_path)))
    assert not submitted and any('filled 0 field' in line for line in lines)
