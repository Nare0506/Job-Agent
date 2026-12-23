import json

import pytest

import dice
import scraper

SEARCH = {"search_terms": ["DevOps Engineer"], "locations": ["United States"], "sites": ["dice"],
          "results_per_search": 5, "hours_old": 24, "is_remote": False}
ROW = {"guid": "g1", "title": "DevOps Engineer", "companyName": "Acme", "jobLocation": {"displayName": "Phoenix, AZ"},
       "detailsPageUrl": "https://www.dice.com/job-detail/g1?utm=x", "postedDate": "2026-12-21T01:02:03Z",
       "employmentType": "Contract", "salary": "$70/hr", "workplaceTypes": ["Remote"], "willingToSponsor": True}


class FakeClient:
    def __init__(self, rows=(ROW,), fail=False):
        self.rows, self.fail, self.searches, self.described = list(rows), fail, [], []

    def search(self, **filters):
        self.searches.append(filters)
        if self.fail:
            raise dice.DiceError("down")
        return self.rows

    def description(self, guid):
        self.described.append(guid)
        return "Kubernetes and Terraform"


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch):
    monkeypatch.setattr(dice, "SECONDS_BETWEEN_CALLS", 0)


@pytest.fixture
def client(monkeypatch):
    c = FakeClient()
    monkeypatch.setattr(dice, "DiceClient", lambda: c)
    monkeypatch.setattr(scraper, "scrape_jobs", lambda **k: pytest.fail("jobspy must not be asked for Dice"))
    return c


@pytest.mark.parametrize("hours,value", [(1, "ONE"), (24, "ONE"), (25, "THREE"), (72, "THREE"), (168, "SEVEN"), (500, None)])
def test_posted_date_covers_hours_old(hours, value):
    assert dice.posted_date(hours) == value


def test_dice_job_reaches_the_pipeline_with_its_facts(client, tmp_path):
    [job] = scraper.fetch_jobs(SEARCH, tmp_path / "log.csv", {})
    assert (job.company, job.location, job.site, job.date_posted) == ("Acme", "Phoenix, AZ", "dice", "2026-12-21")
    assert job.url == job.apply_url == "https://www.dice.com/job-detail/g1"
    for text in ("Contract", "$70/hr", "Remote", "Willing to sponsor: Yes", "Kubernetes"):
        assert text in job.description


def test_unticked_sponsorship_is_not_reported_as_no_and_remote_fills_missing_location(client, tmp_path):
    client.rows = [{**ROW, "jobLocation": None, "isRemote": True, "willingToSponsor": False}]
    [job] = scraper.fetch_jobs(SEARCH, tmp_path / "log.csv", {})
    assert job.location == "Remote" and "sponsor" not in job.description


def test_filters_are_sent_and_dice_settings_win(client, tmp_path):
    scraper.fetch_jobs(SEARCH, tmp_path / "log.csv", {
        "search_terms": ["SRE"], "locations": [], "employment_types": ["CONTRACTS"], "easy_apply_only": True,
        "willing_to_sponsor_only": False})
    [sent] = client.searches
    assert sent["keyword"] == "SRE" and sent["location"] == "United States"
    assert sent["employment_types"] == ["CONTRACTS"] and sent["easy_apply"] is True
    assert sent["willing_to_sponsor"] is None   # false would mean "only jobs that won't sponsor"


def test_already_handled_job_is_not_downloaded_again(client, tmp_path):
    log = tmp_path / "log.csv"
    log.write_text("Date,Company,Title,URL,Match Score,Status,Notes\n"
                   "2026-12-20,Acme,DevOps Engineer,https://indeed.com/1,8,SUBMITTED,\n", encoding="utf-8")
    assert scraper.fetch_jobs(SEARCH, log, {}) == []
    assert client.described == [] and scraper.LAST_STATS["duplicates"] == 1


def test_exclusions(client, tmp_path):
    assert scraper.fetch_jobs(SEARCH, tmp_path / "log.csv", {"exclude_companies": ["acme"]}) == []
    assert scraper.fetch_jobs(SEARCH, tmp_path / "log.csv", {"exclude_title_words": ["devops"]}) == []


def test_dice_being_down_does_not_stop_the_run(client, tmp_path):
    client.fail = True
    assert scraper.fetch_jobs(SEARCH, tmp_path / "log.csv", {}) == []


class Reply:
    def __init__(self, body, content_type="application/json", headers=None):
        self.text = body
        self.headers = {"Content-Type": content_type, **(headers or {})}

    def raise_for_status(self):
        pass

    def json(self):
        return json.loads(self.text)


def test_client_handshake_session_and_event_stream(monkeypatch):
    c = dice.DiceClient()
    sent = []

    def post(url, json=None, timeout=None):
        sent.append(json["method"])
        if json["method"] == "initialize":
            return Reply('{"jsonrpc":"2.0","id":1,"result":{}}', headers={"Mcp-Session-Id": "s1"})
        if json["method"] == "tools/call":
            assert json["params"]["arguments"] == {"keyword": "SRE"}
            return Reply('event: message\ndata: {"jsonrpc":"2.0","id":2,"result":{"content":[{"type":"text",'
                         '"text":"{\\"data\\":[{\\"guid\\":\\"g\\"}]}"}]}}\n\n', "text/event-stream")
        return Reply("")

    monkeypatch.setattr(c.http, "post", post)
    assert c.search(keyword="SRE", location=None) == [{"guid": "g"}]
    assert sent == ["initialize", "notifications/initialized", "tools/call"]
    assert c.http.headers["Mcp-Session-Id"] == "s1"


def test_tool_error_is_reported(monkeypatch):
    c = dice.DiceClient()
    c._ready = True
    monkeypatch.setattr(c.http, "post", lambda *a, **k: Reply(
        '{"jsonrpc":"2.0","id":1,"result":{"isError":true,"content":[{"type":"text","text":"bad filter"}]}}'))
    with pytest.raises(dice.DiceError, match="bad filter"):
        c.search(keyword="SRE")


def test_rate_limit_is_waited_out(monkeypatch):
    c = dice.DiceClient()
    replies, waits = [dice.DiceError("Rate limit exceeded: 1000 requests"), {"data": []}], []

    def once(tool, arguments):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(c, "_call_once", once)
    monkeypatch.setattr(dice.time, "sleep", waits.append)
    assert c.search(keyword="SRE") == [] and waits == [15]


def test_description_html_becomes_plain_text(monkeypatch):
    c = dice.DiceClient()
    monkeypatch.setattr(c, "call", lambda tool, args: {
        "description": '<p class="x"><strong>Role:</strong> SRE &amp; DevOps</p><ul><li>Kubernetes</li><li>5 < 10 years</li></ul>',
        "skills": [{"name": "Docker"}, {"name": "GKE"}]})
    assert c.description("g") == "Role: SRE & DevOps\n\n- Kubernetes\n- 5 < 10 years\n\nSkills: Docker, GKE"


def test_off_topic_titles_are_dropped_and_company_names_unescaped(client, tmp_path):
    client.rows = [{**ROW, "companyName": "Chase &amp; Co."},
                   {**ROW, "guid": "g2", "detailsPageUrl": "https://www.dice.com/job-detail/g2", "title": "Scrum Master"}]
    [job] = scraper.fetch_jobs(SEARCH, tmp_path / "log.csv", {"title_must_contain": ["DevOps", "SRE"]})
    assert job.company == "Chase & Co." and client.described == ["g1"]


def test_waiting_for_the_rate_limit_is_capped(monkeypatch):
    c = dice.DiceClient()
    waits = []
    monkeypatch.setattr(c, "_call_once", lambda *a: (_ for _ in ()).throw(dice.DiceError("Rate limit exceeded")))
    monkeypatch.setattr(dice.time, "sleep", waits.append)
    for _ in range(50):
        with pytest.raises(dice.DiceError):
            c.search(keyword="SRE")
    assert sum(waits) <= dice.MAX_TOTAL_WAIT


@pytest.mark.parametrize("kind,text,ok", [
    ("Contract, Third Party", "Long term contract", True),
    ("Contract", "Temp W2 or C2C", True),
    ("Contract", "Corp to Corp is fine", True),
    ("Contract", "C2C or W2 Only", True),
    ("Contract", "W2/C2C candidates", True),
    ("Contract, Third Party", "No C2C or W2 transfers", False),
    ("Contract", "Long term contract", False),
    ("Contract, Third Party", "Looking for W2 candidates. No C2C", False),
    ("Contract, Third Party", "Contract W2 only", False),
    ("Contract, Third Party", "We cannot work with third party vendors", False),
    ("Contract, Third Party", "Not open to corp-to-corp", False),
])
def test_c2c_only(kind, text, ok):
    assert (dice.reject_reason({"title": "SRE", "employmentType": kind}, text, {"c2c_only": True}) == "") is ok


@pytest.mark.parametrize("text,ok", [
    ("Active TS/SCI required", False), ("Must hold a Secret clearance", False), ("Security clearance required", False),
    ("No security clearance required", True), ("Clearance is not required", True), ("Manage Kubernetes secrets", True),
    ("Locals only", False), ("Local Candidates Only", False), ("Must be local to Dallas", False),
    ("Only local candidates", False), ("Set up local development environments", True),
])
def test_clearance_and_local_only(text, ok):
    cfg = {"skip_security_clearance": True, "skip_local_only": True}
    assert (dice.reject_reason({"title": "SRE"}, text, cfg) == "") is ok


def test_c2c_search_covers_both_contract_tags():
    assert dice.settings(SEARCH, {"c2c_only": True})["employment_types"] == ["THIRD_PARTY", "CONTRACTS"]


def test_unstated_c2c_can_be_kept_but_refusals_never_are():
    cfg = {"c2c_only": True, "c2c_include_unstated": True}
    row = {"title": "SRE", "employmentType": "Contract"}
    assert dice.reject_reason(row, "Long term contract", cfg) == ""
    assert dice.reject_reason(row, "W2 only", cfg) and dice.reject_reason(row, "No C2C", cfg)


def test_rejected_job_is_downloaded_once_and_matches_are_listed(client, tmp_path, caplog):
    caplog.set_level("INFO")
    client.rows = [{**ROW, "employmentType": "Contract"},
                   {**ROW, "guid": "g2", "companyName": "Globex", "detailsPageUrl": "https://www.dice.com/job-detail/g2",
                    "employmentType": "Contract, Third Party"}]
    [job] = scraper.fetch_jobs(SEARCH, tmp_path / "log.csv", {"search_terms": ["A", "B", "C"], "c2c_only": True})
    assert job.company == "Globex" and client.described == ["g1", "g2"]
    assert "1 new job(s) match" in caplog.text and "Globex" in caplog.text


def test_extra_searches_come_last_and_want_dices_own_form(client, tmp_path):
    fetch = lambda term: scraper.fetch_jobs({**SEARCH, "search_terms": term}, tmp_path / "log.csv", {"extra_search_terms": ["Terraform"]})
    assert [j.extra for j in fetch(["SRE"])] == [False]   # both searches found it: an ordinary job
    assert [(s["keyword"], bool(s["easy_apply"])) for s in client.searches] == [("SRE", False), ("Terraform", True)]
    client.search = lambda **f: [ROW] if f["keyword"] == "Terraform" else []
    assert [j.extra for j in fetch(["SRE"])] == [True]
    client.searches.clear()
    scraper.fetch_jobs(SEARCH, tmp_path / "log.csv", {"extra_search_terms": ["Terraform"], "extra_searches": False})
    assert "Terraform" not in [s["keyword"] for s in client.searches]
    assert not scraper.fetch_jobs(SEARCH, tmp_path / "log.csv", {"extra_search_terms": ["Terraform"], "extra_exclude_title_words": ["devops"]})
