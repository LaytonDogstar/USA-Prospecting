"""The team's ClickUp sales pipeline (CSV export in the map's own column format) → who we are already working.

Every card's pipeline stage becomes the organisation's `our_relationship` (source "clickup"), so anything the team is
working is held back from the cold lists, research targets and the contacts job, exactly like a partner:

    active → live · negotiate → contracting · 1st contact → in_talks · outreach → outreach (contacted, no reply yet)
    lead → prospect · inactive → paused · disengaged → parked

The card's contact becomes a person (source "ClickUp"), its comments a `pipeline_notes` fact, and stage / priority /
company type / task link are kept as facts with the ClickUp task as their source. A card that matches an organisation
on the map (by the map id in the file, else by website, else by exact name in its market) updates it; the rest are
added (Australian when the website is .au). Several cards for one organisation (brands under one owner) keep the
most advanced stage. Re-importing a newer export updates stages; organisations no longer in ClickUp are left as they are.
"""
import csv
import re
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from . import models as m
from .importers import begin
from .normalise import norm_domain
from .store import Store

METHOD = "import:clickup:v1"
HEADER_KEYS = {"pipeline stage", "clickup task id", "match to agent"}
STAGE_STATUS = {"active": "live", "negotiate": "contracting", "1st contact": "in_talks", "outreach": "outreach",
                "lead": "prospect", "inactive": "paused", "disengaged": "parked"}
# most advanced first: when several cards point at one organisation, the furthest stage wins
STAGE_ORDER = ["active", "negotiate", "1st contact", "outreach", "lead", "inactive", "disengaged"]
TYPE_ROLES = {
    "Tribal": "lender_tribal", "State-licensed": "lender_state_licensed", "Bank-partner": "lender_bank_partner",
    "CAB/CSO": "lender_cab_cso", "Servicer": "servicer", "Debt relief (offer-wall buyer)": "debt_relief",
    "Lead network / pingtree": "lead_network_pingtree", "Connector brand": "connector_brand",
    "Comparison / offer wall": "comparison_offer_wall", "Content affiliate": "content_affiliate",
    "Affiliate / CPA network": "affiliate_cpa_network", "Fintech / decline source": "fintech_decline_source",
    "Sponsor bank": "sponsor_bank",
}


def is_clickup_file(path: Path) -> bool:
    try:
        header = path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()[0].lower()
    except Exception:
        return False
    return HEADER_KEYS <= {c.strip().strip('"') for c in header.split(",")}


def _relationship_role(types: list[str], file_kind: str) -> str:
    if "Lead network / pingtree" in types:
        return "network"
    if file_kind == "supply" and any(t in types for t in ("Comparison / offer wall", "Connector brand")):
        return "supplier"
    return "buyer"


def _market(domain: str | None) -> str:
    return "AU" if domain and domain.endswith(".au") else "US"


def import_clickup(store: Store, path: Path) -> dict:
    f = begin(store, path, "clickup_pipeline")
    if f is None:
        return {"skipped": "already imported"}
    s = store.s
    rows = list(csv.DictReader(open(path, newline="", encoding="utf-8-sig")))
    file_kind = "supply" if rows and "supply value" in rows[0] else "lenders"
    counts = {"rows": len(rows), "matched": 0, "created": 0, "relationships": 0, "people": 0, "by_status": {}}
    home_market = store.market
    best: dict[int, tuple[int, dict]] = {}  # org id -> (stage rank, row) for the relationship
    try:
        for i, r in enumerate(rows, start=2):
            stage = (r.get("pipeline stage") or "").strip().lower()
            if stage not in STAGE_STATUS:
                continue
            domain = norm_domain(r.get("domain"))
            name = (r.get("name") or "").strip()
            if not name:
                continue
            store.market = _market(domain)
            src = m.Source(source_type="manual", url=(r.get("clickup url") or None),
                           title=f"ClickUp: {name} ({path.name}, row {i})", import_file_id=f.id, sheet=path.name,
                           row_number=i, retrieved_at=datetime.now(timezone.utc))
            s.add(src)
            s.flush()
            org = None
            if (r.get("id") or "").strip().isdigit():
                org = s.get(m.Organisation, int(r["id"]))
                org = store.org(org.id) if org is not None else None
            if org is None and domain:
                owner = store.domain_owner(domain)
                org = store.org(owner) if owner else None
            if org is None:
                org, how = store.resolve(name, [domain] if domain else [], strict=True)
                counts["created" if how.startswith("created") else "matched"] += 1
            else:
                counts["matched"] += 1
            store.market = org.market  # a card matched to an existing record follows that record's market
            store.add_alias(org.id, name)
            if domain:
                store.add_domain(org.id, domain, primary=not s.scalar(
                    select(m.Domain.id).where(m.Domain.organisation_id == org.id).limit(1)))
            types = [t.strip() for t in (r.get("types") or "").split(",") if t.strip()]

            def C(attr, value, confidence="high"):
                return store.claim(org.id, attr, value, src, confidence=confidence, method=METHOD)
            c = C("clickup_pipeline", {"stage": stage, "priority": r.get("priority") or None,
                                       "company_type": r.get("clickup company type") or None,
                                       "parent_company": r.get("parent company") or None,
                                       "task": r.get("clickup task id") or None, "url": r.get("clickup url") or None,
                                       "last_updated": r.get("last updated") or None})
            for t in types:
                if t in TYPE_ROLES and not s.scalar(select(m.OrgRole.id).where(
                        m.OrgRole.organisation_id == org.id, m.OrgRole.role == TYPE_ROLES[t])):
                    store.role(org.id, TYPE_ROLES[t], c)
            if (r.get("comments (oldest first)") or "").strip():
                C("pipeline_notes", {"value": r["comments (oldest first)"].strip()[:20000],
                                     "comments": int(r.get("comment count") or 0) if (r.get("comment count") or "").isdigit() else None,
                                     "latest": r.get("latest comment date") or None}, "medium")
            person = (r.get("contact name") or "").strip()
            if person and not s.scalar(select(m.Person.id).where(m.Person.organisation_id == org.id,
                                                                 m.Person.name == person)):
                from .contacts import rank_title
                email = (r.get("email") or "").strip() or None
                li = (r.get("linkedin") or "").strip()
                s.add(m.Person(id=store._entity("person"), organisation_id=org.id, name=person[:200],
                               title=(r.get("role") or "").strip() or None,
                               role_category=rank_title(r.get("role"))[1], email=email,
                               email_status="unknown" if email else "none",
                               linkedin_url=li if li.startswith("https://") else None,
                               source=f"ClickUp ({r.get('clickup url') or 'pipeline'})",
                               last_verified_at=datetime.now(timezone.utc), do_not_contact=False))
                s.flush()
                counts["people"] += 1
            rank = STAGE_ORDER.index(stage)
            if org.id not in best or rank < best[org.id][0]:
                best[org.id] = (rank, {**r, "_types": types, "_market": org.market})
        for oid, (rank, r) in best.items():
            stage = STAGE_ORDER[rank]
            status = STAGE_STATUS[stage]
            store.market = r["_market"]
            current = s.scalar(select(m.OurRelationship).where(m.OurRelationship.organisation_id == oid))
            role = current.role if current else _relationship_role(r["_types"], file_kind)
            store.set_our_relationship(
                oid, role=role, status=status, source="clickup", needs_confirmation=False,
                notes=f"ClickUp stage '{stage}' ({r.get('priority') or 'no'} priority), {r.get('clickup url') or ''}".strip())
            counts["relationships"] += 1
            counts["by_status"][status] = counts["by_status"].get(status, 0) + 1
    finally:
        store.market = home_market
    f.row_counts = counts
    return counts
