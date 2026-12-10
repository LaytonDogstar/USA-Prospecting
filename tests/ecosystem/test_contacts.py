"""Contacts job with a stand-in for Hunter. Made-up names and domains only."""
from types import SimpleNamespace as NS

from sqlalchemy import select

from ecosystem import models as m
from ecosystem.contacts import find_contacts, pick, rank_title, set_do_not_contact
from ecosystem.research import add_researched_person


class FakeHunter:
    def __init__(self, emails=None, finder=None):
        self.emails, self.finder = emails if emails is not None else {}, finder or {}
        self.calls = []

    def domain_search(self, domain, limit=10):
        self.calls.append(("search", domain))
        return {"emails": self.emails.get(domain, [])}

    def verify(self, email):
        self.calls.append(("verify", email))
        return {"status": "valid", "score": 91}

    def email_finder(self, domain, first, last):
        self.calls.append(("finder", domain, first, last))
        return self.finder.get((first, last), {})


def _email(addr, first, last, position, status="valid", conf=90, kind="personal", seniority=None):
    return {"value": addr, "type": kind, "first_name": first, "last_name": last, "position": position,
            "seniority": seniority, "confidence": conf,
            "verification": {"status": status} if status else {},
            "sources": [{"uri": "https://www.wrenloans.example/team"}]}


def _prospect(store, name="Wren Loans", domain="wrenloans.example", score=72):
    org = store.new_org(name)
    store.s.flush()
    store.add_domain(org.id, domain, primary=True)
    store.s.add(m.Score(entity_id=org.id, score_type="buyer_value", value=score, components={}))
    store.s.flush()
    return org


def test_rank_and_pick_drop_generic_and_irrelevant():
    assert rank_title("Director of Affiliate Partnerships")[1] == "affiliate_partnerships"
    assert rank_title("Software Engineer")[0] == 0
    assert rank_title("Vice President of Technology", "executive")[0] == 0
    assert rank_title("UK Managing Director")[0] == 0
    # the targeting framework: T1 marketing/growth > T2 VP marketing > T3 operations > T4 COO/CEO
    order = ["Performance Marketing Manager", "VP Growth", "Lending Operations Manager", "Director of Operations",
             "VP Operations", "Chief Operating Officer", "CEO"]
    ranks = [rank_title(t)[0] for t in order]
    assert all(r > 0 for r in ranks) and ranks == sorted(ranks, reverse=True)
    assert rank_title("Collections Manager")[0] == 0 and rank_title("Chief Compliance Officer")[0] == 0
    assert rank_title("Customer Service Director")[0] == 0
    assert rank_title("Vice President")[0] == 0 and rank_title("Senior Vice President", "executive")[0] == 0
    assert rank_title("Vice President of Marketing")[1] == "senior_marketing"
    assert rank_title("President")[1] == "ceo_gm" and rank_title("Store General Manager")[0] == 0
    assert 0 < rank_title("General Manager")[0] < rank_title("Marketing Director")[0]
    assert pick([_email("wren@wrenloans.example", "Wren", "Ops", "Marketing Director")]) == []
    got = pick([
        _email("info@wrenloans.example", "Info", "Desk", "Marketing"),
        _email("ann.vole@wrenloans.example", "Ann", "Vole", "Software Engineer"),
        _email("bo.teal@wrenloans.example", "Bo", "Teal", "VP Marketing"),
        _email("cy.lark@wrenloans.example", "Cy", "Lark", "Head of Partnerships"),
        _email("di.moth@wrenloans.example", "Di", "Moth", "CEO", seniority="executive"),
        _email("ed.newt@wrenloans.example", "Ed", "Newt", "Lead Acquisition Manager", status="invalid"),
        _email("fi.wasp@wrenloans.example", "Fi", "Wasp", "Growth Lead"),
    ])
    # tier 1 found, so backups come from tier 1 or 2 only: the CEO (tier 4) is left out
    assert [e["_email"] for e in got] == ["fi.wasp@wrenloans.example", "cy.lark@wrenloans.example",
                                          "bo.teal@wrenloans.example"]
    assert all(not e["_email"].startswith(("info@", "ann.", "ed.")) for e in got)


def test_contacts_saves_best_three_with_sources(store):
    org = _prospect(store)
    hunter = FakeHunter({"wrenloans.example": [
        _email("cy.lark@wrenloans.example", "Cy", "Lark", "Head of Partnerships", status=None),
        _email("bo.teal@wrenloans.example", "Bo", "Teal", "VP Marketing"),
        _email("ann.vole@wrenloans.example", "Ann", "Vole", "Engineer"),
    ]})
    out = find_contacts(store, client=hunter)
    assert out["looked_up"] == 1 and out["people"] == 2
    people = list(store.s.scalars(select(m.Person).where(m.Person.organisation_id == org.id)))
    assert {p.email for p in people} == {"cy.lark@wrenloans.example", "bo.teal@wrenloans.example"}
    assert ("verify", "cy.lark@wrenloans.example") in hunter.calls  # no status from the search → verified
    assert all(p.email_status == "valid" and "wrenloans.example/team" in p.source for p in people)
    # a second run leaves it alone: it has people now
    assert find_contacts(store, client=FakeHunter())["looked_up"] == 0


def test_contacts_skips_partners_held_back_and_do_not_contact(store):
    partner = _prospect(store, "Pike Credit", "pikecredit.example")
    store.set_our_relationship(partner.id, role="buyer", status="live", source="manual")
    held = _prospect(store, "Pike Credit Holdings", "pikeholdings.example")
    store.review("possible_match", f"possible_match:{held.id}:{partner.id}", "x", [held.id, partner.id], {})
    dnc = _prospect(store, "Stoat Lending", "stoat.example")
    set_do_not_contact(store, dnc, True, "asked not to be contacted")
    low = _prospect(store, "Gnat Loans", "gnat.example", score=40)
    hunter = FakeHunter()
    out = find_contacts(store, client=hunter)
    assert out["looked_up"] == 0 and hunter.calls == []
    # the button still refuses a possible partner
    assert find_contacts(store, org_ids=[held.id], client=hunter)["skipped"] == [held.id]
    # but looks up a low scorer on request
    assert find_contacts(store, org_ids=[low.id], client=hunter)["looked_up"] == 1


def test_nobody_found_goes_to_researchers_then_email_finder(store):
    org = _prospect(store)
    out = find_contacts(store, client=FakeHunter())
    assert out["sent_to_research"] == 1
    req = store.s.scalar(select(m.ResearchRequest).where(m.ResearchRequest.organisation_id == org.id))
    assert req.mode == "people" and req.status == "queued"
    # not asked twice, and not looked up again within 90 days
    assert find_contacts(store, client=FakeHunter())["looked_up"] == 0
    # research names a person; approving the card creates them without an email
    src = store.url_source("https://www.wrenloans.example/about", "site_read")
    person = add_researched_person(store, org, "Mara Finch | Chief Marketing Officer", src)
    assert person.role_category == "growth_cmo" and person.email is None
    assert add_researched_person(store, org, "Mara Finch | CMO", src) is None  # already on record
    hunter = FakeHunter(finder={("Mara", "Finch"): {"email": "mara@wrenloans.example", "score": 88,
                                                     "verification": {"status": "valid"}}})
    out = find_contacts(store, client=hunter)
    assert out["emails_found"] == 1
    store.s.refresh(person)
    assert person.email == "mara@wrenloans.example" and person.email_status == "valid"


def test_people_mode_research_uses_people_prompt(store):
    from ecosystem.research import ask, research_org
    org = _prospect(store)
    req = ask(store, org.id, ["Who leads partnerships?"], mode="people")
    seen = {}

    def create(**kw):
        seen.update(kw)
        rec = NS(type="tool_use", name="record_findings", id="t", input={
            "summary": "s", "is_us_consumer_lender": True, "lender_category": "unclear", "findings": [], "answers": []})
        return NS(content=[rec], stop_reason="tool_use",
                  usage=NS(input_tokens=10, output_tokens=10, cache_creation_input_tokens=0,
                           cache_read_input_tokens=0, server_tool_use=None))
    research_org(store, org, NS(beta=NS(messages=NS(create=create))), request=req)
    assert "strict" in seen["system"] and "LinkedIn" in seen["system"] and "LeadsCon" in seen["system"]
    enum = seen["tools"][-1]["input_schema"]["properties"]["findings"]["items"]["properties"]["attribute"]["enum"]
    assert enum == ["person"]


def test_person_with_email_claim_can_be_deleted(store):
    from ecosystem.web.routes.entity import delete_person
    org = _prospect(store)
    find_contacts(store, client=FakeHunter({"wrenloans.example": [
        _email("bo.teal@wrenloans.example", "Bo", "Teal", "VP Marketing")]}))
    person = store.s.scalar(select(m.Person).where(m.Person.organisation_id == org.id))
    req = NS(session={})
    delete_person(person.id, req, reason="deletion request", db=store.s, user=NS(username="tester", role="admin"))
    assert store.s.get(m.Person, person.id) is None
    assert not store.s.scalars(select(m.Claim).where(m.Claim.entity_id == person.id)).all()


def test_people_research_keeps_relevant_titles_only(store):
    org = _prospect(store)
    src = store.url_source("https://www.wrenloans.example/leadership", "site_read")
    assert add_researched_person(store, org, "Pia Rook | Chief Financial Officer", src) is None
    assert add_researched_person(store, org, "Lou Hart | Chief Operating Officer", src).role_category == "ceo_gm"


def test_card_with_cited_answers_is_not_safely_rejected(store):
    from ecosystem.decisions import suggest
    org = _prospect(store)
    it = store.review("research", f"research:{org.id}:1:req1", "Follow-up research", [org.id],
                      {"run": 1, "counts": {}, "answers": [{"question": "q", "answer": "Lou Hart, COO", "cited": True}]})
    s = suggest(store, it, {})
    assert s["action"] == "reject" and s["safe"] is False


def test_partner_list_lender_qualifies_from_50_and_missing_website_is_asked(store):
    from ecosystem.research import ask_missing_websites
    listed = _prospect(store, "Lark Loans", "larkloans.example", score=52)
    src = store.url_source("https://source.example/partners", "site_read")
    store.claim(listed.id, "appears_on_partner_lists", [{"domain": "source.example"}], src, confidence="high",
                method="import:v1")
    _prospect(store, "Moth Loans", "mothloans.example", score=52)   # 52 without a partner list: not yet
    hunter = FakeHunter()
    find_contacts(store, client=hunter)
    assert hunter.calls == [("search", "larkloans.example")]
    # a researched partner-list lender with no website goes to the researchers once
    nosite = store.new_org("Newt Credit")
    store.s.flush()
    store.claim(nosite.id, "appears_on_partner_lists", [{"domain": "source.example"}], src, confidence="high",
                method="import:v1")
    store.role(nosite.id, "lender_state_licensed", None)
    assert ask_missing_websites(store) == 1 and ask_missing_websites(store) == 0


def test_banks_sponsor_profiled_plain_screened_unknown_held_for_a_person(store):
    from ecosystem.assistant import can_send_back
    from ecosystem.decisions import decide, suggest
    sponsor = _prospect(store, "Heron State Bank", "heronbank.example")
    it = store.review("research", f"research:{sponsor.id}:1", "Research", [sponsor.id],
                      {"run": 1, "lender_category": "sponsor_bank", "counts": {"description": 2}})
    s = suggest(store, it, {})
    assert s["action"] == "approve" and s["safe"] is True and "never a buyer" in s["why"]
    plain = _prospect(store, "Vole Savings Bank", "volebank.example")
    it2 = store.review("research", f"research:{plain.id}:1", "Research", [plain.id],
                       {"run": 1, "lender_category": "bank_or_credit_union", "counts": {"description": 2}})
    assert suggest(store, it2, {})["action"] == "screen"
    unknown = _prospect(store, "Lark National Bank", "larkbank.example")
    it3 = store.review("research", f"research:{unknown.id}:1", "Research", [unknown.id],
                       {"run": 1, "lender_category": "unclear", "counts": {}})
    s3 = suggest(store, it3, {})
    assert s3["action"] == "screen" and s3["safe"] is False  # a person decides
    assert can_send_back(store.s, it3) is False  # and no paid follow-up research
    # a sponsor bank's research gives it the role, which is not a lender (buyer) role
    from ecosystem.scoring import LENDER_ROLES
    src = store.url_source("https://www.heronbank.example/partners", "site_read")
    c = store.claim(sponsor.id, "description", "Issues instalment loans for fintech partners", src, confidence="medium",
                    method="research:test:v1", status="proposed")
    it.payload = {**it.payload, "run": None}  # claims of "run None" (no job run in this test)
    decide(store, it, "approve", "sponsor bank")
    roles = set(store.s.scalars(select(m.OrgRole.role).where(m.OrgRole.organisation_id == sponsor.id)))
    assert "sponsor_bank" in roles and not roles & set(LENDER_ROLES)


def test_framework_tiers_verification_and_flags(store):
    org = _prospect(store)
    org.kind = "tribe"
    two = [{"uri": "https://www.wrenloans.example/team"}, {"uri": "https://press.example/wren-names-ceo"}]
    hunter = FakeHunter({"wrenloans.example": [
        {**_email("di.moth@wrenloans.example", "Di", "Moth", "Chief Executive Officer"), "sources": two},
        _email("jo.gull@wrenloans.example", "Jo", "Gull", "President", status="accept_all"),
        _email("al.bee@gmail.com", "Al", "Bee", "Head of Marketing"),
    ]})
    hunter.domain_search = lambda d, limit=10: {"emails": hunter.emails[d], "headcount": "1-10"}
    out = find_contacts(store, client=hunter)
    assert out["people"] == 2 and out["sent_to_research"] == 1  # executives only: researchers look for marketing
    people = {p.name: p for p in store.s.scalars(select(m.Person).where(m.Person.organisation_id == org.id))}
    assert "Al Bee" not in people  # personal address
    di, jo = people["Di Moth"], people["Jo Gull"]
    assert di.target_tier == 4 and di.verification == "verified"   # two websites + deliverable email
    assert jo.verification == "unverified"                          # one source only
    for note in ("EXEC FALLBACK", "SMALL OPERATOR", "TRIBAL", "T1 none found", "T3 none found"):
        assert note in di.contact_notes
    req = store.s.scalar(select(m.ResearchRequest).where(m.ResearchRequest.organisation_id == org.id))
    assert any("servicer" in q for q in req.questions)
    claim = store.s.scalar(select(m.Claim).where(m.Claim.entity_id == org.id, m.Claim.attribute == "contacts_checked"))
    assert claim.value["best_tier"] == 4


def test_ready_to_contact_needs_two_sources_except_team_contacts(store):
    from ecosystem.contacts import classify
    from ecosystem.web.views import people_table
    org = _prospect(store)
    for name, source in (("Una Kite", "Hunter domain search (https://www.wrenloans.example/team)"),
                         ("Vic Rook", "Hunter domain search (https://www.wrenloans.example/team, https://news.example/a)"),
                         ("Wes Hare", "ClickUp (https://app.clickup.com/t/x1)")):
        store.s.add(m.Person(id=store._entity("person"), organisation_id=org.id, name=name, title="Head of Growth",
                             email=f"{name.split()[0].lower()}@wrenloans.example", email_status="valid", source=source,
                             do_not_contact=False))
    store.s.flush()
    classify(store, org)
    ready = {r["name"] for r in people_table(store.s, {"contactable": "1", "market": "US"})}
    assert ready == {"Vic Rook", "Wes Hare"}


class FakeApollo:
    """Free search with obfuscated last names; match returns the full record (1 credit each in real life)."""
    def __init__(self, people, full):
        self.people, self.full, self.calls = people, full, []

    def search_people(self, domain, per_page=25):
        self.calls.append(("search", domain))
        return self.people

    def match(self, pid):
        self.calls.append(("match", pid))
        return self.full[pid]


def _apollo_person(pid, first, last, title, email=None, status="verified", domain="wrenloans.example", current=True):
    return {"id": pid, "first_name": first, "last_name": last, "title": title, "email": email, "email_status": status,
            "linkedin_url": f"https://www.linkedin.com/in/{first.lower()}-{last.lower()}-example",
            "organization_id": "o1", "organization": {"primary_domain": domain, "estimated_num_employees": 40},
            "employment_history": [{"current": current, "organization_id": "o1", "title": title}]}


def test_apollo_and_hunter_together_make_two_sources(store):
    org = _prospect(store)
    apollo = FakeApollo(
        [{"id": "a1", "first_name": "Cy", "last_name_obfuscated": "La***k", "title": "Head of Partnerships"},
         {"id": "a2", "first_name": "Gil", "last_name_obfuscated": "Ow***l", "title": "Growth Marketing Manager"},
         {"id": "a3", "first_name": "Hal", "last_name_obfuscated": "Ra***n", "title": "VP Growth"},
         {"id": "a4", "first_name": "Ivy", "last_name_obfuscated": "Ye***w", "title": "Customer Service Lead"},
         {"id": "a5", "first_name": "Jo", "last_name_obfuscated": "Ki***e", "title": "CEO"}],
        {"a1": _apollo_person("a1", "Cy", "Lark", "Head of Partnerships", "cy.lark@wrenloans.example"),
         "a2": _apollo_person("a2", "Gil", "Owl", "Growth Marketing Manager", None),
         "a3": _apollo_person("a3", "Hal", "Raven", "VP Growth", "hal@wrenloans.example", domain="wren.example.au")})
    hunter = FakeHunter({"wrenloans.example": [
        _email("cy.lark@wrenloans.example", "Cy", "Lark", "Head of Partnerships", status="accept_all")]})
    out = find_contacts(store, client=hunter, apollo=apollo)
    assert out["people"] == 2
    assert ("match", "a4") not in apollo.calls and ("match", "a5") not in apollo.calls  # only the best tiers paid for
    people = {p.name: p for p in store.s.scalars(select(m.Person).where(m.Person.organisation_id == org.id))}
    assert "Hal Raven" not in people  # Apollo places him at a look-alike company in another market
    cy, gil = people["Cy Lark"], people["Gil Owl"]
    assert cy.source.startswith("Apollo + Hunter") and cy.email_status == "valid"   # Apollo's verified email wins
    assert cy.verification == "verified" and cy.linkedin_url.endswith("cy-lark-example")
    assert gil.email is None and gil.email_status is None and gil.verification == "unverified"  # one source, no email
    # the next run asks Hunter's finder for Gil's email
    hunter2 = FakeHunter(finder={("Gil", "Owl"): {"email": "gil@wrenloans.example", "verification": {"status": "valid"}}})
    assert find_contacts(store, client=hunter2, apollo=FakeApollo([], {}))["emails_found"] == 1


def test_apollo_budget_stop_and_ended_roles(store):
    from ecosystem.budget import BudgetExceeded
    org = _prospect(store)

    class Broke(FakeApollo):
        def match(self, pid):
            if pid == "b2":
                raise BudgetExceeded("apollo budget reached")
            return super().match(pid)
    apollo = Broke([{"id": "b1", "first_name": "Kit", "title": "CMO"},
                    {"id": "b2", "first_name": "Lu", "title": "Head of Marketing"}],
                   {"b1": _apollo_person("b1", "Kit", "Moss", "CMO", "kit@wrenloans.example", current=False)})
    out = find_contacts(store, client=FakeHunter(), apollo=apollo)
    assert out["looked_up"] == 1 and out["people"] == 0  # Kit has left; the budget stopped the second lookup
    run = store.s.scalar(select(m.JobRun).where(m.JobRun.job == "contacts").order_by(m.JobRun.id.desc()))
    assert run.status == "done" and any("Apollo budget" in e["message"] for e in run.errors)


def test_apollo_client_is_read_only_and_budgeted(session):
    import httpx
    import pytest
    from ecosystem import budget
    from ecosystem.sources.apollo import ApolloClient, ApolloError
    seen = []

    def handler(req):
        seen.append((req.method, req.url.path, req.headers.get("x-api-key")))
        return httpx.Response(200, json={"person": {"id": "p1"}, "people": [], "healthy": True})
    c = ApolloClient(session, api_key="test-key", http=httpx.Client(transport=httpx.MockTransport(handler)))
    with pytest.raises(ApolloError):
        c._call("POST", "contacts", {"first_name": "x"})            # writes are never allowed
    c.search_people("wrenloans.example")                              # free
    with pytest.raises(budget.BudgetExceeded):
        c.match("p1")                                                 # no Apollo budget set yet: nothing spent
    budget.set_limit(session, "apollo", 10, "test")
    c.match("p1")
    assert seen[0] == ("POST", "/api/v1/mixed_people/api_search", "test-key") and len(seen) == 2
    assert budget.used(session, "apollo") == 1.0


def test_button_finds_more_people_at_outreach_stage_without_duplicates(store):
    org = _prospect(store, "Finch Credit", "finchcredit.example")
    store.set_our_relationship(org.id, role="buyer", status="outreach", source="manual")
    store.s.add(m.Person(id=store._entity("person"), organisation_id=org.id, name="Al Moth", title="Vice President",
                         email="al.moth@finchcredit.example", source="ClickUp", do_not_contact=False))
    live = _prospect(store, "Heron Loans", "heronloans.example")
    store.set_our_relationship(live.id, role="buyer", status="live", source="manual")
    store.s.flush()
    hunter = FakeHunter({"finchcredit.example": [
        _email("al.moth@finchcredit.example", "Al", "Moth", "Vice President"),
        _email("di.wren@finchcredit.example", "Di", "Wren", "Head of Marketing")]})
    # the weekly job leaves pipeline companies alone
    assert find_contacts(store, client=hunter)["looked_up"] == 0
    # the button looks for more at an outreach-stage company and skips the person already on file
    out = find_contacts(store, org_ids=[org.id, live.id], client=hunter)
    assert out["looked_up"] == 1 and out["skipped"] == [live.id]
    names = sorted(p.name for p in store.s.scalars(select(m.Person).where(m.Person.organisation_id == org.id)))
    assert names == ["Al Moth", "Di Wren"]


def test_assistants_excluded_and_combined_operations_roles_kept():
    from ecosystem.contacts import tier_of
    assert tier_of("Executive Assistant to Chief Executive Officer")[0] == 0
    assert tier_of("Director of Underwriting, Compliance and Operations")[0] == 3
    assert tier_of("Chief Compliance Officer")[0] == 0
