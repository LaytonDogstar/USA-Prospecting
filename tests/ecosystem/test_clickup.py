"""ClickUp pipeline export → relationships, people and notes. Made-up companies only."""
import csv

from sqlalchemy import select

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
    assert p.email == "ada@heronlending.example" and p.source.startswith("ClickUp") and p.role_category == "growth_cmo"
    notes = store.s.scalar(select(m.Claim).where(m.Claim.attribute == "pipeline_notes"))
    assert "First outreach" in notes.value["value"]
    # anything with a stage is held back from research and contacts targets
    from ecosystem.research import pilot_targets
    assert known.id not in {o.id for o in pilot_targets(store.s, 50)}
    assert import_clickup(store, path) == {"skipped": "already imported"}
