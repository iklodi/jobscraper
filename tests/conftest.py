import os
import sys

# Tests import the project's modules from the repository root.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest


@pytest.fixture(autouse=True)
def _no_background_state_between_tests():
    """The dashboard remembers jobs being written or applied to in memory; a
    test that stubs the background work never clears them, so the next test
    would see those jobs as busy."""
    yield
    app = sys.modules.get('app')
    if app is not None and hasattr(app, 'WRITING'):
        app.WRITING.clear()
    applier = sys.modules.get('applier')
    if applier is not None and hasattr(applier, 'APPLYING'):
        applier.APPLYING.clear()
        getattr(applier, 'WAITING_LOGIN', {}).clear()


@pytest.fixture(autouse=True)
def _no_real_mailbox(monkeypatch):
    """No test reaches a real mailbox. The modules load .env, so the
    candidate's own IMAP settings and folders are in the environment; a test
    that stubs one reader as configured would otherwise let the others read
    real mail. Tests hand the readers a fake `imap_factory` instead."""
    import imaplib

    def refuse(*args, **kwargs):
        raise AssertionError('a test tried to open a real IMAP connection')
    monkeypatch.setattr(imaplib, 'IMAP4_SSL', refuse)
    monkeypatch.setattr(imaplib, 'IMAP4', refuse)
    for name in ('DECLINE_FOLDER', 'EMPLOYER_ALERT_FOLDER'):
        monkeypatch.delenv(name, raising=False)
    # Nor the candidate's watched listing pages: no test reads real sites.
    monkeypatch.setenv('LISTING_PAGES_FILE', os.devnull)
    # Nor Job-Room's search service.
    monkeypatch.delenv('JOBROOM_ENABLED', raising=False)
    # Nor the search optimiser, which would ask a model for new terms.
    monkeypatch.delenv('SEARCH_OPTIMIZER', raising=False)


@pytest.fixture(autouse=True)
def _default_pass_mark(monkeypatch):
    """The candidate's own pass mark (.env) must not decide a test: each runs
    with the default unless it sets its own."""
    monkeypatch.setenv('MIN_PASS_SCORE', '7')
