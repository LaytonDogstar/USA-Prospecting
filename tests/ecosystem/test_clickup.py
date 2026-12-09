"""ClickUp pipeline export → relationships, people and notes. Made-up companies only."""
import csv

from sqlalchemy import func, select

from ecosystem import models as m
from ecosystem.clickup import import_clickup
from ecosystem.importers import detect_kind

COLS = ["id", "name", "domain", "types", "owner group", "tier", "buyer value", "lead-buying strength", "spreadsheet score",
        "max loan", "states", "complaints 12m (CFPB / ASIC IDR)", "organic visits/mo", "paid search $/mo",
        "our relationship", "compliance status", "compliance flags", "lifecycle", "pipeline stage", "priority",
        "contact name", "role", "email", "linkedin", "clickup company type", "parent company", "date created",
        "last updated", "comment count", "latest comment date", "comments (oldest first)", "clickup task id",
        "clickup url", "match to agent", "review notes"]


def _row(**kw):
    base = {c: "" for c in COLS}
    base.update(kw)
    return [base[c] for c in COLS]


def _file(tmp_path, rows):
    path = tmp_path / "ClickUp_Lenders_AgentFormat.csv"
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        w = csv.writer(fh)
        w.writerow(COLS)
        w.writerows(rows)
    return path


def test_clickup_sets_relationships_people_and_notes(store, tmp_path):
    known = store.new_org("Heron Lending")
    store.s.flush()
    store.add_domain(known.id, "heronlending.example", primary=True)
    store.set_our_relationship(known.id, role="buyer", status="live", source="seed")
    path = _file(tmp_path, [
        _row(id=str(known.id), name="Heron Lending", domain="heronlending.example", types="State-licensed",
             **{"pipeline stage": "outreach", "priority": "High", "contact name": "Ada Finch", "role": "VP Marketing",
                "email": "ada@heronlending.example", "clickup url": "https://app.clickup.com/t/abc1",
                "clickup task id": "abc1", "comments (oldest first)": "[2026-10-01 09:00] First outreach",
                "comment count": "1", "match to agent": "lenders #1"}),
        _row(name="Kite Cash", domain="kitecash.example", types="Tribal",
             **{"pipeline stage": "active", "contact name": "Bo Teal", "role": "Affiliate Manager",
                "clickup task id": "abc2", "match to agent": "no match"}),
        _row(name="Kite Cash Again", domain="kitecash.example", types="Tribal",
             **{"pipeline stage": "lead", "clickup task id": "abc3", "match to agent": "no match"}),
        _row(name="Wombat Loans", domain="wombatloans.example.com.au", types="State-licensed",
             **{"pipeline stage": "negotiate", "clickup task id": "abc4", "match to agent": "no match"}),
    ])
    assert detect_kind(path) == "clickup_pipeline"
    out = import_clickup(store, path)
    assert out["relationships"] == 3 and out["created"] >= 2
    rel = {store.org(r.organisation_id).display_name: r for r in store.s.scalars(select(m.OurRelationship))}
    assert rel["Heron Lending"].status == "outreach" and rel["Heron Lending"].source == "clickup"  # ClickUp wins
    assert rel["Kite Cash"].status == "live"  # two cards, the furthest stage wins
    wombat = store.s.scalar(select(m.Organisation).where(m.Organisation.display_name == "Wombat Loans"))
    assert wombat.market == "AU" and rel["Wombat Loans"].status == "contracting"
    p = store.s.scalar(select(m.Person).where(m.Person.name == "Ada Finch"))
    assert p.email == "ada@heronlending.example" and p.source.startswith("ClickUp") and p.role_category == "senior_marketing"
    notes = store.s.scalar(select(m.Claim).where(m.Claim.attribute == "pipeline_notes"))
    assert "First outreach" in notes.value["value"]
    # anything with a stage is held back from research and contacts targets
    from ecosystem.research import pilot_targets
    assert known.id not in {o.id for o in pilot_targets(store.s, 50)}
    assert import_clickup(store, path) == {"skipped": "already imported"}


class FakeClickUp:
    def __init__(self, tasks, comments=None):
        self.tasks, self.comment_map, self.comment_calls = tasks, comments or {}, []

    def list_tasks(self, list_id):
        return list(self.tasks)

    def comments(self, task_id):
        self.comment_calls.append(task_id)
        return self.comment_map.get(task_id, [])


def _task(tid, name, status, website=None, ctype=None, updated="1790000000000", parent=None, contact=None, role=None):
    fields = [{"name": "WEBSITE", "value": website}, {"name": "COMPANY TYPE", "value": ctype},
              {"name": "CONTACT NAME", "value": contact}, {"name": "ROLE", "value": role},
              {"name": "COMPANY", "value": "Partnership Development"}]
    return {"id": tid, "name": name, "status": {"status": status, "type": "closed" if status == "active" else "custom"},
            "url": f"https://app.clickup.com/t/{tid}", "date_updated": updated, "parent": parent,
            "priority": {"priority": "high"}, "custom_fields": [f for f in fields if f["value"]]}


def test_sync_reads_api_updates_only_changes_and_flags_missing(store):
    from ecosystem.clickup import sync_clickup
    known = store.new_org("Heron Lending")
    store.s.flush()
    store.add_domain(known.id, "heronlending.example", primary=True)
    api = FakeClickUp([
        _task("t1", "Heron Lending", "1st contact", "https://www.heronlending.example/", "Direct Lender",
              contact="Ada Finch", role="VP Marketing"),
        _task("t0", "Teal Group", "active", "http://tealgroup.example", "Affiliate Marketplace"),
        _task("t2", "Teal Cash", "active", "http://tealcash.example", "Tribal Lender", parent="t0"),
        _task("t3", "Gull Leads", "lead", "gullleads.example", "Affilate Marketplace"),
    ], comments={"t1": [{"date": "1789000000000", "comment_text": "Sent intro deck"}]})
    out = sync_clickup(store, client=api, list_ids=["L1"])
    assert out["tasks"] == 4 and out["created"] == 3 and out["matched"] == 1
    rel = {store.org(r.organisation_id).display_name: r for r in store.s.scalars(select(m.OurRelationship))}
    assert rel["Heron Lending"].status == "in_talks" and rel["Heron Lending"].role == "buyer"
    assert rel["Teal Cash"].status == "live" and rel["Gull Leads"].role == "network"
    teal = store.s.scalar(select(m.Organisation).where(m.Organisation.display_name == "Teal Cash"))
    assert {r.role for r in store.s.scalars(select(m.OrgRole).where(m.OrgRole.organisation_id == teal.id))} == {"lender_tribal"}
    # a matched company keeps its own roles: ClickUp's free-text type only types new records
    assert not store.s.scalars(select(m.OrgRole).where(m.OrgRole.organisation_id == known.id)).all()
    pc = store.s.scalars(select(m.Claim).where(m.Claim.attribute == "clickup_pipeline", m.Claim.entity_id == teal.id)).all()
    assert pc[-1].value["parent_company"] == "Teal Group"
    notes = store.s.scalar(select(m.Claim).where(m.Claim.attribute == "pipeline_notes", m.Claim.entity_id == known.id))
    assert "Sent intro deck" in notes.value["value"] and notes.value["comments"] == 1
    # next day: nothing changed except t1 moving on; t3 deleted in ClickUp
    api2 = FakeClickUp([_task("t1", "Heron Lending", "negotiate", "heronlending.example", updated="1790000500000"),
                        api.tasks[1], api.tasks[2]])
    claims_before = store.s.scalar(select(func.count()).select_from(m.Claim))
    out2 = sync_clickup(store, client=api2, list_ids=["L1"])
    assert api2.comment_calls == ["t1"] and out2["unchanged"] == 2 and out2["missing"] == 1
    assert store.s.scalar(select(func.count()).select_from(m.Claim)) - claims_before == 1  # only t1's new stage
    store.s.refresh(rel["Heron Lending"])
    assert rel["Heron Lending"].status == "contracting"
    gull = store.s.scalar(select(m.Organisation).where(m.Organisation.display_name == "Gull Leads"))
    flag = store.s.scalar(select(m.ReviewItem).where(m.ReviewItem.dedupe_key == "clickup_missing:t3"))
    assert flag.entity_ids == [gull.id] and rel["Gull Leads"].status == "prospect"  # left as it was
    # a person's hand edit stands while the card doesn't move
    store.set_our_relationship(teal.id, role="buyer", status="paused", source="manual")
    sync_clickup(store, client=api2, list_ids=["L1"])
    assert store.s.scalar(select(m.OurRelationship.status).where(m.OurRelationship.organisation_id == teal.id)) == "paused"
