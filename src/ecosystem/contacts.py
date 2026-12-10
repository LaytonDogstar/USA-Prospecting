"""Contacts: decision-makers' work emails for the best prospects (Hunter), with the researchers as the fallback.

For each qualifying organisation (score 60+, not held back as a possible partner, compliance not blocked, not
screened out, has a website, nobody on record yet, not marked do-not-contact, not looked up in the last 90 days):

1. Hunter domain search (personal addresses only). Titles follow the contact targeting framework, in strict tier
   order: T1 marketing and growth (CMO, head of marketing, growth, performance, partnerships / affiliates / lead
   acquisition), T2 VP / SVP marketing, growth or partnerships, T3 operations, T4 COO / CEO / GM (executive fallback).
   One primary plus up to two backups from the same or the next tier. Customer service, collections, HR, IT, legal
   and compliance, generic inboxes (info@, support@) and personal addresses (Gmail, Yahoo) are left out. Hunter's verification status is used; an address without one is verified (0.5 credit).
   Invalid addresses are never saved.
2. If nobody relevant is found, the company goes to the researchers ("people" mode) for named decision-makers.
   When those names are approved on the research card they become people without an email, and the next run
   asks Hunter's email finder for each of them.

Each person gets a tier, a verification level (verified: two independent sources and a deliverable email; partial:
two sources, email catch-all / unknown; unverified: one source, not for outreach) and notes (tiers found empty,
EXEC FALLBACK, SMALL OPERATOR, tribal servicer check). LinkedIn is never scraped: a LinkedIn URL comes only from
Hunter or a person entering it by hand.

Every person keeps its source (the Hunter lookup and the public pages Hunter cites) and a lawful-basis note.
Contacts are never sent anything by this app.
"""
import re
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, text

from . import budget
from . import models as m
from .budget import BudgetExceeded
from .sources.apollo import EMAIL_STATUS
from .jobs import job
from .store import Store

MIN_SCORE = 60
MIN_SCORE_PARTNER_LIST = 50  # a lender named on a lead source's partner list qualifies from 50
PER_ORG = 3
RECHECK_DAYS = 90
METHOD = "hunter:v1"
APOLLO_METHOD = "apollo:v1"

# Kabo's contact targeting framework: tiers in strict order. T1 marketing and growth (preferred), T2 senior marketing
# leadership, T3 operations, T4 executive fallback. Within a tier the earlier rule ranks higher.
VP = r"\b(?:vp|svp|evp|vice[- ]president)\b"
TIER_RULES = [  # (tier, pattern, within-tier rank, role category, label)
    (2, VP + r".*\b(?:marketing|growth|partnership|affiliate|acquisition)|\b(?:marketing|growth|partnerships?)\b.*" + VP,
     30, "senior_marketing", "VP Marketing / Growth / Partnerships"),
    (1, r"\bcmo\b|chief marketing", 60, "growth_cmo", "CMO"),
    (1, r"head of marketing|marketing (?:director|officer|lead)|director,? (?:of )?marketing", 55, "growth_cmo",
     "Head of Marketing"),
    (1, r"growth", 50, "growth_cmo", "Growth Marketing"),
    (1, r"performance marketing|paid (?:acquisition|media|search|social)|user acquisition|media buy", 45,
     "acquisition_performance", "Performance Marketing"),
    (1, r"affiliate|partnership|partner (?:manager|development|marketing)|lead (?:gen|generation|acquisition|buying|"
        r"purchasing)|\bleads\b|channel partner|business development|bizdev|\bbd\b", 40, "affiliate_partnerships",
     "Partnerships / Affiliates"),
    (1, r"customer acquisition|demand gen|digital marketing|acquisition|marketing", 35, "acquisition_performance",
     "Marketing / Acquisition"),
    (4, r"\bcoo\b|chief operating", 40, "ceo_gm", "COO"),
    (3, r"(?:lending|underwriting|funding|loan) operations|operations (?:manager|lead|supervisor)|"
        r"(?:underwriting|funding) manager", 30, "operations", "Operations Manager"),
    (3, r"(?:director|head)\b.*\boperations|operations director", 25, "operations", "Head of Operations"),
    (3, VP + r".*operations|operations.*" + VP, 20, "operations", "VP Operations"),
    (4, r"\bceo\b|chief executive|founder|(?<!vice )(?<!vice-)\bpresident\b|\bowner\b|managing (?:member|director)|"
        r"general manager|\bgm\b", 30, "ceo_gm", "CEO / GM"),
]
SENIOR = {"executive": 3, "senior": 2}
# never a primary contact: customer service, collections, HR, IT, legal, compliance, and roles outside the US
EXCLUDE_TITLE = re.compile(r"technolog|engineer|developer|software|\bit\b|information|data|security|project|product "
                           r"manag|analyst|recruit|talent|human resources|\bhr\b|people|finance|accounting|"
                           r"controller|treasur|legal|counsel|attorney|complian|risk|collection|customer (?:service|"
                           r"care|support|experience)|assistant to|(?:executive|administrative|personal) assistant|support|store|branch|district|region(?:al)? manager|"
                           r"^(?:senior |executive |assistant )?vice president$|^(?:senior |executive )?vp$|"
                           r"\b(?:uk|emea|europe|apac|canada|australia|brazil|mexico|india|latam)\b", re.I)
SHARED_DUTY = re.compile(r"complian\w*|risk", re.I)
PERSONAL_MAIL = re.compile(r"@(?:gmail|googlemail|yahoo|ymail|hotmail|outlook|live|msn|aol|icloud|me|proton(?:mail)?)\.",
                           re.I)
TIER_NAMES = {1: "T1 Marketing & Growth", 2: "T2 Senior Marketing", 3: "T3 Operations", 4: "T4 Executive"}
GENERIC_LOCAL = re.compile(r"^(info|support|help|hello|contact|admin|sales|service|customerservice|cs|team|office|"
                           r"marketing|privacy|legal|compliance|jobs|careers|hr|billing|noreply|no-reply)\b", re.I)

# who may be looked up: same hold-back rule as the tables and map (a possible partner is never contacted)
# pipeline stages where the "Find contacts" button may still look for more people (the team asked; the weekly job never does)
BUTTON_STAGES = ["prospect", "outreach", "paused", "parked"]
CANDIDATES_SQL = """
SELECT o.id, o.display_name,
       (SELECT hostname FROM domain d WHERE d.organisation_id = o.id ORDER BY d.is_primary DESC, d.id LIMIT 1) AS domain,
       GREATEST(coalesce(b.value, 0), coalesce(sv.value, 0)) AS best
FROM organisation o
LEFT JOIN latest_score b ON b.entity_id = o.id AND b.score_type = 'buyer_value'
LEFT JOIN latest_score sv ON sv.entity_id = o.id AND sv.score_type = 'supply_value'
LEFT JOIN compliance_status cs ON cs.entity_id = o.id
WHERE o.lifecycle NOT IN ('merged', 'screened_out')
  AND o.market = 'US'  -- Australian contacts wait for their own lawful-basis note (Spam Act / Privacy Act)
  AND (GREATEST(coalesce(b.value, 0), coalesce(sv.value, 0)) >= :min_score
       OR (GREATEST(coalesce(b.value, 0), coalesce(sv.value, 0)) >= :min_partner
           AND EXISTS (SELECT 1 FROM entity_current ec WHERE ec.entity_id = o.id
                       AND ec.attribute IN ('appears_on_partner_lists', 'partner_lists_named'))))
  AND (cs.value IS NULL OR cs.value <> 'blocked')
  AND NOT EXISTS (SELECT 1 FROM our_relationship r WHERE r.organisation_id = o.id
                  AND NOT (r.status = ANY(CAST(:open_stages AS text[]))))
  AND EXISTS (SELECT 1 FROM domain d WHERE d.organisation_id = o.id)
  AND (:allow_people OR NOT EXISTS (SELECT 1 FROM person p WHERE p.organisation_id = o.id))
  AND NOT EXISTS (SELECT 1 FROM entity_current ec WHERE ec.entity_id = o.id AND ec.attribute = 'do_not_contact'
                  AND ec.value = 'true'::jsonb)
  AND NOT EXISTS (SELECT 1 FROM claim c WHERE c.entity_id = o.id AND c.attribute = 'contacts_checked'
                  AND c.created_at > :since)
  AND NOT EXISTS (SELECT 1 FROM review_item ri WHERE ri.status = 'open' AND ri.kind = 'possible_match'
                  AND o.id = ANY(ri.entity_ids))
  AND NOT EXISTS (SELECT 1 FROM entity_current ec WHERE ec.entity_id = o.id AND ec.attribute = 'partner_related')
  AND NOT EXISTS (SELECT 1 FROM organisation ch JOIN our_relationship oc ON oc.organisation_id = ch.id
                  WHERE ch.parent_id = o.id)
  AND NOT EXISTS (SELECT 1 FROM our_relationship op WHERE op.organisation_id = o.parent_id)
ORDER BY best DESC, o.id
LIMIT :limit
"""


def tier_of(title: str | None, seniority: str | None = None) -> tuple[int, int, str, str]:
    """(tier 1-4 or 0 for not a target, rank within the tier, role category, matched role)."""
    t = (title or "").lower()
    # a combined role that also names operations or marketing ("underwriting, compliance and operations") still counts
    checked = SHARED_DUTY.sub("", t) if re.search(r"operations|marketing", t) else t
    if not t or EXCLUDE_TITLE.search(checked):
        return 0, 0, "other", ""
    for tier, pattern, rank, cat, label in TIER_RULES:
        if re.search(pattern, t):
            return tier, rank + SENIOR.get(seniority or "", 0), cat, label
    return 0, 0, "other", ""  # seniority alone is not enough: the title has to say what they do


def rank_title(title: str | None, seniority: str | None = None) -> tuple[int, str]:
    """One number for sorting: a lower tier always beats a higher one. 0 = not a contact we want."""
    tier, rank, cat, _ = tier_of(title, seniority)
    return ((5 - tier) * 100 + rank, cat) if tier else (0, "other")


def pick(emails: list[dict], n: int = PER_ORG) -> list[dict]:
    """One primary contact plus up to two backups from the same or the next tier (stop at the first tier that has
    someone). Generic inboxes, personal addresses and invalid addresses are dropped."""
    out = []
    for e in emails or []:
        addr = (e.get("value") or "").strip().lower()
        if addr or not e.get("_apollo"):  # an Apollo person may come without an email (Hunter's finder tries later)
            if not addr or "@" not in addr or e.get("type") == "generic" or GENERIC_LOCAL.match(addr.split("@")[0]) \
                    or PERSONAL_MAIL.search(addr):
                continue
            label = addr.split("@")[1].split(".")[0]
            first = (e.get("first_name") or "").lower()
            if first and addr.split("@")[0] == first and first in label:  # "rise@risecredit.com": a company inbox
                continue
        if ((e.get("verification") or {}).get("status")) == "invalid":
            continue
        name = " ".join(x for x in (e.get("first_name"), e.get("last_name")) if x).strip()
        if not name or not e.get("last_name"):
            continue
        tier, rank, cat, role = tier_of(e.get("position"), e.get("seniority"))
        if not tier:
            continue
        out.append({**e, "_tier": tier, "_rank": rank, "_cat": cat, "_role": role, "_name": name, "_email": addr or None})
    if not out:
        return []
    best = min(e["_tier"] for e in out)
    out = [e for e in out if e["_tier"] <= best + 1]
    out.sort(key=lambda e: (e["_tier"], -e["_rank"], -(e.get("confidence") or 0)))
    return out[:n]


URL_HOST = re.compile(r"https?://(?:www\.)?([^/\s,)]+)", re.I)


def verification(pages: list[str], email_status: str | None) -> str:
    """Kabo's standard. verified: named in at least two independent sources (different websites) and a deliverable
    email; partial: named in two sources but the email is catch-all / unknown / not found yet; unverified: one source
    only (a lead to check, not for outreach)."""
    hosts = {h.lower() for p in pages for h in URL_HOST.findall(p or "") if "hunter.io" not in h.lower()}
    if len(hosts) < 2:
        return "unverified"
    return "verified" if email_status == "valid" else "partial"


def _person_pages(s, person: m.Person) -> list[str]:
    pages = URL_HOST.findall(person.source or "") and [person.source]
    for v in s.scalars(select(m.Claim.value).where(m.Claim.entity_id == person.id)):
        if isinstance(v, dict):
            pages += [str(x) for x in v.get("pages") or []]
    return pages


def classify(store: Store, org: m.Organisation, searched: str = "Hunter", headcount: str | None = None) -> dict:
    """Tier, verification and notes for everyone on record at an organisation, per the targeting framework."""
    s = store.s
    people = [p for p in s.scalars(select(m.Person).where(m.Person.organisation_id == org.id)) if not p.do_not_contact]
    tiers = {}
    for p in people:
        tier, _, cat, role = tier_of(p.title)
        p.target_tier = tier or None
        if tier and p.role_category in (None, "other"):
            p.role_category = cat
        tiers[p.id] = (tier, role)
        checked = s.scalar(select(m.Claim.value).where(
            m.Claim.entity_id == p.id, m.Claim.attribute == "verification", m.Claim.status == "accepted",
            m.Claim.method == "manual:check:v1").order_by(m.Claim.id.desc()).limit(1))
        if checked:
            p.verification = checked  # a person checked it by hand (site + LinkedIn, say): that stands
        elif (p.source or "").startswith("ClickUp"):
            pass  # the team's own pipeline contact: not judged by the prospecting standard
        elif p.verification is None or (p.source or "").startswith(("Hunter", "Research", "Apollo")):
            p.verification = verification(_person_pages(s, p), p.email_status)
    found = sorted({t for t, _ in tiers.values() if t})
    best = found[0] if found else None
    flags = []
    if best == 4:
        flags.append("EXEC FALLBACK – no marketing/ops contacts found")
    if headcount and re.match(r"^(?:1-10|1-9|0-10)\b", headcount):
        flags.append("SMALL OPERATOR")
    if org.kind == "tribe" or s.scalar(select(m.OrgRole.id).where(m.OrgRole.organisation_id == org.id,
                                                                  m.OrgRole.role == "lender_tribal")):
        if best == 4:
            flags.append("TRIBAL: also check the servicer / management company and the lending entity's business "
                         "development lead")
    empty = [f"T{t} none found – checked {searched}" for t in range(1, best or 5) if t not in found]
    for p in people:
        tier, role = tiers[p.id]
        note = ([f"{TIER_NAMES[tier]} – {role}"] if tier else ["Not a target role"]) + empty + flags
        if (p.source or "").startswith("ClickUp"):
            note.append("Team contact from ClickUp")
        elif p.verification == "unverified":
            note.append("UNVERIFIED: one source only; a lead to check, not for outreach")
        p.contact_notes = "; ".join(note)[:1000]
    s.flush()
    return {"best_tier": best, "flags": flags, "empty_tiers": empty}


def classify_all(store: Store) -> int:
    """Re-apply the framework to every organisation with people (upkeep; free)."""
    ids = list(store.s.scalars(select(m.Person.organisation_id).where(m.Person.organisation_id.is_not(None)).distinct()))
    for oid in ids:
        classify(store, store.s.get(m.Organisation, oid))
    return len(ids)


def _hunter_source(store: Store, domain: str, kind: str) -> m.Source:
    src = m.Source(source_type="hunter", title=f"Hunter {kind}: {domain}", url=f"https://hunter.io/search/{domain}",
                   retrieved_at=datetime.now(timezone.utc))
    store.s.add(src)
    store.s.flush()
    return src


STATUS_RANK = {"valid": 3, "accept_all": 2, "unknown": 1, "none": 0, None: 0}


def _norm_name(e: dict) -> str:
    return " ".join(x for x in (e.get("first_name"), e.get("last_name")) if x).strip().lower()


def _domain_of(url: str | None) -> str:
    return (url or "").lower().split("//")[-1].split("/")[0].removeprefix("www.")


def apollo_candidates(apollo, domain: str, ctx=None) -> tuple[list[dict], int | None]:
    """Apollo's people at a website, as Hunter-shaped candidates. The free search gives titles; only the best (by
    the targeting framework) are looked up (1 credit each) for full name, email, LinkedIn link and employer. People
    whose Apollo employer is another website (a look-alike company) or whose role has ended are dropped."""
    people = [p for p in apollo.search_people(domain) if p.get("id") and p.get("first_name")]
    stats = {"domain": domain, "listed": getattr(apollo, "last_total", len(people)), "in_tiers": 0, "looked_up": 0,
             "kept": 0}
    apollo.stats = stats
    ranked = []
    for p in people:
        tier, rank, _, _ = tier_of(p.get("title"))
        if tier:
            ranked.append((tier, -rank, p))
    stats["in_tiers"] = len(ranked)
    if not ranked:
        return [], None
    best = min(t for t, _, _ in ranked)
    ranked = sorted([r for r in ranked if r[0] <= best + 1], key=lambda r: (r[0], r[1]))[:PER_ORG]
    out, headcount = [], None
    for _, _, p in ranked:
        try:
            full = apollo.match(p["id"])
        except BudgetExceeded:
            if ctx is not None:
                ctx.error("Apollo budget reached: no more person lookups this month")
            break
        stats["looked_up"] += 1
        org = full.get("organization") or {}
        employer = _domain_of(org.get("primary_domain") or org.get("website_url"))
        if not full.get("last_name") or (employer and employer != domain.removeprefix("www.")):
            continue  # name not given, or Apollo places them at a different company
        here = [h for h in full.get("employment_history") or []
                if full.get("organization_id") and h.get("organization_id") == full.get("organization_id")]
        if here and not any(h.get("current") for h in here):
            continue  # Apollo's history says the role here has ended
        if org.get("estimated_num_employees") is not None:
            headcount = org["estimated_num_employees"]
        email = (full.get("email") or "").strip().lower() or None
        if email and ("@" not in email or PERSONAL_MAIL.search(email) or email.startswith("email_not_unlocked")):
            email = None
        status = EMAIL_STATUS.get((full.get("email_status") or "").lower(), "unknown") if email else None
        out.append({"value": email, "type": "personal", "first_name": full.get("first_name"),
                    "last_name": full.get("last_name"), "position": full.get("title") or p.get("title"),
                    "seniority": None, "confidence": None, "verification": {"status": status} if status else {},
                    "sources": [{"uri": f"https://app.apollo.io/#/people/{full.get('id') or p['id']}"}],
                    "linkedin": re.sub(r"^http://", "https://", full.get("linkedin_url") or "") or None, "_apollo": True, "_apollo_id": full.get("id") or p["id"]})
    stats["kept"] = len(out)
    return out, headcount


def merge_candidates(apollo: list[dict], hunter: list[dict]) -> list[dict]:
    """One candidate per person: Apollo and Hunter finding the same name makes two independent sources."""
    by_name = {}
    for e in apollo + hunter:
        k = _norm_name(e)
        if k not in by_name:
            by_name[k] = dict(e)
            continue
        a = by_name[k]
        a["sources"] = (a.get("sources") or []) + (e.get("sources") or [])
        a["_apollo"] = a.get("_apollo") or e.get("_apollo")
        a["_apollo_id"] = a.get("_apollo_id") or e.get("_apollo_id")
        a["linkedin"] = a.get("linkedin") or e.get("linkedin")
        a["_hunter"] = a.get("_hunter") or e.get("_hunter")
        sa, se = (a.get("verification") or {}).get("status"), (e.get("verification") or {}).get("status")
        if e.get("value") and (not a.get("value") or STATUS_RANK.get(se, 0) > STATUS_RANK.get(sa, 0)):
            a["value"], a["verification"], a["confidence"] = e["value"], e.get("verification"), e.get("confidence")
        a["position"] = a.get("position") or e.get("position")
        a["seniority"] = a.get("seniority") or e.get("seniority")
    return list(by_name.values())


def _source_label(e: dict, pages: list[str]) -> str:
    origin = " + ".join(x for x, on in (("Apollo", e.get("_apollo")), ("Hunter", e.get("_hunter", not e.get("_apollo"))))
                        if on)
    return f"{origin} ({', '.join(pages) or 'no public pages listed'})"[:1000]


def _save_person(store: Store, org: m.Organisation, e: dict, src: m.Source, status: str | None, score,
                 apollo_src: m.Source | None = None) -> m.Person:
    pages = [x.get("uri") for x in (e.get("sources") or []) if x.get("uri")][:4]
    person = m.Person(id=store._entity("person"), organisation_id=org.id, name=e["_name"][:200],
                      title=(e.get("position") or None), role_category=e["_cat"], email=e["_email"],
                      linkedin_url=(e.get("linkedin") if str(e.get("linkedin") or "").startswith("https://") else None),
                      source=_source_label(e, pages), last_verified_at=datetime.now(timezone.utc),
                      email_status=(status or "unknown") if e["_email"] else None,
                      email_confidence=int(score) if score is not None else None, do_not_contact=False)
    store.s.add(person)
    store.s.flush()
    if e.get("_apollo") and apollo_src is not None:
        store.claim(person.id, "apollo_profile", {"id": e.get("_apollo_id"), "title": e.get("position"),
                                                  "linkedin_url": e.get("linkedin"),
                                                  "pages": [p for p in pages if "apollo.io" in p]},
                    apollo_src, confidence="medium", method=APOLLO_METHOD)
    if e["_email"]:
        store.claim(person.id, "email", {"value": e["_email"], "status": status, "pages": pages},
                    src if src is not None else apollo_src,
                    confidence="high" if status == "valid" else "medium", method=METHOD)
    return person


def lookup_org(store: Store, org: m.Organisation, domain: str, client, ctx=None, apollo=None) -> dict:
    """Apollo (free search, then a paid lookup for the best few) and a Hunter domain search for one organisation.
    Returns {'saved': [...], 'asked': bool}. Either provider may be missing."""
    from . import research
    from .sources.apollo import ApolloError
    found_a, headcount, apollo_src, searched = [], None, None, []
    if apollo is not None:
        try:
            found_a, n = apollo_candidates(apollo, domain, ctx)
            headcount = ("1-9" if n < 10 else str(n)) if n is not None else None
            searched.append("Apollo")
        except ApolloError as e:
            if ctx is not None:
                ctx.error(f"Apollo: {e}", org=org.id)
        apollo_src = m.Source(source_type="apollo", title=f"Apollo people search and lookup: {domain}",
                              url=f"https://app.apollo.io/#/companies?q={domain}", retrieved_at=datetime.now(timezone.utc))
        store.s.add(apollo_src)
        store.s.flush()
    data, src = {}, None
    if client is not None:
        data = client.domain_search(domain)
        src = _hunter_source(store, domain, "domain search")
        searched.append("Hunter")
    hunter = [{**e, "_hunter": True} for e in data.get("emails") or []]
    known = store.s.execute(select(m.Person.name, m.Person.email).where(m.Person.organisation_id == org.id)).all()
    known_names = {_norm_name({"first_name": n, "last_name": ""}) for n, _ in known if n}
    known_mail = {(e or "").lower() for _, e in known if e}
    fresh = [e for e in merge_candidates(found_a, hunter)
             if (e.get("value") or "").lower() not in known_mail and _norm_name(e) not in known_names]
    chosen = pick(fresh)
    saved = []
    for e in chosen:
        status = (e.get("verification") or {}).get("status")
        score = e.get("confidence")
        if e["_email"] and status in (None, "unknown") and client is not None:
            v = client.verify(e["_email"])
            status, score = v.get("status") or "unknown", v.get("score", score)
        if status == "invalid":
            continue
        saved.append(_save_person(store, org, e, src, status, score, apollo_src).name)
    cl = classify(store, org, ", ".join(searched) or "nothing", data.get("headcount") or headcount)
    store.claim(org.id, "contacts_checked", {"found": len(saved), "domain": domain, "searched": searched,
                                             "hunter_total": len(data.get("emails") or []),
                                             "apollo_total": len(found_a), **cl}, src or apollo_src,
                confidence="high", method=METHOD)
    asked = False
    # nobody, or only an executive fallback: the researchers look for marketing / growth / operations people
    if not saved or (cl["best_tier"] or 0) >= 3:
        open_people = store.s.scalar(select(m.ResearchRequest.id).where(
            m.ResearchRequest.organisation_id == org.id, m.ResearchRequest.mode == "people",
            m.ResearchRequest.status.in_(("queued", "running"))))
        if open_people is None:
            tribal = "TRIBAL" in " ".join(cl["flags"]) or org.kind == "tribe"
            research.ask(store, org.id, [
                "Who leads marketing, growth, performance marketing, partnerships, affiliates or lead acquisition here "
                "(CMO, head of marketing, growth or partnerships manager; failing that VP / SVP marketing or growth)? "
                "Give full names and current job titles.",
                ("Which servicer or management company runs this tribal lender's marketing, and who there leads "
                 "marketing or partnerships? Who is the lending entity's business development lead?") if tribal else
                "If nobody in marketing is named: who runs operations (operations manager, head or VP of operations, "
                "lending / underwriting / funding operations)? Give full names and current job titles.",
                "Who are the COO, CEO / president / general manager or owner? Give full names and current job titles."],
                mode="people", context=(f"{' and '.join(searched) or 'The contact tools'} found "
                                        f"{'no suitable contact' if not saved else 'only executives'} at {domain}."),
                model=research.DEFAULT_MODEL)
            asked = True
    store.audit("contacts.lookup", "organisation", org.id, None, {"domain": domain, "saved": saved, "asked": asked})
    if ctx is not None:
        ctx.wrote(len(saved) + 1)
    return {"saved": saved, "asked": asked}


def _split(name: str) -> tuple[str, str] | None:
    parts = [x for x in re.split(r"\s+", re.sub(r"\b(dr|mr|mrs|ms|jr|sr|ii|iii)\.?\b", "", name, flags=re.I).strip()) if x]
    if len(parts) < 2:
        return None
    return parts[0].strip(",."), parts[-1].strip(",.")


def find_named(store: Store, client, limit: int = 20, ctx=None, org_ids: list[int] | None = None) -> int:
    """Email finder for named people (from approved research) who have no email yet and haven't been tried."""
    q = (select(m.Person).join(m.Organisation, m.Organisation.id == m.Person.organisation_id)
         .where(m.Person.email.is_(None), m.Person.email_status.is_(None), m.Person.do_not_contact.is_(False),
                m.Organisation.lifecycle.notin_(("merged", "screened_out")))
         .order_by(m.Person.id).limit(limit))
    if org_ids:
        q = q.where(m.Person.organisation_id.in_(org_ids))
    found = 0
    for person in store.s.scalars(q):
        domain = store.s.scalar(select(m.Domain.hostname).where(m.Domain.organisation_id == person.organisation_id)
                                .order_by(m.Domain.is_primary.desc(), m.Domain.id))
        split = _split(person.name)
        if not domain or not split:
            person.email_status = "none"
            continue
        data = client.email_finder(domain, *split)
        addr = (data.get("email") or "").strip().lower()
        status = (data.get("verification") or {}).get("status") or ("accept_all" if data.get("accept_all") else None)
        if not addr or status == "invalid" or GENERIC_LOCAL.match(addr.split("@")[0]):
            person.email_status = "none"
            continue
        src = _hunter_source(store, domain, f"email finder for {person.name}")
        person.email, person.email_status = addr, status or "unknown"
        person.email_confidence = data.get("score")
        person.last_verified_at = datetime.now(timezone.utc)
        pages = [x.get("uri") for x in (data.get("sources") or []) if x.get("uri")][:3]
        store.claim(person.id, "email", {"value": addr, "status": status, "pages": pages}, src,
                    confidence="high" if status == "valid" else "medium", method=METHOD)
        store.audit("contacts.email_found", "organisation", person.organisation_id, None, {"person": person.name})
        classify(store, store.s.get(m.Organisation, person.organisation_id), "Hunter, research")
        found += 1
        if ctx is not None:
            ctx.wrote()
    return found


def find_contacts(store: Store, limit: int = 10, org_ids: list[int] | None = None, client=None,
                  min_score: int = MIN_SCORE, apollo=None) -> dict:
    """The scheduled job. org_ids (the "Find contacts" button) skips the score threshold but not the safeguards.
    Uses Apollo (APOLLO_API_KEY) and Hunter (HUNTER_API_KEY), whichever are set."""
    import os
    from .sources.apollo import ApolloClient
    from .sources.hunter import HunterClient, HunterError
    s = store.s
    out = {"looked_up": 0, "people": 0, "sent_to_research": 0, "emails_found": 0, "skipped": []}
    with job(s, "contacts", {"limit": limit, "org_ids": org_ids}, store.actor) as ctx:
        if apollo is None and client is None and os.environ.get("APOLLO_API_KEY"):
            apollo = ApolloClient(s, job_run_id=ctx.run.id)
        if client is None and (os.environ.get("HUNTER_API_KEY") or apollo is None):
            client = HunterClient(s, job_run_id=ctx.run.id)  # raises when neither key is set
        out["providers"] = [x for x, c in (("Apollo", apollo), ("Hunter", client)) if c is not None]
        if apollo is not None and budget.limit(s, "apollo", "US")[0] <= 0:
            ctx.error("Apollo's US budget is 0, so no paid person lookups run (set it under Admin → Research & budgets)")
        params = {"min_score": 0 if org_ids else min_score, "min_partner": 0 if org_ids else MIN_SCORE_PARTNER_LIST,
                  "limit": 5000 if org_ids else limit,
                  "since": datetime.now(timezone.utc) - timedelta(days=0 if org_ids else RECHECK_DAYS),
                  "open_stages": BUTTON_STAGES if org_ids else [], "allow_people": bool(org_ids)}
        rows = s.execute(text(CANDIDATES_SQL), params).mappings().all()
        if org_ids:
            wanted = set(org_ids)
            rows = [r for r in rows if r["id"] in wanted]
            for oid in wanted - {r["id"] for r in rows}:
                out["skipped"].append(oid)
        try:
            if client is not None:
                out["emails_found"] = find_named(store, client, ctx=ctx, org_ids=org_ids)
            for r in rows:
                org = s.get(m.Organisation, r["id"])
                try:
                    res = lookup_org(store, org, r["domain"], client, ctx, apollo=apollo)
                except HunterError as e:
                    ctx.error(str(e), org=org.id)
                    if "quota" in str(e) or "refused" in str(e):
                        break
                    continue
                out["looked_up"] += 1
                if apollo is not None and getattr(apollo, "stats", None):
                    out.setdefault("apollo", []).append(apollo.stats)
                    apollo.stats = None
                out["people"] += len(res["saved"])
                out["sent_to_research"] += int(res["asked"])
                s.flush()
        except BudgetExceeded:
            ctx.run.args = {**ctx.run.args, "result": out}
            raise
        ctx.run.args = {**ctx.run.args, "result": out}
    return out


def set_do_not_contact(store: Store, org: m.Organisation, on: bool, note: str) -> None:
    src = m.Source(source_type="manual", title=f"Set by {store.actor}", retrieved_at=datetime.now(timezone.utc))
    store.s.add(src)
    store.s.flush()
    store.claim(org.id, "do_not_contact", bool(on), src, confidence="high", method=f"manual:{store.actor}")
    for person in store.s.scalars(select(m.Person).where(m.Person.organisation_id == org.id)):
        person.do_not_contact = bool(on) or person.do_not_contact
    store.audit("organisation.do_not_contact", "organisation", org.id, None, {"on": bool(on), "note": note})
