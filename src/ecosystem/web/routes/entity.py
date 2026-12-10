"""Entity page, evidence drawer and source pages, plus the edits made from the entity page."""
import os
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select, text, or_, and_
from sqlalchemy.orm import Session

from ... import models as m
from ..deps import require_market, admin_user, reviewer_user, current_user, flash, get_db, render, store_for
from ..views import ROLE_LABELS

router = APIRouter()

# Facts shown in the profile block, in this order. Everything else is under "All facts".
PROFILE = [
    ("description", "What it is"), ("why_it_fits", "Why it fits"), ("traffic_category", "Traffic category"),
    ("priority", "Priority (traffic file)"), ("lender_type_text", "Lender type"), ("products_text", "Products"),
    ("loan_range_text", "Loan range"), ("states_text", "States"), ("online_or_branch_text", "Online / branch"),
    ("segment_text", "Segment"), ("operator_group", "Operator group"), ("tribe", "Tribe"),
    ("parent_servicer_text", "Parent / servicer"), ("lead_buying_evidence", "Lead-buying evidence"),
    ("appears_on_partner_lists", "Appears on partner / consent lists"),
    ("partner_lists_named", "On lead-gen partner lists"), ("affiliate_programme", "Affiliate programme"),
    ("disclosed_acquisition_data", "Disclosed acquisition data"), ("lead_acquisition_hiring", "Acquisition hiring"),
    ("conferences", "Conferences"), ("evidence", "Evidence"), ("how_to_work_with", "How to work with them"),
    ("notes_risk", "Notes / risk"), ("roles_to_approach", "Roles to approach"),
]
HIDDEN = {"brand", "domain", "declared_domain", "role", "website"}
METRIC_LABELS = {
    "cfpb_complaints_12m": "CFPB complaints (12m)", "idr_complaints_12m": "Complaints (12m, ASIC IDR data)",
    "idr_complaints_sacc_12m": "… small amount credit contracts", "idr_complaints_personal_loans_12m": "… personal loans",
    "idr_complaints_bnpl_12m": "… buy now, pay later", "idr_complaints_debt_management_12m": "… debt management / credit repair",
    "idr_complaints_lines_of_credit_12m": "… lines of credit / overdrafts", "cfpb_complaints_installment_12m": "… installment",
    "cfpb_complaints_payday_12m": "… payday", "cfpb_complaints_loc_12m": "… line of credit",
    "ahrefs_organic_visits": "Organic visits / month (Ahrefs)", "ahrefs_paid_spend_usd": "Paid search $ / month (Ahrefs)",
}


def _org_or_404(db: Session, org_id: int, request: Request | None = None) -> m.Organisation:
    org = db.get(m.Organisation, org_id)
    if org is None:
        raise HTTPException(404, "No such organisation")
    if request is not None:
        require_market(request, org)
    return org


def _source_label(src: m.Source, files: dict) -> str:
    if src.url:
        return src.url
    f = files.get(src.import_file_id)
    return f"{f.file_name if f else 'import'} › {src.sheet} › row {src.row_number}"


@router.get("/org/{org_id}")
def org_page(org_id: int, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    org = _org_or_404(db, org_id, request)
    if org.lifecycle == "merged" and org.merged_into_id:
        return RedirectResponse(f"/org/{org.merged_into_id}", status_code=303)
    oid = org.id
    names = {o.id: o.display_name for o in db.scalars(select(m.Organisation))}
    current = {r.attribute: r for r in db.execute(text(
        "SELECT ec.attribute, ec.value, ec.claim_id, ec.confidence, ec.created_at, "
        "(SELECT count(*) FROM claim c WHERE c.entity_id = ec.entity_id AND c.attribute = ec.attribute) AS n "
        "FROM entity_current ec WHERE ec.entity_id = :id ORDER BY ec.attribute"), {"id": oid})}
    profile = [(k, label, current[k]) for k, label in PROFILE if k in current]
    shown = {k for k, _ in PROFILE} | HIDDEN
    other_facts = [(k, current[k]) for k in current if k not in shown and not k.startswith(("cfpb_complaints", "ahrefs_"))]

    brands = list(db.scalars(select(m.Brand).where(m.Brand.organisation_id == oid).order_by(m.Brand.name)))
    domains = list(db.scalars(select(m.Domain).where(m.Domain.organisation_id == oid).order_by(m.Domain.is_primary.desc(), m.Domain.hostname)))
    declared = [r for r in db.scalars(select(m.Claim).where(m.Claim.entity_id == oid, m.Claim.attribute == "declared_domain",
                                                           m.Claim.status == "accepted"))
                if r.value not in {d.hostname for d in domains}]
    aliases = [a.alias for a in db.scalars(select(m.NameAlias).where(m.NameAlias.entity_id == oid).order_by(m.NameAlias.alias))
               if a.alias != org.display_name]
    roles = list(db.scalars(select(m.OrgRole).where(m.OrgRole.organisation_id == oid)))
    states = {}
    for es in db.scalars(select(m.EntityState).where(m.EntityState.entity_id == oid).order_by(m.EntityState.state)):
        states.setdefault(es.basis, []).append(es)
    metrics = db.execute(text("""
        SELECT DISTINCT ON (metric) metric, value, period, claim_id, retrieved_at,
               count(*) OVER (PARTITION BY metric) AS n
        FROM metric_snapshot WHERE entity_id = :id ORDER BY metric, retrieved_at DESC, id DESC"""), {"id": oid}).all()
    edges_out = list(db.scalars(select(m.Relationship).where(m.Relationship.from_id == oid).order_by(m.Relationship.type)))
    edges_in = list(db.scalars(select(m.Relationship).where(m.Relationship.to_id == oid).order_by(m.Relationship.type)))
    children = list(db.scalars(select(m.Organisation).where(m.Organisation.parent_id == oid, m.Organisation.lifecycle != "merged")
                               .order_by(m.Organisation.display_name)))
    merged_from = list(db.scalars(select(m.Organisation).where(m.Organisation.merged_into_id == oid)))
    scores = {r.score_type: r for r in db.execute(text("SELECT * FROM latest_score WHERE entity_id = :id"), {"id": oid})}
    score_history = {st: db.execute(text("""
        SELECT s.value, s.computed_at, w.label FROM score s LEFT JOIN weights_version w ON w.id = s.weights_version_id
        WHERE s.entity_id = :id AND s.score_type = :st ORDER BY s.computed_at DESC, s.id DESC LIMIT 6"""),
        {"id": oid, "st": st}).all() for st in ("buyer_value", "supply_value")}
    flags = list(db.scalars(select(m.ComplianceFlag).where(m.ComplianceFlag.entity_id == oid)))
    cstatus = db.get(m.ComplianceStatus, oid)
    chistory = list(db.scalars(select(m.ComplianceStatusHistory).where(m.ComplianceStatusHistory.entity_id == oid)
                               .order_by(m.ComplianceStatusHistory.set_at.desc())))
    people = list(db.scalars(select(m.Person).where(m.Person.organisation_id == oid).order_by(m.Person.name)))
    ours = db.scalar(select(m.OurRelationship).where(m.OurRelationship.organisation_id == oid))
    ours_history = list(db.scalars(select(m.OurRelationshipHistory).where(m.OurRelationshipHistory.our_relationship_id == ours.id)
                                   .order_by(m.OurRelationshipHistory.changed_at.desc()))) if ours else []
    reviews = list(db.scalars(select(m.ReviewItem).where(m.ReviewItem.status == "open", m.ReviewItem.entity_ids.contains([oid]))))
    timeline = _timeline(db, oid, ours.id if ours else None)
    related = current.get("partner_related")
    dnc = current.get("do_not_contact")
    return render(request, "org.html", user, org=org, names=names, org_dnc=bool(dnc and dnc.value is True),
                  hunter_key=bool(os.environ.get("HUNTER_API_KEY") or os.environ.get("APOLLO_API_KEY")), related=related.value if related else None, parent=db.get(m.Organisation, org.parent_id) if org.parent_id else None,
                  profile=profile, other_facts=other_facts, brands=brands, domains=domains, declared=declared, aliases=aliases,
                  roles=roles, role_labels=ROLE_LABELS, states=states, metrics=metrics, metric_labels=METRIC_LABELS,
                  edges_out=edges_out, edges_in=edges_in, children=children, merged_from=merged_from, scores=scores,
                  score_history=score_history, flags=flags, correction_attrs=CORRECTION_ATTRS,
                  flag_types=m.COMPLIANCE_FLAG_TYPES, cstatus=cstatus, chistory=chistory, people=people,
                  ours=ours, ours_history=ours_history, reviews=reviews, timeline=timeline,
                  our_roles=m.OUR_ROLES, our_statuses=m.OUR_STATUSES, person_roles=m.PERSON_ROLE_CATEGORIES)


def _timeline(db: Session, oid: int, ours_id: int | None) -> list[dict]:
    events = [dict(r._mapping) for r in db.execute(text("""
        SELECT max(c.created_at) AS at, 'facts' AS kind, c.method AS actor,
               count(*) || ' facts from ' || coalesce(f.file_name, s.source_type) AS what
        FROM claim c JOIN source s ON s.id = c.source_id LEFT JOIN import_file f ON f.id = s.import_file_id
        WHERE c.entity_id = :id GROUP BY date(c.created_at), c.method, coalesce(f.file_name, s.source_type)"""), {"id": oid})]
    events += [dict(r._mapping) for r in db.execute(text("""
        SELECT at, 'edit' AS kind, actor, action || coalesce(': ' || (after->>'note'), '') AS what FROM audit_log
        WHERE (table_name = 'organisation' AND row_id = :id) OR (table_name = 'our_relationship' AND row_id = :ours)"""),
        {"id": oid, "ours": ours_id or -1})]
    return sorted(events, key=lambda e: e["at"], reverse=True)[:40]


# ---------------------------------------------------------------- evidence
def _evidence(db: Session, claims: list[m.Claim], title: str, request: Request, user, org=None):
    files = {f.id: f for f in db.scalars(select(m.ImportFile))}
    items = []
    for c in claims:
        srcs = [db.get(m.Source, c.source_id)] + list(db.scalars(
            select(m.Source).join(m.ClaimSource, m.ClaimSource.source_id == m.Source.id).where(m.ClaimSource.claim_id == c.id)))
        items.append({"claim": c, "sources": [(s, _source_label(s, files)) for s in srcs]})
    partial = request.query_params.get("partial") == "1"
    return render(request, "evidence_partial.html" if partial else "evidence.html", user, items=items, title=title, org=org)


@router.get("/org/{org_id}/evidence/{attribute}")
def evidence_attribute(org_id: int, attribute: str, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    org = _org_or_404(db, org_id, request)
    claims = list(db.scalars(select(m.Claim).where(m.Claim.entity_id == org_id, m.Claim.attribute == attribute)
                             .order_by(m.Claim.created_at.desc(), m.Claim.id.desc())))
    return _evidence(db, claims, f"{org.display_name}: {attribute.replace('_', ' ')}", request, user, org)


@router.get("/evidence")
def evidence_ids(request: Request, ids: str = "", db: Session = Depends(get_db), user=Depends(current_user)):
    wanted = [int(x) for x in ids.split(",") if x.strip().isdigit()][:200]
    claims = list(db.scalars(select(m.Claim).where(m.Claim.id.in_(wanted)).order_by(m.Claim.created_at.desc()))) if wanted else []
    org = db.get(m.Organisation, claims[0].entity_id) if claims else None
    return _evidence(db, claims, "Evidence", request, user, org)


@router.get("/source/{source_id}")
def source_page(source_id: int, request: Request, db: Session = Depends(get_db), user=Depends(current_user)):
    src = db.get(m.Source, source_id)
    if src is None:
        raise HTTPException(404, "No such source")
    files = {f.id: f for f in db.scalars(select(m.ImportFile))}
    if src.import_file_id:
        # every fact taken from the same spreadsheet row
        row_sources = select(m.Source.id).where(m.Source.import_file_id == src.import_file_id, m.Source.sheet == src.sheet,
                                                m.Source.row_number == src.row_number)
        claims = list(db.scalars(select(m.Claim).where(m.Claim.source_id.in_(row_sources)).order_by(m.Claim.id)))
    else:
        cited = select(m.ClaimSource.claim_id).where(m.ClaimSource.source_id == src.id)
        claims = list(db.scalars(select(m.Claim).where(or_(m.Claim.source_id == src.id, m.Claim.id.in_(cited)))
                                 .order_by(m.Claim.id).limit(500)))
    names = {o.id: o.display_name for o in db.scalars(select(m.Organisation).where(
        m.Organisation.id.in_({c.entity_id for c in claims} or {-1})))}
    return render(request, "source.html", user, src=src, label=_source_label(src, files), file=files.get(src.import_file_id),
                  claims=claims, names=names)


# ---------------------------------------------------------------- edits (admin)
@router.post("/org/{org_id}/relationship")
def set_relationship(org_id: int, request: Request, role: str = Form(...), status: str = Form(...), owner: str = Form(""),
                     notes: str = Form(""), needs_confirmation: str = Form(""), db: Session = Depends(get_db),
                     user=Depends(admin_user)):
    org = _org_or_404(db, org_id, request)
    if role not in m.OUR_ROLES or status not in m.OUR_STATUSES:
        raise HTTPException(400, "Unknown role or status")
    st = store_for(db, user)
    ours = db.scalar(select(m.OurRelationship).where(m.OurRelationship.organisation_id == org.id))
    if ours is not None:
        ours.notes = notes.strip() or None  # the form shows the full notes, so replace rather than append
        ours.source = "manual"
    st.set_our_relationship(org.id, role=role, status=status, source="manual", owner=owner.strip() or None,
                            notes=notes.strip() or None, needs_confirmation=bool(needs_confirmation))
    flash(request, "Relationship saved.")
    return RedirectResponse(f"/org/{org.id}#relationship", status_code=303)


CORRECTION_ATTRS = [("description", "Description"), ("legal_entity", "Legal entity (name and what it does)"),
                    ("licence", "Licence"), ("funding_partner", "Funded by (e.g. Texas CSO lender)"),
                    ("products", "Products"), ("loan_range_text", "Loan sizes (e.g. up to $2,000)"),
                    ("related_group", "Related group (shared owners)"), ("note", "Note")]
US_STATES = {"AL", "AK", "AZ", "AR", "CA", "CO", "CT", "DE", "DC", "FL", "GA", "HI", "ID", "IL", "IN", "IA", "KS", "KY",
             "LA", "ME", "MD", "MA", "MI", "MN", "MS", "MO", "MT", "NE", "NV", "NH", "NJ", "NM", "NY", "NC", "ND", "OH",
             "OK", "OR", "PA", "RI", "SC", "SD", "TN", "TX", "UT", "VT", "VA", "WA", "WV", "WI", "WY"}


@router.post("/org/{org_id}/correction")
def add_correction(org_id: int, request: Request, kind: str = Form(...), value: str = Form(...),
                   source_note: str = Form(...), source_url: str = Form(""), attribute: str = Form("note"),
                   flag_type: str = Form("other"), db: Session = Depends(get_db), user=Depends(admin_user)):
    """A checked correction: an accepted fact with a manual source (a reviewer's profile, a licence page), never a guess."""
    from ... import parsing as p
    org = _org_or_404(db, org_id, request)
    value, source_note, source_url = value.strip(), source_note.strip(), source_url.strip()
    if not value or not source_note or (source_url and not source_url.startswith(("https://", "http://"))):
        raise HTTPException(400, "Give a value and a source")
    st = store_for(db, user)
    src = m.Source(source_type="manual", url=source_url or None, title=source_note[:300],
                   retrieved_at=datetime.now(timezone.utc))
    db.add(src)
    db.flush()

    def fact(attr, val):
        return st.claim(org.id, attr, val, src, confidence="high", method="manual:correction:v1")
    if kind in ("state_add", "state_remove"):
        code = value.upper()
        if code not in US_STATES or org.market != "US":
            raise HTTPException(400, "Use a US state's two-letter code")
        if kind == "state_add":
            st.state(org.id, code, "licensed", fact("state_licensed", code))
            for es in db.scalars(select(m.EntityState).where(m.EntityState.entity_id == org.id,
                                                            m.EntityState.state == code, m.EntityState.basis == "excluded")):
                db.delete(es)
            done = f"Added {code} (licensed)."
        else:
            for es in db.scalars(select(m.EntityState).where(m.EntityState.entity_id == org.id, m.EntityState.state == code,
                                                            m.EntityState.basis.in_(("licensed", "lends")))):
                db.delete(es)
            st.state(org.id, code, "excluded", fact("state_not_available", code))
            done = f"{code} marked not available."
    elif kind == "rename":
        # the name the team uses; the old one stays as an alias so searches and matching still find it
        if len(value) > 200:
            raise HTTPException(400, "Name too long")
        c = fact("display_name", value)
        st.add_alias(org.id, org.display_name, c.id)
        st.add_alias(org.id, value, c.id)
        old, org.display_name = org.display_name, value
        done = f"Renamed {old} to {value}."
    elif kind == "same_owner":
        # shared owners or management, parent not confirmed: an edge both ways, never a merge (works across markets)
        try:
            other = db.get(m.Organisation, int(value.lstrip("#")))
        except ValueError:
            other = None
        if other is None or other.id == org.id or other.lifecycle == "merged":
            raise HTTPException(400, "Give another organisation's record number")
        require_market(request, other)
        c = fact("related_group", f"Same owners as #{other.id} {other.display_name} (parent not confirmed)")
        st.edge(org.id, other.id, "same_owner_as", "inferred", c)
        st.edge(other.id, org.id, "same_owner_as", "inferred", c)
        done = f"Linked to #{other.id} {other.display_name} as same owners (not merged)."
    elif kind == "compliance_flag":
        if flag_type not in m.COMPLIANCE_FLAG_TYPES:
            raise HTTPException(400, "Unknown flag")
        st.compliance_flag(org.id, flag_type, value[:500], fact("compliance_note", value[:2000]))
        done = "Compliance flag added."
    elif kind == "fact" and attribute in dict(CORRECTION_ATTRS):
        fact(attribute, value[:4000])
        if attribute == "loan_range_text":
            lo, hi = p.loan_range(value)
            for r in db.scalars(select(m.OrgRole).where(m.OrgRole.organisation_id == org.id)):
                r.loan_min, r.loan_max = lo if lo is not None else r.loan_min, hi if hi is not None else r.loan_max
        done = "Fact saved."
    else:
        raise HTTPException(400, "Unknown correction")
    db.flush()
    st.audit("organisation.correct", "organisation", org.id, None,
             {"kind": kind, "attribute": attribute if kind == "fact" else None, "value": value[:500],
              "source": source_note, "url": source_url or None})
    flash(request, done)
    return RedirectResponse(f"/org/{org.id}#correct", status_code=303)


@router.post("/org/{org_id}/compliance")
def set_compliance(org_id: int, request: Request, value: str = Form(...), note: str = Form(...), db: Session = Depends(get_db),
                   user=Depends(admin_user)):
    org = _org_or_404(db, org_id, request)
    if value not in m.COMPLIANCE_VALUES or not note.strip():
        raise HTTPException(400, "Choose clear, review or blocked and give a reason")
    cs = db.get(m.ComplianceStatus, org.id)
    before = {"value": cs.value, "note": cs.note} if cs else None
    now = datetime.now(timezone.utc)
    if cs is None:
        cs = m.ComplianceStatus(entity_id=org.id, value=value, set_by=user.username, set_at=now, note=note.strip())
        db.add(cs)
    else:
        cs.value, cs.set_by, cs.set_at, cs.note = value, user.username, now, note.strip()
    db.add(m.ComplianceStatusHistory(entity_id=org.id, value=value, set_by=user.username, set_at=now, note=note.strip()))
    store_for(db, user).audit("compliance.set", "organisation", org.id, before, {"value": value, "note": note.strip()})
    flash(request, f"Compliance status set to {value}.")
    return RedirectResponse(f"/org/{org.id}#compliance", status_code=303)


@router.post("/org/{org_id}/people")
def add_person(org_id: int, request: Request, name: str = Form(...), title: str = Form(""), role_category: str = Form("other"),
               linkedin_url: str = Form(""), email: str = Form(""), source: str = Form(...),
               lawful_basis_note: str = Form("UK GDPR legitimate interests (B2B contact)"), verified: str = Form(""),
               db: Session = Depends(get_db), user=Depends(reviewer_user)):
    org = _org_or_404(db, org_id, request)
    if not name.strip() or not source.strip():
        raise HTTPException(400, "Name and source are required")
    if linkedin_url and not linkedin_url.startswith("https://"):
        raise HTTPException(400, "LinkedIn URL must start with https://")
    st = store_for(db, user)
    p = m.Person(id=st._entity("person"), organisation_id=org.id, name=name.strip(), title=title.strip() or None,
                 role_category=role_category if role_category in m.PERSON_ROLE_CATEGORIES else "other",
                 linkedin_url=linkedin_url.strip() or None, email=email.strip() or None, source=source.strip(),
                 lawful_basis_note=lawful_basis_note.strip(), last_verified_at=datetime.now(timezone.utc))
    db.add(p)
    db.flush()
    if verified in CHECK_LEVELS:
        _record_check(st, p, verified, source.strip(), linkedin_url.strip())
    from ...contacts import classify
    classify(st, org, "by hand")
    st.audit("person.add", "organisation", org.id, None, {"person": p.name, "source": p.source})
    flash(request, f"Added {p.name}.")
    return RedirectResponse(f"/org/{org.id}#people", status_code=303)


CHECK_LEVELS = ("verified", "partial", "unverified")


def _record_check(st, p: m.Person, level: str, note: str, linkedin_url: str = "") -> None:
    """A person's own check of a contact (company site, LinkedIn, a call): an accepted claim that the contacts job
    keeps (contacts.classify never overrides it)."""
    src = m.Source(source_type="manual", url=linkedin_url or None, title=f"Checked by {st.actor}: {note}"[:300],
                   retrieved_at=datetime.now(timezone.utc))
    st.s.add(src)
    st.s.flush()
    st.claim(p.id, "verification", level, src, confidence="high", method="manual:check:v1")
    p.verification, p.last_verified_at = level, datetime.now(timezone.utc)
    if linkedin_url:
        p.linkedin_url = linkedin_url


@router.post("/person/{person_id}/check")
def check_person(person_id: int, request: Request, verified: str = Form(...), note: str = Form(...),
                 linkedin_url: str = Form(""), db: Session = Depends(get_db), user=Depends(reviewer_user)):
    """Admins and reviewers: record how far a contact has been checked by hand (e.g. company site + LinkedIn)."""
    p = db.get(m.Person, person_id)
    if p is None:
        raise HTTPException(404, "No such person")
    org = db.get(m.Organisation, p.organisation_id) if p.organisation_id else None
    require_market(request, org)
    linkedin_url, note = linkedin_url.strip(), note.strip()
    if verified not in CHECK_LEVELS or not note:
        raise HTTPException(400, "Choose a level and say what you checked")
    if linkedin_url and not linkedin_url.startswith("https://"):
        raise HTTPException(400, "LinkedIn URL must start with https://")
    st = store_for(db, user)
    before = p.verification
    _record_check(st, p, verified, note, linkedin_url)
    if org is not None:
        from ...contacts import classify
        classify(st, org, "by hand")
    st.audit("person.check", "organisation", p.organisation_id, {"person": p.name, "verification": before},
             {"person": p.name, "verification": verified, "note": note, "linkedin": linkedin_url or None})
    flash(request, f"{p.name}: marked {verified}.")
    return RedirectResponse(f"/org/{p.organisation_id}#people", status_code=303)


@router.post("/org/{org_id}/contacts")
def find_org_contacts(org_id: int, request: Request, db: Session = Depends(get_db), user=Depends(admin_user)):
    """One Hunter lookup for this organisation now (safeguards still apply: possible partners are never looked up)."""
    from ...contacts import find_contacts
    from ...sources.hunter import HunterError
    org = _org_or_404(db, org_id, request)
    try:
        res = find_contacts(store_for(db, user), org_ids=[org.id])
    except HunterError as e:
        flash(request, str(e))
        return RedirectResponse(f"/org/{org.id}#people", status_code=303)
    if res["skipped"]:
        flash(request, "Not looked up: it may already be a partner, is past outreach in the pipeline (in talks, "
                       "contracting or live), is blocked, screened out, marked do-not-contact, or has no website.")
    elif res["people"]:
        flash(request, f"Found {res['people']} contact{'s' if res['people'] != 1 else ''}.")
    elif res["sent_to_research"]:
        flash(request, "Hunter found nobody suitable; sent to the researchers for named decision-makers.")
    else:
        flash(request, "Nobody suitable found." + (f" Emails found for {res['emails_found']} named people." if res["emails_found"] else ""))
    return RedirectResponse(f"/org/{org.id}#people", status_code=303)


@router.post("/org/{org_id}/do-not-contact")
def org_do_not_contact(org_id: int, request: Request, on: str = Form("1"), note: str = Form(""),
                       db: Session = Depends(get_db), user=Depends(admin_user)):
    from ...contacts import set_do_not_contact
    org = _org_or_404(db, org_id, request)
    set_do_not_contact(store_for(db, user), org, on == "1", note.strip()[:500])
    flash(request, "Marked do not contact." if on == "1" else "Contact allowed again.")
    return RedirectResponse(f"/org/{org.id}#people", status_code=303)


@router.post("/person/{person_id}/do-not-contact")
def person_do_not_contact(person_id: int, request: Request, on: str = Form("1"), db: Session = Depends(get_db),
                          user=Depends(admin_user)):
    p = db.get(m.Person, person_id)
    if p is None:
        raise HTTPException(404, "No such person")
    require_market(request, db.get(m.Organisation, p.organisation_id) if p.organisation_id else None)
    before = p.do_not_contact
    p.do_not_contact = on == "1"
    store_for(db, user).audit("person.do_not_contact", "organisation", p.organisation_id, {"person": p.name, "on": before},
                              {"person": p.name, "on": p.do_not_contact})
    flash(request, f"{p.name}: {'do not contact' if p.do_not_contact else 'contact allowed'}.")
    return RedirectResponse(f"/org/{p.organisation_id}#people", status_code=303)


@router.post("/person/{person_id}/delete")
def delete_person(person_id: int, request: Request, reason: str = Form(...), db: Session = Depends(get_db),
                  user=Depends(admin_user)):
    """Hard delete (e.g. a deletion request). The audit log keeps the name and reason only."""
    p = db.get(m.Person, person_id)
    if p is None:
        raise HTTPException(404, "No such person")
    require_market(request, db.get(m.Organisation, p.organisation_id) if p.organisation_id else None)
    org_id = p.organisation_id
    store_for(db, user).audit("person.delete", "organisation", org_id, {"person": p.name}, {"note": reason.strip()})
    db.execute(m.NameAlias.__table__.delete().where(m.NameAlias.entity_id == p.id))
    # the person's own claims (e.g. the email found by Hunter) hold personal data: they go with the person
    claim_ids = select(m.Claim.id).where(m.Claim.entity_id == p.id)
    db.execute(m.ClaimSource.__table__.delete().where(m.ClaimSource.claim_id.in_(claim_ids)))
    db.execute(m.Claim.__table__.delete().where(m.Claim.entity_id == p.id))
    db.delete(p)
    db.flush()
    db.execute(m.Entity.__table__.delete().where(m.Entity.id == person_id))
    flash(request, "Person deleted.")
    return RedirectResponse(f"/org/{org_id}#people" if org_id else "/people", status_code=303)


@router.post("/org/{org_id}/role/{role}/remove")
def remove_role(org_id: int, role: str, request: Request, reason: str = Form(...), db: Session = Depends(get_db),
                user=Depends(admin_user)):
    """Correct a wrong role (e.g. from research). The claims behind it stay on record, marked rejected."""
    from ...scoring import rescore
    org = _org_or_404(db, org_id, request)
    r = db.scalar(select(m.OrgRole).where(m.OrgRole.organisation_id == org.id, m.OrgRole.role == role))
    if r is None or not reason.strip():
        raise HTTPException(400, "No such role, or no reason given")
    st = store_for(db, user)
    for c in db.scalars(select(m.Claim).where(m.Claim.entity_id == org.id, m.Claim.attribute == "role",
                                              m.Claim.status == "accepted")):
        if c.value == role:
            c.status, c.decided_by = "rejected", user.username
    st.audit("role.remove", "organisation", org.id, {"role": role, "claim_ids": list(r.claim_ids)}, {"note": reason.strip()})
    db.delete(r)
    db.flush()
    rescore(st)
    flash(request, f"Removed {ROLE_LABELS.get(role, role)} and re-scored.")
    return RedirectResponse(f"/org/{org.id}", status_code=303)


@router.post("/org/{org_id}/ask")
def ask_about_org(org_id: int, request: Request, questions: str = Form(...), mode: str = Form("ownership"),
                  db: Session = Depends(get_db), user=Depends(admin_user)):
    """Send questions about an organisation to the researchers; the answers come back as a research card."""
    from ...research import RequestRefused, ask
    _org_or_404(db, org_id, request)
    try:
        req = ask(store_for(db, user), org_id, questions.splitlines(), mode,
                  context=f"{user.username} asked about this organisation directly")
    except RequestRefused as e:
        raise HTTPException(400, str(e))
    flash(request, f"Sent to the researchers ({len(req.questions)} question{'s' if len(req.questions) != 1 else ''}); "
                   "the answers arrive in Review after the next research run.")
    return RedirectResponse(f"/org/{org_id}", status_code=303)
