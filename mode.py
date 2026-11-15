"""Full mode or safe mode, and the one door to the logged-in LinkedIn session.

JOBSCRAPER_MODE=safe  never automates the candidate's LinkedIn account. New
                      jobs come from job-alert emails and the other sources,
                      descriptions from public job pages. .env.example starts
                      here. See DISCLAIMER.md and issue #20.
JOBSCRAPER_MODE=full  (when unset) also runs the searches on LinkedIn and
                      starts applications there, through a browser signed in
                      to that account.

Every use of the persistent profile goes through open_linkedin_session(), and
in safe mode that raises. A code path that forgets to check the mode therefore
fails loudly instead of quietly using the account.
"""

import os
import re
import urllib.parse

MODES = ('full', 'safe')
PROFILE_DIR = './chrome_profile'
# The applier's browser in safe mode: a profile of its own that has never been
# signed in to LinkedIn. It keeps employers' logins and cookie choices between
# runs, which chrome_profile used to do for both.
EMPLOYER_PROFILE_DIR = './employer_profile'
LINKEDIN_URL = re.compile(r'^https?://([^/?#]*\.)?linkedin\.com([/?#:]|$)', re.I)


class SafeModeViolation(RuntimeError):
    """Something tried to use the logged-in LinkedIn session in safe mode."""


def current_mode():
    """'full' or 'safe', read live so a change to .env needs no restart.

    An unrecognised value means safe, not full: a typo in a setting whose job
    is protecting the account must not quietly switch the protection off.
    """
    raw = os.environ.get('JOBSCRAPER_MODE', 'full').strip().lower()
    if raw in MODES:
        return raw
    print(f"JOBSCRAPER_MODE={raw!r} is not one of {', '.join(MODES)}; treating it as 'safe'.")
    return 'safe'


def safe_mode():
    return current_mode() == 'safe'


def is_linkedin(url):
    host = urllib.parse.urlparse(url or '').netloc.lower().split(':')[0]
    return host == 'linkedin.com' or host.endswith('.linkedin.com')


async def open_linkedin_session(playwright, **options):
    """Launch Chromium on the candidate's logged-in LinkedIn profile.

    The only place in the codebase that may do so. Raises SafeModeViolation
    in safe mode.
    """
    if safe_mode():
        raise SafeModeViolation(
            'Safe mode is on (JOBSCRAPER_MODE=safe): the logged-in LinkedIn session is '
            'never automated. Set JOBSCRAPER_MODE=full to use this feature, accepting '
            'the risk to the account described in DISCLAIMER.md.')
    os.makedirs(PROFILE_DIR, exist_ok=True)
    return await playwright.chromium.launch_persistent_context(
        user_data_dir=PROFILE_DIR, **options)


async def open_employer_session(playwright, **options):
    """Launch Chromium for employers' application forms, in safe mode.

    Uses its own profile, never chrome_profile, and aborts every request to
    linkedin.com: an employer page's "Apply with LinkedIn" button, a redirect
    through LinkedIn, even LinkedIn's tracking pixel. Whatever the applier
    clicks, nothing reaches LinkedIn from here.
    """
    os.makedirs(EMPLOYER_PROFILE_DIR, exist_ok=True)
    context = await playwright.chromium.launch_persistent_context(
        user_data_dir=EMPLOYER_PROFILE_DIR, **options)
    await context.route(LINKEDIN_URL, lambda route: route.abort())
    return context
