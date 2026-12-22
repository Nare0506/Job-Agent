import csv

import pandas as pd
import pytest

import scraper
from conftest import make_job
from scraper import Job, _clean, _row_to_job, fetch_jobs, job_identity, load_processed

SEARCH = {"search_terms": ["DevOps Engineer"], "locations": ["United States"], "sites": ["indeed", "linkedin"],
          "results_per_search": 5, "hours_old": 24, "country_indeed": "USA", "is_remote": False}


def write_log(path, rows):
    with path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["Date", "Company", "Title", "URL", "Match Score", "Status", "Notes"])
        w.writeheader()
        w.writerows(rows)


def row(url, company="Acme", title="DevOps Engineer", desc="Python and AWS", site="indeed", direct=None):
    return {"job_url": url, "job_url_direct": direct, "title": title, "company": company, "location": "Remote",
            "description": desc, "site": site, "date_posted": "2026-12-19"}


@pytest.mark.parametrize("a,b", [
    (("Acme, Inc.", "DevOps Engineer"), ("ACME Inc", "DevOps  Engineer")),
    (("The Acme Company", "Sr. DevOps Engineer"), ("Acme", "Sr DevOps Engineer")),
    (("Acme LLC", "C++ / C# Developer"), ("acme", "C++ C# Developer")),
])
def test_job_identity_ignores_case_punctuation_and_company_suffixes(a, b):
    assert job_identity(*a) == job_identity(*b) != ""


def test_job_identity_empty_when_company_or_title_missing():
    assert job_identity("", "DevOps") == ""
    assert job_identity("Acme", "") == ""


@pytest.mark.parametrize("value", [None, float("nan"), pd.NA, pd.NaT])
def test_clean_turns_missing_values_into_empty_string(value):
    assert _clean(value) == ""


def test_clean_strips_and_stringifies():
    assert _clean("  hi ") == "hi"
    assert _clean(5) == "5"


def test_missing_company_in_nullable_string_column_is_not_written_as_NA():
    df = pd.DataFrame([row("https://indeed.com/1", company=None)]).astype({"company": "string"})
    job = _row_to_job(df.iloc[0])
    assert job.company == "Unknown company"


def test_row_to_job_uses_listing_url_when_no_direct_link():
    job = _row_to_job(pd.Series(row("https://indeed.com/1")))
    assert job.apply_url == "https://indeed.com/1"
    job = _row_to_job(pd.Series(row("https://indeed.com/1", direct="https://acme.com/apply")))
    assert job.apply_url == "https://acme.com/apply"


def test_row_to_job_needs_url_and_title():
    assert _row_to_job(pd.Series(row(""))) is None
    assert _row_to_job(pd.Series(row("https://x", title=None))) is None


def test_job_key_is_normalised_url():
    assert Job("t", "c", "l", " HTTPS://X.com/A ", "", "", "", "").key == "https://x.com/a"


def test_load_processed_skips_retryable_and_uses_latest_row(sandbox):
    log = sandbox / "applications_log.csv"
    write_log(log, [
        {"URL": "https://a", "Company": "A", "Title": "T", "Status": "SUBMITTED"},
        {"URL": "https://b", "Company": "B", "Title": "T", "Status": "ERROR"},
        {"URL": "https://c", "Company": "C", "Title": "T", "Status": "ERROR"},
        {"URL": "https://c", "Company": "C", "Title": "T", "Status": "SKIPPED_LOW_SCORE"},  # retried, now done
        {"URL": "https://d", "Company": "D", "Title": "T", "Status": "SUBMITTED"},
        {"URL": "https://d", "Company": "D", "Title": "T", "Status": "RETRY_BROWSER"},     # latest says retry
    ])
    urls, idents = load_processed(log)
    assert urls == {"https://a", "https://c"}
    assert idents == {job_identity("A", "T"), job_identity("C", "T")}


def test_load_processed_includes_portal_applications(sandbox):
    with (sandbox / "portal_applications.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["Portal", "Company", "Title", "URL"])
        w.writeheader()
        w.writerow({"Portal": "dice", "Company": "Globex", "Title": "SRE", "URL": "https://Dice.com/job/9"})
    urls, idents = load_processed(sandbox / "applications_log.csv")
    assert "https://dice.com/job/9" in urls
    assert job_identity("Globex", "SRE") in idents


def test_fetch_jobs_dedupes_within_run_across_boards_and_against_earlier_runs(sandbox, monkeypatch):
    log = sandbox / "applications_log.csv"
    write_log(log, [{"URL": "https://indeed.com/old", "Company": "Old Co", "Title": "SRE", "Status": "SUBMITTED"}])
    df = pd.DataFrame([
        row("https://indeed.com/1"),                                          # new
        row("https://indeed.com/1"),                                          # same URL again
        row("https://linkedin.com/1", company="Acme Inc.", site="linkedin"),  # same job, other board
        row("https://indeed.com/old", company="Old Co", title="SRE"),         # handled earlier (URL)
        row("https://linkedin.com/old", company="Old Co", title="SRE"),       # handled earlier (company+title)
        row("https://indeed.com/2", company="Beta", desc=None),               # no description
        row("https://indeed.com/3", company="Gamma"),                         # new
    ])
    calls = []
    monkeypatch.setattr(scraper, "scrape_jobs", lambda **kw: calls.append(kw) or df)
    jobs = fetch_jobs(SEARCH, log)
    assert [j.url for j in jobs] == ["https://indeed.com/1", "https://indeed.com/3"]
    assert scraper.LAST_STATS["duplicates"] == 2
    assert calls[0]["fetch_description"] is True
    assert calls[0]["site_name"] == ["indeed", "linkedin"]


def test_fetch_jobs_keeps_going_when_one_search_fails(sandbox, monkeypatch):
    cfg = dict(SEARCH, search_terms=["A", "B"])

    def fake(**kw):
        if kw["search_term"] == "A":
            raise ConnectionError("rate limited")
        return pd.DataFrame([row("https://indeed.com/b")])

    monkeypatch.setattr(scraper, "scrape_jobs", fake)
    assert [j.url for j in fetch_jobs(cfg, sandbox / "applications_log.csv")] == ["https://indeed.com/b"]


def test_unrelated_titles_from_every_board_are_left_out_before_scoring(sandbox, monkeypatch):
    rows = [dict(row("https://indeed.com/1"), title="Senior DevOps Engineer"),
            dict(row("https://indeed.com/2"), title="Sales Manager", company="Other")]
    monkeypatch.setattr(scraper, "scrape_jobs", lambda **kw: pd.DataFrame(rows))
    jobs = fetch_jobs(SEARCH, sandbox / "applications_log.csv", {"title_must_contain": ["devops"]})
    assert [j.title for j in jobs] == ["Senior DevOps Engineer"]


def test_dice_jobs_skipped_under_the_old_cutoff_come_back_once(sandbox):
    log = sandbox / "applications_log.csv"
    low = {"Title": "T", "Status": "SKIPPED_LOW_SCORE", "Match Score": "3"}
    write_log(log, [{"URL": "https://www.dice.com/job-detail/1", "Company": "A", **low},
                    {"URL": "https://www.dice.com/job-detail/2", "Company": "B", **low, "Notes": "Entry-level or low-paid: x"},
                    {"URL": "https://www.indeed.com/3", "Company": "C", **low}])
    left = {"https://www.dice.com/job-detail/2", "https://www.indeed.com/3"}
    assert load_processed(log, 0)[0] == left
    assert len(load_processed(log, 4)[0]) == len(load_processed(log)[0]) == 3


@pytest.mark.parametrize("title,text,junior", [
    ("Junior DevOps Engineer", "", True), ("DevOps Engineer", "Pay: $35 - $40 per hour\n\nx", True),
    ("DevOps Engineer", "Pay: USD 70,000.00 - 80,000.00 per year\n\nx", True), ("DevOps Engineer", "Pay: $70k-$80k\n\nx", True),
    ("DevOps Engineer", "Pay: $70k - $110k\n\nx", False), ("DevOps Engineer", "Pay: $60/hr\n\nx", False),
    ("DevOps Engineer", "Pay: Depends on Experience\n\nx", False), ("DevOps Engineer", "Mentor junior engineers, 10-12 years", False),
    ("DevOps Engineer", "This is an entry-level position", True), ("DevOps Engineer", "Needs 0-2 years", True),
    ("Internal Platform Engineer", "Pay: $1\n\nx", False)])
def test_junior_and_low_paid_jobs(title, text, junior):
    assert bool(scraper.junior_reason(make_job(title=title, description=text))) is junior
