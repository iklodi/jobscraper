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
    """No test switches on a service from the candidate's .env."""
    # Nor the search optimiser, which would ask a model for new terms.
    monkeypatch.delenv('SEARCH_OPTIMIZER', raising=False)
