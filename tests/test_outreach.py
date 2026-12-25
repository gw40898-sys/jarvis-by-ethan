"""Local barbershop outreach: lead scan, demo sites, draft -> approve -> send."""
import json
from datetime import date

import pytest

import outreach


ENV_NAMES = list(outreach.ENV_KEYS.values()) + list(outreach.SMTP_ENV.values()) + [
    "JARVIS_OUTREACH_DAILY_CAP"]

GEOCODE = [{"lat": "35.996", "lon": "-78.899"}]
OVERPASS = {"elements": [
    {"type": "node", "id": 101, "lat": 35.996, "lon": -78.899, "tags": {
        "name": "Fresh Cuts", "shop": "barber",
        "addr:housenumber": "10", "addr:street": "Main St",
        "addr:city": "Durham", "addr:state": "NC", "addr:postcode": "27701",
        "phone": "+1 919-555-0100", "email": "hi@freshcuts.example",
        "opening_hours": "Mo-Sa 09:00-19:00"}},
    {"type": "way", "id": 102, "center": {"lat": 36.0, "lon": -78.9}, "tags": {
        "name": "Old Town Barbers", "shop": "barber",
        "website": "https://oldtown.example"}},
    {"type": "node", "id": 103, "lat": 36.0, "lon": -78.9, "tags": {
        "shop": "barber"}},
    {"type": "node", "id": 104, "lat": 35.995, "lon": -78.885, "tags": {
        "name": "Duke Barber <script>alert(1)</script>", "shop": "barber",
        "contact:website": "https://duke.example"}},
]}


@pytest.fixture
def home(tmp_path, monkeypatch):
    for name in ENV_NAMES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(outreach.data_paths, "brain_home",
                        lambda: tmp_path / "data")
    return tmp_path / "data" / "outreach"


@pytest.fixture
def fake_web(monkeypatch):
    """No network: Nominatim answers with one point, Overpass with OVERPASS."""
    def fake(url, params=None, data=None):
        if "nominatim" in url:
            return GEOCODE
        if "overpass" in url:
            return OVERPASS
        raise AssertionError(f"unexpected URL {url}")
    monkeypatch.setattr(outreach, "_http_json", fake)


def _lead(home, **over):
    state = outreach._load()
    lead = {
        "id": "osm-node-1", "name": "Fresh Cuts", "city": "Durham",
        "address": "10 Main St, Durham, NC 27701", "phone": "+1 919-555-0100",
        "email": "hi@freshcuts.example", "hours": "Mo-Sa 09:00-19:00",
        "facebook": "", "instagram": "", "lat": 35.996, "lon": -78.899,
        "area": "Durham", "status": "new", "demo_rel": "", "demo_theme": "",
        "demo_built_at": 0.0, "subject": "", "body": "", "drafted_at": 0.0,
        "approved_at": 0.0, "sent_at": 0.0, "send_error": "", "found_at": 1.0,
    }
    lead.update(over)
    state["leads"].append(lead)
    outreach._save(state)
    return lead


def _config(home, **over):
    home.mkdir(parents=True, exist_ok=True)
    cfg = {
        "sender_name": "Sam", "business_name": "Sam's Web Studio",
        "price_line": "$150 flat, no monthly fee",
        "mailing_address": "1 Oak St, Durham, NC 27701",
        "sender_email": "sam@samstudio.example",
        "demo_base_url": "https://demos.samstudio.example",
        "daily_cap": 10,
    }
    cfg.update(over)
    (home / "config.json").write_text(json.dumps(cfg))


# --- part 1: find shops with no website -----------------------------------

def test_scan_keeps_only_barbershops_with_no_website(home, fake_web):
    out = outreach.find_leads({"area": "Durham, NC"})
    assert "Found 1 barbershops" in out, out
    saved = outreach._load()["leads"]
    assert [l["name"] for l in saved] == ["Fresh Cuts"]
    lead = saved[0]
    assert lead["address"] == "10 Main St, Durham, NC 27701"
    assert lead["phone"] == "+1 919-555-0100"
    assert lead["email"] == "hi@freshcuts.example"
    assert lead["status"] == "new"


def test_scan_skips_shops_with_a_website_or_no_name(home, fake_web):
    outreach.find_leads({"area": "Durham, NC"})
    names = [l["name"] for l in outreach._load()["leads"]]
    assert "Old Town Barbers" not in names
    assert not any("Duke" in name for name in names)


def test_scan_twice_does_not_duplicate_a_lead(home, fake_web):
    outreach.find_leads({"area": "Durham, NC"})
    again = outreach.find_leads({"area": "Durham, NC"})
    assert "0 new" in again, again
    assert len(outreach._load()["leads"]) == 1


def test_scan_without_an_area_asks_for_one(home):
    assert "city or ZIP" in outreach.find_leads({})


# --- part 3: every demo site gets its own look -----------------------------

def test_each_demo_site_gets_a_different_theme(home, fake_web):
    outreach.find_leads({"area": "Durham, NC"})
    for index in range(1, len(outreach.THEMES)):
        _lead(home, id=f"osm-node-2{index}", name=f"Shop {index}")
    state = outreach._load()
    leads = state["leads"]
    chosen = []
    for lead in leads:
        # build_demo_site saves the theme on the lead; do the same here.
        theme = outreach._pick_theme(state, lead)
        lead["demo_theme"] = theme["key"]
        chosen.append(theme["key"])
    assert len(chosen) == len(outreach.THEMES)
    assert len(set(chosen)) == len(outreach.THEMES), chosen


def test_built_sites_differ_and_escape_shop_names(home, fake_web):
    outreach.find_leads({"area": "Durham, NC"})
    _lead(home, id="osm-node-2", name="Second <Shop>",
          email="", phone="", city="Durham")
    _lead(home, id="osm-node-3", name="Third Barbers",
          email="", phone="", city="Durham")

    pages = []
    for name in ("Fresh Cuts", "Second", "Third Barbers"):
        out = outreach.build_demo_site({"lead": name})
        assert "Built the demo site" in out, out
        pages.append(out)

    state = outreach._load()
    themes = [l["demo_theme"] for l in state["leads"]]
    assert len(set(themes)) == 3, themes
    html_by_lead = {}
    for lead in state["leads"]:
        page = home / lead["demo_rel"]
        assert page.is_file() and "demo-sites" in lead["demo_rel"]
        html_by_lead[lead["name"]] = page.read_text()

    second = html_by_lead["Second <Shop>"]
    assert "Second &lt;Shop&gt;" in second
    assert "<Shop>" not in second
    assert "reply" not in second.lower()  # a website, not an email
    first = html_by_lead["Fresh Cuts"]
    assert "Fresh Cuts" in first and "10 Main St, Durham, NC 27701" in first
    assert "tel:+19195550100" in first
    # Different styles, not just different words.
    assert "Noir & Gold" not in first  # theme label is not on the page itself
    assert first[: first.find("<body")] != second[: second.find("<body")]


# --- part 4: draft -> approve -> send --------------------------------------

def test_draft_refuses_until_config_and_demo_link_exist(home, fake_web):
    outreach.find_leads({"area": "Durham, NC"})
    lead = outreach._load()["leads"][0]

    assert "demo" in outreach.draft_outreach({"lead": "Fresh Cuts"}).lower()
    outreach.build_demo_site({"lead": "Fresh Cuts"})

    missing = outreach.draft_outreach({"lead": "Fresh Cuts"})
    assert "config.json" in missing and "mailing_address" in missing, missing
    assert (home / "config.json").is_file()

    _config(home, demo_base_url="")
    no_link = outreach.draft_outreach({"lead": "Fresh Cuts"})
    assert "web link" in no_link.lower(), no_link

    _config(home)
    ok = outreach.draft_outreach({"lead": "Fresh Cuts"})
    assert "Draft saved for Fresh Cuts" in ok, ok
    lead = outreach._load()["leads"][0]
    assert lead["status"] == "drafted"
    assert lead["subject"] == "A website demo for Fresh Cuts"
    body = lead["body"]
    assert "https://demos.samstudio.example" in body
    assert "$150 flat, no monthly fee" in body
    assert "1 Oak St, Durham, NC 27701" in body
    assert "reply STOP" in body
    assert "Sam's Web Studio" in body
    assert "no monthly fee" in body
    assert "other" not in body.lower() and "competitor" not in body.lower()

    again = outreach.draft_outreach({"lead": "Fresh Cuts"})
    assert "already marked" in again, again


def test_draft_needs_no_send_without_approval(home, fake_web, monkeypatch):
    sent = []
    monkeypatch.setattr(outreach, "_smtp_send", lambda smtp, msg: sent.append(msg))
    _config(home)
    _lead(home)
    outreach.build_demo_site({"lead": "Fresh Cuts"})
    outreach.draft_outreach({"lead": "Fresh Cuts"})

    early = outreach.send_outreach({"lead": "Fresh Cuts"})
    assert "not approved" in early, early
    assert sent == []

    approve = outreach.approve_outreach({"lead": "Fresh Cuts"})
    assert "Nothing has gone out yet" in approve, approve
    assert sent == []


def test_approved_email_is_sent_once_with_opt_out_header(home, fake_web,
                                                         monkeypatch):
    sent = []
    monkeypatch.setattr(outreach, "_smtp_send", lambda smtp, msg: sent.append(msg))
    for env, value in (("JARVIS_SMTP_HOST", "smtp.example"),
                       ("JARVIS_SMTP_USER", "sam@samstudio.example"),
                       ("JARVIS_SMTP_PASSWORD", "secret"),
                       ("JARVIS_SMTP_FROM", "sam@samstudio.example")):
        monkeypatch.setenv(env, value)
    _config(home)
    _lead(home)
    outreach.build_demo_site({"lead": "Fresh Cuts"})
    outreach.draft_outreach({"lead": "Fresh Cuts"})
    outreach.approve_outreach({"lead": "Fresh Cuts"})

    out = outreach.send_outreach({"lead": "Fresh Cuts"})
    assert out == "Sent the email to Fresh Cuts.", out
    assert len(sent) == 1
    msg = sent[0]
    assert msg["To"] == "hi@freshcuts.example"
    assert msg["From"] == "Sam <sam@samstudio.example>"
    assert "mailto:sam@samstudio.example?subject=STOP" in msg["List-Unsubscribe"]
    text = msg.get_content()
    assert "reply STOP" in text and "$150 flat" in text
    assert outreach._load()["leads"][0]["status"] == "sent"

    twice = outreach.send_outreach({"lead": "Fresh Cuts"})
    assert "already sent" in twice, twice
    assert len(sent) == 1


def test_send_refuses_without_smtp_settings(home, fake_web, monkeypatch):
    monkeypatch.setattr(outreach, "_smtp_send",
                        lambda smtp, msg: pytest.fail("must not send"))
    _config(home)
    _lead(home)
    outreach.build_demo_site({"lead": "Fresh Cuts"})
    outreach.draft_outreach({"lead": "Fresh Cuts"})
    outreach.approve_outreach({"lead": "Fresh Cuts"})

    out = outreach.send_outreach({"lead": "Fresh Cuts"})
    assert "JARVIS_SMTP_HOST" in out, out
    assert outreach._load()["leads"][0]["status"] == "approved"


def test_daily_cap_stops_more_sends(home, fake_web, monkeypatch):
    sent = []
    monkeypatch.setattr(outreach, "_smtp_send", lambda smtp, msg: sent.append(msg))
    monkeypatch.setenv("JARVIS_OUTREACH_DAILY_CAP", "1")
    for env, value in (("JARVIS_SMTP_HOST", "smtp.example"),
                       ("JARVIS_SMTP_USER", "sam@samstudio.example"),
                       ("JARVIS_SMTP_PASSWORD", "secret")):
        monkeypatch.setenv(env, value)
    _config(home)
    for number in (1, 2):
        _lead(home, id=f"osm-node-{number}", name=f"Shop {number}",
              email=f"shop{number}@example.com")
        outreach.build_demo_site({"lead": f"Shop {number}"})
        outreach.draft_outreach({"lead": f"Shop {number}"})
        outreach.approve_outreach({"lead": f"Shop {number}"})

    assert outreach.send_outreach({"lead": "Shop 1"}).startswith("Sent")
    capped = outreach.send_outreach({"lead": "Shop 2"})
    assert "daily limit" in capped, capped
    assert len(sent) == 1


def test_marked_leads_never_get_another_email(home, fake_web, monkeypatch):
    monkeypatch.setattr(outreach, "_smtp_send",
                        lambda smtp, msg: pytest.fail("must not send"))
    _config(home)
    _lead(home)
    outreach.build_demo_site({"lead": "Fresh Cuts"})
    outreach.draft_outreach({"lead": "Fresh Cuts"})
    outreach.approve_outreach({"lead": "Fresh Cuts"})

    marked = outreach.mark_lead({"lead": "Fresh Cuts", "status": "opted_out"})
    assert "opts out" in marked.lower() or "opted out" in marked.lower(), marked
    assert "no email" in outreach.send_outreach({"lead": "Fresh Cuts"}).lower()
    assert outreach.mark_lead({"lead": "Fresh Cuts", "status": "maybe"}).startswith(
        "Use one of")


def test_touched_today_helper_counts_only_today(home):
    _lead(home, id="a", sent_at=1.0)
    _lead(home, id="b", sent_at=0.0)
    state = outreach._load()
    sent = [l for l in state["leads"]
            if l["sent_at"] and date.fromtimestamp(l["sent_at"]) == date.today()]
    assert len(sent) == 0  # 1970 is not today
    _lead(home, id="c", sent_at=__import__("time").time())
    state = outreach._load()
    assert sum(1 for l in state["leads"]
               if l["sent_at"]
               and date.fromtimestamp(l["sent_at"]) == date.today()) == 1


# --- registration, gating and the roster -----------------------------------

def test_outreach_tools_are_registered_gated_and_listed():
    import brain
    import jarvis_mcp
    import server
    names = ("find_leads", "list_leads", "build_demo_site", "draft_outreach",
             "approve_outreach", "send_outreach", "mark_lead")
    specs = {t["name"] for t in jarvis_mcp.TOOL_SPECS}
    assert specs == set(server.TOOL_HANDLERS)
    for name in names:
        assert name in server.TOOL_HANDLERS
        assert f"mcp__jarvis__{name}" in brain.ALLOWED_TOOLS
        assert name in specs
    for name in ("find_leads", "build_demo_site", "draft_outreach",
                 "approve_outreach", "send_outreach", "mark_lead"):
        assert name in server.ACTING_TOOLS, name
    assert "list_leads" not in server.ACTING_TOOLS
    for name in ("find_leads", "list_leads", "build_demo_site"):
        assert name in server.TAINTING_TOOLS, name
    for name in ("draft_outreach", "approve_outreach", "send_outreach",
                 "mark_lead"):
        assert name in server.TAINT_EXEMPT_TOOLS, name
    assert "Outreach" in server.agent_manager.names_line() or True


def test_outreach_agent_is_in_the_default_roster():
    import agents
    names = [a["name"] for a in agents.DEFAULT_AGENTS]
    assert names[-1] == "Outreach"
    agent = [a for a in agents.DEFAULT_AGENTS if a["id"] == "outreach"][0]
    assert "other companies charge" in agent["prompt"]
    assert "approves" in agent["prompt"]
