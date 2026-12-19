"""Watched listing pages: link detection, paging, search and robots.txt. No network."""
import types

import listing_pages as lp


def test_the_watch_list_takes_company_and_all():
    import tempfile, os
    with tempfile.NamedTemporaryFile('w', suffix='.txt', delete=False) as f:
        f.write('# comment\n\nhttps://careers.example.com/jobs/switzerland\n'
                'https://jobs.example.org/search?loc=Geneva | Example Org\n'
                'https://careers.example.net/openings | Example Net | all\nnot a url\n')
    try:
        assert lp.load_watch_list(f.name) == [
            {'url': 'https://careers.example.com/jobs/switzerland', 'company': '', 'all': False},
            {'url': 'https://jobs.example.org/search?loc=Geneva', 'company': 'Example Org', 'all': False},
            {'url': 'https://careers.example.net/openings', 'company': 'Example Net', 'all': True}]
    finally:
        os.unlink(f.name)


LISTING = 'https://careers.example.com/en/jobs/switzerland'
ANCHORS = [
    {'href': '/en/jobs/spain', 'text': 'Jobs in Spain'},                       # the listing's other filters
    {'href': '/en/jobs/business-analyst', 'text': 'Business Analyst Jobs'},
    {'href': '/en/jobs/project-manager', 'text': 'Project Manager Jobs'},
    {'href': '/en/vacancy/solution-architect-blt0b07owz6x8srahcs_en', 'text': 'Solution Architect'},
    {'href': '/en/vacancy/business-analyst-blt6ivq7w8am1pmi2kq_en', 'text': 'Business Analyst'},
    {'href': '/en/vacancy/data-engineer-blt028bebd56c2a5621_en', 'text': 'Data Engineer'},
    {'href': '/about', 'text': 'About us'},
    {'href': '/privacy', 'text': 'Privacy'},
]


def test_postings_are_told_from_the_listings_own_filters():
    jobs = lp.job_links(LISTING, ANCHORS)
    assert [j['title'] for j in jobs] == ['Solution Architect', 'Business Analyst', 'Data Engineer']
    assert jobs[0]['url'] == 'https://careers.example.com/en/vacancy/solution-architect-blt0b07owz6x8srahcs_en'


def test_successfactors_shaped_links_group_together():
    anchors = [{'href': f'/job/Geneva-Role-{n}/{1000 + n}/', 'text': f'Role {n}'} for n in range(3)]
    assert len(lp.job_links('https://jobs.example.ch/search/?q=', anchors)) == 3


def test_jobs_drawn_by_scripts_come_from_the_embedded_data():
    import json
    blob = json.dumps({'props': {'jobs': [
        {'name': 'AI Architect', 'seo': {'url': '/en/vacancy/ai-architect-blt111aaa222bbb_en'}},
        {'name': 'Business Analyst', 'seo': {'url': '/en/vacancy/business-analyst-blt333ccc444ddd_en'}}]}})
    links = lp.embedded_links([blob])
    assert {'href': '/en/vacancy/ai-architect-blt111aaa222bbb_en', 'text': 'AI Architect'} in links
    assert len(lp.job_links(LISTING, links)) == 2


def test_the_next_page_is_found_by_link_label_or_number():
    assert lp.next_page(LISTING, [], rel_next='?page=2') == LISTING + '?page=2'
    assert lp.next_page(LISTING, [{'href': '/en/jobs/switzerland?offset=20', 'text': 'Suivant'}]) \
        == 'https://careers.example.com/en/jobs/switzerland?offset=20'
    assert lp.next_page(LISTING + '?page=3', []) == LISTING + '?page=4'
    assert lp.next_page('https://x.example.com/s?startrow=25', [], found=25) == 'https://x.example.com/s?startrow=50'
    assert lp.next_page(LISTING, [{'href': '/about', 'text': 'About'}]) is None


def test_page_one_is_the_plain_listing():
    assert lp.first_page(LISTING + '?page=1') == LISTING
    assert lp.first_page(LISTING + '?page=1&loc=CH') == LISTING + '?loc=CH'
    assert lp.first_page(LISTING + '?page=2') == LISTING + '?page=2'


def test_a_search_box_becomes_a_search_address():
    forms = [{'method': 'get', 'action': '/search', 'fields': ['q', 'loc'], 'text_fields': ['q']}]
    assert lp.search_url(LISTING, forms) == 'https://careers.example.com/search?q={keyword}'
    assert lp.search_url('https://x.example.com/jobs?query=&loc=CH', []) == 'https://x.example.com/jobs?query={keyword}&loc=CH'
    assert lp.search_url(LISTING, [{'method': 'post', 'action': '/s', 'fields': ['q'], 'text_fields': ['q']}]) is None


def robots(text, status=200):
    return lp.Robots(get=lambda url: types.SimpleNamespace(status_code=status, text=text))


def test_robots_txt_is_obeyed():
    r = robots('User-agent: *\nDisallow: /*?page*\nDisallow: /api\n')
    assert r.allowed(LISTING)
    assert not r.allowed(LISTING + '?page=2')
    assert not r.allowed('https://careers.example.com/api/jobs?from=10')
    assert robots('', status=404).allowed(LISTING + '?page=2'), 'no robots.txt: everything open'
    assert not robots('', status=503).allowed(LISTING), 'unreadable robots.txt: nothing'


def test_the_company_comes_from_the_site_when_not_given():
    entry = {'url': 'https://careers.example.com/x'}
    assert lp.company_for(entry, 'Switzerland - Example Jobs') == 'Example'
    assert lp.company_for(entry, "Offres d'emploi pour Etat de Exemple") == 'Etat de Exemple'
    assert lp.company_for(entry, 'Example | Careers') == 'Example'
    assert lp.company_for({'url': 'https://careers.example.com/x', 'company': 'Given'}, 'Other') == 'Given'


def test_only_the_sites_own_refusals_count():
    import listing_pages
    same = listing_pages._same_site
    assert same('https://api.example.org/jobs?page=2', 'https://www.example.org/jobs')
    assert not same('https://ads.example.net/pagead/ads?x=1', 'https://www.example.org/jobs')
