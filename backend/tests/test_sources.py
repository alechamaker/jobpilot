"""Job source adapters, with recorded-shape API payloads."""
import pytest

from jobpilot.sources import ats, feeds, hn
from jobpilot.sources.ats import parse_ats_url

GH_JOBS = {"jobs": [{
    "id": 4011, "title": "Senior Backend Engineer", "absolute_url": "https://acme.com/careers?gh_jid=4011",
    "location": {"name": "New York, NY"}, "updated_at": "2026-12-01T10:00:00-05:00",
    "first_published": "2026-11-30T10:00:00-05:00",
    "content": "&lt;p&gt;Build &lt;b&gt;payments&lt;/b&gt; APIs. See &lt;a href=&quot;https://acme.com&quot;&gt;us&lt;/a&gt;&lt;/p&gt;",
}]}
LEVER_JOBS = [{
    "id": "11111111-2222-3333-4444-555555555555", "text": "Platform Engineer",
    "hostedUrl": "https://jobs.lever.co/zeta/11111111-2222-3333-4444-555555555555",
    "applyUrl": "https://jobs.lever.co/zeta/11111111-2222-3333-4444-555555555555/apply",
    "categories": {"location": "Remote - US", "team": "Infra"}, "workplaceType": "remote",
    "createdAt": 1764000000000, "descriptionPlain": "We run Kubernetes.",
    "lists": [{"text": "Requirements", "content": "<li>Go</li><li>Terraform</li>"}],
    "additionalPlain": "Benefits",
}]
ASHBY_JOBS = {"jobs": [{
    # Ashby's documented payload has no "id": it must come from jobUrl.
    "title": "Software Engineer, Data",
    "location": "Berlin", "isRemote": False, "isListed": True, "workplaceType": "OnSite",
    "publishedAt": "2026-12-02T00:00:00Z", "jobUrl": "https://jobs.ashbyhq.com/omega/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    "applyUrl": "https://jobs.ashbyhq.com/omega/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/application",
    "descriptionPlain": "Pipelines in Python",
}, {"id": "hidden", "title": "Unlisted", "isListed": False}]}


@pytest.mark.parametrize("url,expected", [
    ("https://boards.greenhouse.io/acme/jobs/4011", ("greenhouse", "acme", "4011")),
    ("https://job-boards.greenhouse.io/acme/jobs/4011?gh_src=x", ("greenhouse", "acme", "4011")),
    ("https://job-boards.greenhouse.io/acme", ("greenhouse", "acme", None)),
    ("https://boards.greenhouse.io/embed/job_app?for=acme&token=4011", ("greenhouse", "acme", "4011")),
    ("https://jobs.lever.co/zeta/11111111-2222-3333-4444-555555555555/apply",
     ("lever", "zeta", "11111111-2222-3333-4444-555555555555")),
    ("https://jobs.lever.co/zeta", ("lever", "zeta", None)),
    ("https://jobs.ashbyhq.com/omega/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee/application",
     ("ashby", "omega", "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee")),
])
def test_parse_ats_url(url, expected):
    ref = parse_ats_url(url)
    assert (ref.ats, ref.token, ref.job_id) == expected


@pytest.mark.parametrize("url", ["https://example.com/jobs/1", "not a url", "https://greenhouse.io/"])
def test_parse_ats_url_rejects(url):
    assert parse_ats_url(url) is None


def test_find_ats_refs_in_html():
    html = ('Apply <a href="https://jobs.lever.co/zeta/11111111-2222-3333-4444-555555555555">here</a> '
            'or https://boards.greenhouse.io/acme/jobs/9. Also https://jobs.lever.co/zeta again.')
    refs = ats.find_ats_refs(html)
    assert [(r.ats, r.token) for r in refs] == [("lever", "zeta"), ("greenhouse", "acme")]


def test_fetch_greenhouse(http):
    http.add(r"boards/acme/jobs\?content=true", json_body=GH_JOBS)
    http.add(r"boards/acme$", json_body={"name": "Acme"})
    company, jobs = ats.fetch_greenhouse("acme")
    assert company == "Acme"
    j = jobs[0]
    assert j.external_id == "acme:4011" and j.company_name == "Acme"
    assert j.apply_url == "https://job-boards.greenhouse.io/acme/jobs/4011"
    assert "payments" in j.description and "<b>" not in j.description
    assert j.ats_job_id == "4011" and j.posted_at.year == 2026


def test_fetch_lever(http):
    http.add(r"api.lever.co/v0/postings/zeta", json_body=LEVER_JOBS)
    _, jobs = ats.fetch_lever("zeta")
    j = jobs[0]
    assert j.remote is True and "Terraform" in j.description and j.location == "Remote - US"
    assert j.apply_url.endswith("/apply")


def test_fetch_ashby_skips_unlisted(http):
    http.add(r"posting-api/job-board/omega", json_body=ASHBY_JOBS)
    _, jobs = ats.fetch_ashby("omega")
    assert len(jobs) == 1 and jobs[0].remote is None and jobs[0].location == "Berlin"
    assert jobs[0].ats_job_id == "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"


def test_remotive_attaches_ats_link(http):
    http.add(r"remotive.com", json_body={"jobs": [{
        "id": 77, "url": "https://remotive.com/remote-jobs/x-77", "title": "Backend Engineer",
        "company_name": "Zeta", "candidate_required_location": "USA",
        "publication_date": "2026-12-10T00:00:00",
        "description": '<p>Apply at <a href="https://jobs.lever.co/zeta/11111111-2222-3333-4444-555555555555">Lever</a></p>'}]})
    jobs = feeds.fetch_remotive()
    assert jobs[0].remote is True and jobs[0].ats == "lever" and jobs[0].ats_token == "zeta"


def test_arbeitnow_paginates(http):
    page1 = {"data": [{"slug": "a", "company_name": "A", "title": "Dev", "description": "<p>x</p>",
                       "remote": True, "url": "https://arbeitnow.com/a", "location": "Berlin",
                       "created_at": 1765000000}], "links": {"next": "p2"}}
    page2 = {"data": [{"slug": "b", "company_name": "B", "title": "Dev 2", "description": "",
                       "remote": False, "url": "https://arbeitnow.com/b", "location": "Munich",
                       "created_at": 1765000000}], "links": {"next": None}}
    http.add(r"job-board-api\?page=1", json_body=page1)
    http.add(r"job-board-api\?page=2", json_body=page2)
    jobs = feeds.fetch_arbeitnow(pages=5)
    assert [j.external_id for j in jobs] == ["a", "b"]
    assert jobs[1].remote is None


def test_hn_extracts_roles_with_cheap_model(http, cheap):
    http.add(r"search_by_date", json_body={"hits": [
        {"objectID": "100", "title": "Ask HN: Who is hiring? (December 2026)", "created_at": "2026-12-01T00:00:00Z"}]})
    http.add(r"search\?", json_body={"hits": [
        {"objectID": "201", "parent_id": 100, "created_at": "2026-12-02T00:00:00Z",
         "comment_text": "Acme | Backend Engineer, SRE | NYC or REMOTE | https://acme.com"},
        {"objectID": "202", "parent_id": 201, "comment_text": "a reply"},
        {"objectID": "203", "parent_id": 100, "comment_text": "Seen before"},
    ]})
    cheap.on(r"Acme \|", {"is_job_post": True, "company": "Acme", "company_url": "https://acme.com",
                          "roles": [{"title": "Backend Engineer", "location": "NYC", "remote": True},
                                    {"title": "SRE", "location": "NYC", "remote": False}]})
    jobs = hn.fetch_hn(["backend"], cheap, skip_ids={"203"})
    assert [j.title for j in jobs] == ["Backend Engineer", "SRE"]
    assert jobs[0].external_id == "201#0" and jobs[0].raw["company_url"] == "https://acme.com"
    assert len(cheap.calls) == 1  # reply and already-known comment skipped


def test_hn_ignores_non_job_posts(cheap):
    cheap.on(r".", {"is_job_post": False, "company": "", "roles": []})
    assert hn.comment_to_postings({"objectID": "1", "comment_text": "Is anyone hiring?"}, cheap) == []


def test_hn_drops_links_the_model_invented(cheap):
    cheap.on(r".", {"is_job_post": True, "company": "Acme", "company_url": "https://acme-fake.io",
                    "roles": [{"title": "Backend Engineer", "apply_url": "https://acme.com/careers/backend-42"}]})
    hit = {"objectID": "5", "comment_text": "Acme | Backend Engineer | NYC<p>Email jobs@acme.com"}
    p = hn.comment_to_postings(hit, cheap)[0]
    assert p.apply_url is None and p.raw["company_url"] == ""
    assert p.raw["model_apply_url"] == "https://acme.com/careers/backend-42"  # kept for reference only


def test_hn_keeps_links_that_are_in_the_comment(cheap):
    cheap.on(r".", {"is_job_post": True, "company": "Acme", "company_url": "acme.com",
                    "roles": [{"title": "SRE", "apply_url": "acme.com/jobs/sre/"}]})
    hit = {"objectID": "6", "comment_text":
           'Acme | SRE | Remote<p>Apply: acme.com/jobs/sre <a href="https://www.acme.com">site</a>'}
    p = hn.comment_to_postings(hit, cheap)[0]
    assert p.apply_url == "https://acme.com/jobs/sre" and p.raw["company_url"] == "https://www.acme.com"


def test_hn_falls_back_to_the_only_apply_link(cheap):
    cheap.on(r".", {"is_job_post": True, "company": "Acme", "roles": [{"title": "SRE", "apply_url": ""}]})
    hit = {"objectID": "7", "comment_text": 'Acme | SRE<p><a href="https://acme.com">home</a> '
                                            '<a href="https://acme.com/careers">careers</a>'}
    assert hn.comment_to_postings(hit, cheap)[0].apply_url == "https://acme.com/careers"


def test_hn_single_ats_link_uses_the_real_form_page(cheap):
    cheap.on(r".", {"is_job_post": True, "company": "Zeta",
                    "roles": [{"title": "Platform Engineer", "apply_url": "https://zeta.com/jobs"}]})
    hit = {"objectID": "8", "comment_text": 'Zeta | Platform Engineer<p>https://zeta.com/jobs or '
           '<a href="https://jobs.lever.co/zeta/11111111-2222-3333-4444-555555555555">Lever</a>'}
    p = hn.comment_to_postings(hit, cheap)[0]
    assert p.ats == "lever"
    assert p.apply_url == "https://jobs.lever.co/zeta/11111111-2222-3333-4444-555555555555/apply"
