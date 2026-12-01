"""The team's ClickUp sales pipeline → who we are already working.

Two ways in, one code path (`apply_cards`):
- `import_clickup`: a CSV export in the map's own column format (Admin → Imports).
- `sync_clickup`: the ClickUp API, daily (schedule "clickup_sync", needs CLICKUP_API_TOKEN). Reads every task of the
  pipeline list (CLICKUP_LIST_IDS, comma-separated), open and closed (ClickUp files "active" partners as closed).

Every card's pipeline stage becomes the organisation's `our_relationship` (source "clickup"), so anything the team is
working is held back from the cold lists, research targets and the contacts job, exactly like a partner:

    active → live · negotiate → contracting · 1st contact → in_talks · outreach → outreach (contacted, no reply yet)
    lead → prospect · inactive → paused · disengaged → parked

The card's contact becomes a person (source "ClickUp"), its comments a `pipeline_notes` fact, and stage / priority /
company type / parent card / task link a `clickup_pipeline` fact with the ClickUp task as its source. A card matches an
organisation by its ClickUp task id (from an earlier import or sync), else the map id in a CSV, else its website, else
its exact name in its market; the rest are added (Australian when the website is .au). Several cards for one
organisation (brands under one owner) keep the most advanced stage.

The sync only rewrites a card when ClickUp says it changed. ClickUp wins over the map's relationship, except where a
person edited the relationship by hand and the card hasn't moved since. A card that disappears from ClickUp (deleted
or archived) leaves the organisation as it is and opens a 'manual_check' card for a person.
"""
import csv
import os
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select, text

from . import models as m
from .importers import begin
from .normalise import norm_domain
from .store import Store

METHOD = "import:clickup:v1"
SYNC_METHOD = "clickup:sync:v1"
DEFAULT_LIST_IDS = "901218041070"  # the "CLE Prospecting Pipeline" list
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
SUPPLY_TYPES = {"Lead network / pingtree", "Connector brand", "Comparison / offer wall", "Content affiliate",
                "Affiliate / CPA network", "Fintech / decline source"}
# ClickUp's free-text COMPANY TYPE (typos included) → the map's type; used only for organisations the sync creates
COMPANY_TYPES = {
    "direct lender": "State-licensed", "storefront chain": "State-licensed", "storefrone chain": "State-licensed",
    "tribal lender": "Tribal", "debt consolidation": "Debt relief (offer-wall buyer)", "sponsor bank": "Sponsor bank",
    "affiliate marketplace": "Lead network / pingtree", "affilate marketplace": "Lead network / pingtree",
    "marketplace": "Comparison / offer wall", "consumer front door": "Comparison / offer wall",
    "neo bank": "Fintech / decline source", "cash advance": "Fintech / decline source",
    "cash advance/ ewa": "Fintech / decline source", "declined traffic": "Fintech / decline source",
    "bnlp": "Fintech / decline source", "bnpl": "Fintech / decline source",
}


def is_clickup_file(path: Path) -> bool:
    try:
        header = path.read_text(encoding="utf-8-sig", errors="ignore").splitlines()[0].lower()
    except Exception:
        return False
    return HEADER_KEYS <= {c.strip().strip('"') for c in header.split(",")}


def _relationship_role(types: list[str], kind: str) -> str:
    if "Lead network / pingtree" in types:
        return "network"
    if kind == "supply" or any(t in SUPPLY_TYPES for t in types):
        return "supplier"
    return "buyer"


def _market(domain: str | None) -> str:
    return "AU" if domain and domain.endswith(".au") else "US"


def task_orgs(s) -> dict[str, int]:
    """ClickUp task id → organisation, from the latest clickup_pipeline fact of each task."""
    rows = s.execute(text("""
        SELECT DISTINCT ON (c.value->>'task') c.value->>'task', c.entity_id
        FROM claim c JOIN organisation o ON o.id = c.entity_id
        WHERE c.attribute = 'clickup_pipeline' AND c.value->>'task' IS NOT NULL AND o.lifecycle <> 'merged'
        ORDER BY c.value->>'task', c.id DESC"""))
    return {t: oid for t, oid in rows}


def _last_seen(s) -> dict[str, str | None]:
    """ClickUp task id → the date_updated recorded by the last sync (None for CSV imports)."""
    rows = s.execute(text("""
        SELECT DISTINCT ON (value->>'task') value->>'task', value->>'updated_ms'
        FROM claim WHERE attribute = 'clickup_pipeline' AND value->>'task' IS NOT NULL
        ORDER BY value->>'task', id DESC"""))
    return {t: u for t, u in rows}


def apply_cards(store: Store, cards: list[dict], *, method: str, import_file_id: int | None = None,
                sheet: str | None = None) -> dict:
    """Write pipeline cards. Each card: name, domain, stage, task, url, kind (lenders / supply), types, map_id,
    priority, company_type, parent, contact, role, email, linkedin, comments, comment_count, latest_comment,
    last_updated, updated_ms, row, changed (False = only its stage counts toward the relationship), types_new_only."""
    s = store.s
    counts = {"cards": len(cards), "matched": 0, "created": 0, "unchanged": 0, "relationships": 0, "people": 0,
              "by_status": {}}
    home_market = store.market
    by_task = task_orgs(s)
    best: dict[int, tuple[int, dict]] = {}
    moved: set[int] = set()  # organisations with a card that changed in this run
    try:
        for card in cards:
            stage, name = card["stage"], card["name"]
            domain = card.get("domain")
            org = None
            if card.get("task") and card["task"] in by_task:
                org = store.org(by_task[card["task"]])
            if org is None and card.get("map_id"):
                found = s.get(m.Organisation, card["map_id"])
                org = store.org(found.id) if found is not None else None
            if not card.get("changed", True):
                if org is not None:  # nothing new on the card: it still counts toward the stage
                    counts["unchanged"] += 1
                    rank = STAGE_ORDER.index(stage)
                    if org.id not in best or rank < best[org.id][0]:
                        best[org.id] = (rank, {**card, "_market": org.market})
                    continue
            store.market = _market(domain)
            if org is None and domain:
                owner = store.domain_owner(domain)
                org = store.org(owner) if owner else None
            created = False
            if org is None:
                org, how = store.resolve(name, [domain] if domain else [], strict=True)
                created = how.startswith("created")
            counts["created" if created else "matched"] += 1
            moved.add(org.id)
            store.market = org.market  # a card matched to an existing record follows that record's market
            src = m.Source(source_type="manual", url=card.get("url") or None,
                           title=f"ClickUp: {name}" + (f" ({sheet}, row {card['row']})" if sheet else " (API sync)"),
                           import_file_id=import_file_id, sheet=sheet, row_number=card.get("row"),
                           retrieved_at=datetime.now(timezone.utc))
            s.add(src)
            s.flush()
            store.add_alias(org.id, name)
            if domain:
                store.add_domain(org.id, domain, primary=not s.scalar(
                    select(m.Domain.id).where(m.Domain.organisation_id == org.id).limit(1)))

            def C(attr, value, confidence="high"):
                return store.claim(org.id, attr, value, src, confidence=confidence, method=method)
            c = C("clickup_pipeline", {"stage": stage, "priority": card.get("priority") or None,
                                       "company_type": card.get("company_type") or None,
                                       "parent_company": card.get("parent") or None, "task": card.get("task") or None,
                                       "url": card.get("url") or None, "last_updated": card.get("last_updated") or None,
                                       "updated_ms": card.get("updated_ms") or None})
            if card.get("task"):
                by_task[card["task"]] = org.id
            types = card.get("types") or []
            if created or not card.get("types_new_only"):
                for t in types:
                    if t in TYPE_ROLES and not s.scalar(select(m.OrgRole.id).where(
                            m.OrgRole.organisation_id == org.id, m.OrgRole.role == TYPE_ROLES[t])):
                        store.role(org.id, TYPE_ROLES[t], c)
            if (card.get("comments") or "").strip():
                C("pipeline_notes", {"value": card["comments"].strip()[:20000], "comments": card.get("comment_count"),
                                     "latest": card.get("latest_comment") or None}, "medium")
            person = (card.get("contact") or "").strip()
            if person and not s.scalar(select(m.Person.id).where(m.Person.organisation_id == org.id,
                                                                 m.Person.name == person)):
                from .contacts import rank_title
                email = (card.get("email") or "").strip() or None
                li = (card.get("linkedin") or "").strip()
                s.add(m.Person(id=store._entity("person"), organisation_id=org.id, name=person[:200],
                               title=(card.get("role") or "").strip() or None,
                               role_category=rank_title(card.get("role"))[1], email=email,
                               email_status="unknown" if email else "none",
                               linkedin_url=li if li.startswith("https://") else None,
                               source=f"ClickUp ({card.get('url') or 'pipeline'})",
                               last_verified_at=datetime.now(timezone.utc), do_not_contact=False))
                s.flush()
                counts["people"] += 1
            rank = STAGE_ORDER.index(stage)
            if org.id not in best or rank < best[org.id][0]:
                best[org.id] = (rank, {**card, "_market": org.market})
        for oid, (rank, card) in best.items():
            stage = STAGE_ORDER[rank]
            status = STAGE_STATUS[stage]
            counts["by_status"][status] = counts["by_status"].get(status, 0) + 1
            current = s.scalar(select(m.OurRelationship).where(m.OurRelationship.organisation_id == oid))
            if current is not None and current.status == status and current.source == "clickup":
                continue
            if current is not None and current.source == "manual" and oid not in moved:
                continue  # a person's edit stands until the card moves in ClickUp
            store.market = card["_market"]
            role = current.role if current else _relationship_role(card.get("types") or [], card.get("kind", "lenders"))
            store.set_our_relationship(
                oid, role=role, status=status, source="clickup", needs_confirmation=False,
                notes=f"ClickUp stage '{stage}' ({card.get('priority') or 'no'} priority), {card.get('url') or ''}".strip())
            counts["relationships"] += 1
    finally:
        store.market = home_market
    return counts


# ---------------------------------------------------------------- CSV export
def import_clickup(store: Store, path: Path) -> dict:
    f = begin(store, path, "clickup_pipeline")
    if f is None:
        return {"skipped": "already imported"}
    rows = list(csv.DictReader(open(path, newline="", encoding="utf-8-sig")))
    kind = "supply" if rows and "supply value" in rows[0] else "lenders"
    cards = []
    for i, r in enumerate(rows, start=2):
        stage = (r.get("pipeline stage") or "").strip().lower()
        name = (r.get("name") or "").strip()
        if stage not in STAGE_STATUS or not name:
            continue
        cc = (r.get("comment count") or "").strip()
        cards.append({
            "name": name, "domain": norm_domain(r.get("domain")), "stage": stage, "kind": kind, "row": i,
            "map_id": int(r["id"]) if (r.get("id") or "").strip().isdigit() else None,
            "types": [t.strip() for t in (r.get("types") or "").split(",") if t.strip()],
            "priority": r.get("priority") or None, "company_type": r.get("clickup company type") or None,
            "parent": r.get("parent company") or None, "contact": r.get("contact name"), "role": r.get("role"),
            "email": r.get("email"), "linkedin": r.get("linkedin"), "comments": r.get("comments (oldest first)"),
            "comment_count": int(cc) if cc.isdigit() else None, "latest_comment": r.get("latest comment date"),
            "last_updated": r.get("last updated") or None, "task": (r.get("clickup task id") or "").strip() or None,
            "url": r.get("clickup url") or None})
    counts = apply_cards(store, cards, method=METHOD, import_file_id=f.id, sheet=path.name)
    counts["rows"] = len(rows)
    f.row_counts = counts
    return counts


# ---------------------------------------------------------------- API sync
def _field(task: dict, name: str) -> str | None:
    for fld in task.get("custom_fields") or []:
        if (fld.get("name") or "").strip().upper() == name and fld.get("value") not in (None, ""):
            return str(fld["value"]).strip()
    return None


def _date(ms) -> str | None:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        return None


def _comment_text(comments: list[dict]) -> tuple[str, str | None, int]:
    """Oldest first, '[YYYY-MM-DD HH:MM] text' per comment, like the CSV export."""
    lines, latest = [], None
    for cm in sorted(comments, key=lambda c: int(c.get("date") or 0)):
        when = datetime.fromtimestamp(int(cm.get("date") or 0) / 1000, timezone.utc)
        body = (cm.get("comment_text") or "").strip()
        if body:
            lines.append(f"[{when:%Y-%m-%d %H:%M}] {body}")
            latest = f"{when:%Y-%m-%d}"
    return "\n".join(lines), latest, len(lines)


def task_to_card(task: dict, parents: dict[str, str]) -> dict | None:
    stage = ((task.get("status") or {}).get("status") if isinstance(task.get("status"), dict)
             else task.get("status") or "").strip().lower()
    name = (task.get("name") or "").strip()
    if stage not in STAGE_STATUS or not name:
        return None
    ctype = _field(task, "COMPANY TYPE")
    mapped = COMPANY_TYPES.get((ctype or "").strip().lower())
    prio = task.get("priority")
    return {
        "name": name, "domain": norm_domain(_field(task, "WEBSITE")), "stage": stage, "task": task.get("id"),
        "url": task.get("url"), "types": [mapped] if mapped else [], "types_new_only": True,
        "kind": "supply" if mapped in SUPPLY_TYPES else "lenders",
        "priority": (prio.get("priority") if isinstance(prio, dict) else prio) or None, "company_type": ctype,
        "parent": parents.get(task.get("parent") or ""), "contact": _field(task, "CONTACT NAME"),
        "role": _field(task, "ROLE"), "email": _field(task, "EMAIL"), "linkedin": _field(task, "LINKEDIN"),
        "last_updated": _date(task.get("date_updated")), "updated_ms": str(task.get("date_updated") or "") or None}


def sync_clickup(store: Store, client=None, list_ids: list[str] | None = None) -> dict:
    """Read the pipeline list(s) from ClickUp and update relationships, people and notes. Free."""
    from .jobs import job
    from .sources.clickup import ClickUpClient
    s = store.s
    ids = list_ids or [x.strip() for x in os.environ.get("CLICKUP_LIST_IDS", DEFAULT_LIST_IDS).split(",") if x.strip()]
    with job(s, "clickup_sync", {"lists": ids}, store.actor) as ctx:
        client = client or ClickUpClient()
        tasks = [t for lid in ids for t in client.list_tasks(lid)]
        parents = {t["id"]: (t.get("name") or "").strip() for t in tasks}
        seen = _last_seen(s)
        cards = []
        for t in tasks:
            card = task_to_card(t, parents)
            if card is None:
                continue
            card["changed"] = seen.get(card["task"]) != card["updated_ms"] or card["task"] not in seen
            if card["changed"]:
                try:
                    card["comments"], card["latest_comment"], card["comment_count"] = _comment_text(
                        client.comments(card["task"]))
                except Exception as e:  # comments are a nice-to-have: keep the stage
                    ctx.error(f"comments for {card['task']}: {e}")
            cards.append(card)
        out = apply_cards(store, cards, method=SYNC_METHOD)
        ctx.wrote(out["matched"] + out["created"])
        # cards that have gone from ClickUp: a person checks, nothing is dropped silently
        known = task_orgs(s)
        live = {t["id"] for t in tasks}
        missing = [tid for tid in known if tid not in live]
        out["missing"] = 0
        if tasks and len(missing) <= max(10, len(known) // 2):  # a near-empty answer is an API problem, not deletions
            for tid in missing:
                org = s.get(m.Organisation, known[tid])
                store.review("manual_check", f"clickup_missing:{tid}",
                             f"No longer in ClickUp: {org.display_name} (task {tid}). Deleted, archived or moved? "
                             "Check its relationship", [org.id], {"task": tid, "reason": "clickup_missing"})
                out["missing"] += 1
        elif missing:
            ctx.error(f"{len(missing)} of {len(known)} known ClickUp cards were missing: not flagged (check the list)")
        out["tasks"] = len(tasks)
        ctx.run.args = {**ctx.run.args, "result": out}
    return out
