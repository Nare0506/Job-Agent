import json

import pytest

import sites


@pytest.mark.parametrize("url,site,expected", [
    ("https://www.indeed.com/viewjob?jk=1", "", "indeed"),
    ("https://uk.indeed.com/viewjob?jk=1", "", "indeed"),
    ("https://www.linkedin.com/jobs/view/1", "", "linkedin"),
    ("https://anything", "LinkedIn", "linkedin"),
    ("https://boards.greenhouse.io/acme/jobs/1", "", ""),
    ("not a url", "", ""),
    ("http://[bad", "", ""),
])
def test_site_key(url, site, expected):
    assert sites.site_key(url, site) == expected


def test_site_name():
    assert sites.site_name("ziprecruiter") == "ZipRecruiter"
    assert sites.site_name("") == "Unknown site"
    assert sites.site_name("craigslist") == "Craigslist"


def test_describe_job_applied_on_the_board_needs_login():
    info = sites.describe("https://www.indeed.com/viewjob?jk=1", "https://www.indeed.com/viewjob?jk=1", "indeed")
    assert info["apply_where"] == "Indeed"
    assert info["needs_login"] is True
    assert info["logged_in"] == "unknown"


def test_describe_job_applied_on_company_site_needs_no_login():
    info = sites.describe("https://www.indeed.com/viewjob?jk=1", "https://jobs.acme.com/apply/1", "indeed")
    assert info["apply_where"] == "jobs.acme.com"
    assert info["needs_login"] is False


def test_describe_uses_last_sync_login_state(sandbox):
    (sandbox / "portal_sync_state.json").write_text(json.dumps({
        "linkedin": {"result": "login_required"}, "indeed": {"result": "applied_jobs"}}))
    li = sites.describe("https://www.linkedin.com/jobs/view/1", "", "linkedin")
    assert li["logged_in"] == "no" and "NOT logged in" in li["hint"]
    assert sites.describe("https://www.indeed.com/x", "", "indeed")["logged_in"] == "yes"


def test_describe_old_rows_without_apply_url():
    info = sites.describe("https://www.indeed.com/x", None, "")
    assert info["apply_where"] == "not recorded"
    assert info["needs_login"] is None


@pytest.mark.parametrize("url,apply_url,board", [
    ("https://www.linkedin.com/jobs/view/1", "https://www.linkedin.com/jobs/view/1", "LinkedIn"),
    ("https://www.indeed.com/viewjob?jk=1", "", "Indeed"),
    ("https://www.linkedin.com/jobs/view/1", "https://smartapply.indeed.com/x", "Indeed"),
    ("https://www.indeed.com/viewjob?jk=1", "https://www.monster.com/job-openings/x", "Monster"),
    ("https://www.indeed.com/viewjob?jk=1", "https://jobs.acme.com/apply?source=linkedin.com", ""),
    ("https://www.dice.com/job-detail/1", "https://www.dice.com/job-detail/1", ""),
])
def test_apply_yourself(url, apply_url, board):
    assert sites.apply_yourself(url, apply_url) == board


def test_sites_that_often_stop_the_agent():
    assert sites.often_stops_the_agent("https://acme.wd5.myworkdayjobs.com/x") and sites.often_stops_the_agent("https://jobs.lever.co/acme/1")
    assert not sites.often_stops_the_agent("https://boards.greenhouse.io/acme/1") and not sites.often_stops_the_agent("https://notlever.co/1")
