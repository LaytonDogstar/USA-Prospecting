"""Buyer value and supply value (brief §5). Two separate measures, never combined.

Each component scores 0-100 and records the raw input, method and claim ids behind it. A component with no
data is left out and the remaining weights are rescaled, so missing data neither helps nor hurts; the score
records which components were missing. Weights are versioned in `weights_version`; every run writes new
`score` rows (history is kept) and an audit entry.

Compliance is a gate, not a component: see `views.compliance_gate`.
"""
import json
import math
import re
from collections import defaultdict
from datetime import datetime, timezone

from sqlalchemy import func, select, text

from . import models as m
from .store import Store

# buyer roles ("lenders" in the app); debt relief buys declined-loan traffic (offer walls) though it doesn't lend
LENDER_ROLES = ("lender_tribal", "lender_state_licensed", "lender_bank_partner", "lender_cab_cso", "servicer",
                "debt_relief", "lender_au_acl")
SUPPLY_ROLES = ("lead_network_pingtree", "connector_brand", "comparison_offer_wall", "content_affiliate",
                "sponsored_publisher_agency", "affiliate_cpa_network", "paid_media_platform", "fintech_decline_source")

DEFAULT_WEIGHTS = {
    "buyer_value": {
        "lead_buying": 30, "size": 25, "price_volume_fit": 15, "type_fit": 15, "state_overlap": 5, "segment": 10,
    },
    "supply_value": {
        "traffic": 30, "relevance": 25, "sheet_priority": 15, "ease": 10, "owner_leverage": 10, "overlap": 10,
    },
}

# Per-value scores inside components. Stored with the weights so they are versioned too.
DEFAULT_TABLES = {
    "type_fit": {"servicer": 100, "lender_tribal": 90, "lender_bank_partner": 75, "lender_cab_cso": 65,
                 "lender_state_licensed": 55, "debt_relief": 45, "lender_au_acl": 55},
    "segment": {"subprime": 100, "nonprime": 80, "all": 70, "near-prime": 45, "prime": 0},
    "relevance": {"lead_network_pingtree": 100, "connector_brand": 90, "comparison_offer_wall": 85,
                  "affiliate_cpa_network": 70, "fintech_decline_source": 70, "content_affiliate": 60,
                  "sponsored_publisher_agency": 60, "paid_media_platform": 50},
    "sheet_priority": {"A": 100, "B": 60, "C": 20},
}


# Share of a site's whole traffic that is plausibly loan-seeking, by supply category.
TRAFFIC_LOAN_SHARE = {
    "lead_network_pingtree": 1.0, "connector_brand": 1.0, "comparison_offer_wall": 0.8, "content_affiliate": 0.6,
    "affiliate_cpa_network": 0.5, "fintech_decline_source": 0.4, "paid_media_platform": 0.3,
    "sponsored_publisher_agency": 0.25,
}


def is_lender(roles: set[str], has_lbs: bool) -> bool:
    """A researched lender role, or a lead-buying index with no supply role (marketplaces such as comparison sites
    appear on lead-buying lists too, but they are supply sources, not lenders)."""
    return bool(roles & set(LENDER_ROLES)) or (has_lbs and not roles & set(SUPPLY_ROLES))


def _log_scale(value: float | None, top: float) -> float | None:
    if value is None or value <= 0 or top <= 0:
        return None if value is None else 0.0
    return round(100 * math.log10(1 + value) / math.log10(1 + top), 1)


def current_weights(s, score_type: str) -> m.WeightsVersion:
    wv = s.scalar(select(m.WeightsVersion).where(m.WeightsVersion.score_type == score_type)
                  .order_by(m.WeightsVersion.id.desc()))
    if wv is None:
        wv = m.WeightsVersion(score_type=score_type, label="v1 (default)", created_by="system",
                              weights={"weights": DEFAULT_WEIGHTS[score_type], "tables": DEFAULT_TABLES},
                              note="Initial defaults from the build brief §5")
        s.add(wv)
        s.flush()
    return wv


def save_weights(s, score_type: str, weights: dict[str, float], actor: str, note: str = "") -> m.WeightsVersion:
    prev = current_weights(s, score_type)
    n = s.scalar(select(func.count()).select_from(m.WeightsVersion).where(m.WeightsVersion.score_type == score_type))
    clean = {k: float(weights.get(k, 0)) for k in DEFAULT_WEIGHTS[score_type]}
    if any(v < 0 for v in clean.values()) or sum(clean.values()) <= 0:
        raise ValueError("weights must be non-negative and not all zero")
    wv = m.WeightsVersion(score_type=score_type, label=f"v{n + 1}", created_by=actor, note=note or None,
                          weights={"weights": clean, "tables": prev.weights.get("tables", DEFAULT_TABLES)})
    s.add(wv)
    s.add(m.AuditLog(actor=actor, action="weights.save", table_name="weights_version", row_id=None,
                     before={"label": prev.label, **prev.weights["weights"]}, after={"label": wv.label, **clean}))
    s.flush()
    return wv


class _Facts:
    """Bulk-loaded inputs, so scoring 1,500 organisations is a handful of queries."""

    def __init__(self, s):
        self.roles = defaultdict(list)
        for r in s.scalars(select(m.OrgRole)):
            self.roles[r.organisation_id].append(r)
        self.metrics = {}  # (entity, metric) -> (value, claim_id), latest
        for e, metric, v, cid in s.execute(
                select(m.MetricSnapshot.entity_id, m.MetricSnapshot.metric, m.MetricSnapshot.value, m.MetricSnapshot.claim_id)
                .order_by(m.MetricSnapshot.retrieved_at, m.MetricSnapshot.id)):
            self.metrics[(e, metric)] = (float(v), cid)
        self.lbs = {}
        for e, v, comps in s.execute(select(m.Score.entity_id, m.Score.value, m.Score.components)
                                     .where(m.Score.score_type == "lbs_index").order_by(m.Score.id)):
            self.lbs[e] = (float(v), comps)
        self.current = defaultdict(dict)  # entity -> attribute -> (value, claim_id)
        wanted = ("priority", "how_to_work_with", "segment_text", "loan_max", "loan_min", "sheet_fit",
                  "lead_buying_evidence", "partner_list_url", "affiliate_programme", "appears_on_partner_lists",
                  "partner_lists_named", "au_lender_category")
        for e, attr, v, cid in s.execute(text_current(wanted)):
            self.current[e][attr] = (v, cid)
        self.children = defaultdict(int)
        for pid, n in s.execute(select(m.Organisation.parent_id, func.count()).where(
                m.Organisation.parent_id.is_not(None), m.Organisation.lifecycle != "merged").group_by(m.Organisation.parent_id)):
            self.children[pid] = n
        self.top = defaultdict(float)
        for (e, metric), (v, _) in self.metrics.items():
            self.top[metric] = max(self.top[metric], v)


AU_TYPE_FIT = {"small_amount": 100, "medium_amount": 90, "personal_loans": 70, "consumer_lease": 60, "wage_advance": 55,
               "bnpl": 50, "debt_relief": 45, "car_or_asset_finance": 20, "bank_or_credit_union": 10,
               "sponsor_bank": 0, "not_a_lender": 0}


def text_current(attrs):
    from sqlalchemy import text
    return text("SELECT entity_id, attribute, value, claim_id FROM entity_current WHERE attribute = ANY(:a)").bindparams(a=list(attrs))


LEAD_BUYING_RESEARCH_METHOD = (
    "No lead-buying index for this organisation, so scored from cited evidence: named on a lead source's partner "
    "list 70 (+5 per extra list), publishes its own partner/consent list 70, other evidence it buys leads 55, an "
    "affiliate programme 40; +10 for each further kind of evidence; at most 85")


def _text(v) -> str:
    if isinstance(v, dict):
        return str(v.get("value", ""))
    return "" if v is None else str(v)


def research_lead_buying(cur: dict) -> tuple[float, str, list] | None:
    """Lead-buying score from research and list appearances, for lenders without a lead-buying index."""
    signals = []
    n, cids = 0, []
    for attr in ("appears_on_partner_lists", "partner_lists_named"):  # spreadsheet lists; networks' published lists
        if attr in cur:
            v, cid = cur[attr]
            n += len(v) if isinstance(v, list) else 1
            cids.append(cid)
    if n:
        signals.append((min(85, 70 + 5 * (n - 1)), f"on {n} lead source partner list{'s' if n != 1 else ''}", cids[0]))
    for attr, pts, label in (("partner_list_url", 70, "publishes a partner list"),
                             ("lead_buying_evidence", 55, "evidence it buys leads"),
                             ("affiliate_programme", 40, "affiliate programme")):
        if attr in cur and _text(cur[attr][0]).strip():
            signals.append((pts, label, cur[attr][1]))
    if not signals:
        return None
    signals.sort(key=lambda x: -x[0])
    score = min(85, signals[0][0] + 10 * (len(signals) - 1))
    return float(score), "; ".join(x[1] for x in signals), [x[2] for x in signals]


def segment_from_text(t: str) -> str | None:
    t = t.lower()
    if re.search(r"near[- ]?prime", t):
        return "near-prime"
    if re.search(r"sub[- ]?prime|bad credit|poor credit|low credit|no credit|underbanked|credit[- ]challenged", t):
        return "subprime"
    if re.search(r"non[- ]?prime", t):
        return "nonprime"
    if re.search(r"all credit|any credit|every credit", t):
        return "all"
    if re.search(r"\bprime\b|excellent credit|good credit", t):
        return "prime"
    return None


def _component(score, raw, method, claim_ids=()):
    return {"score": score, "raw": raw, "method": method, "claim_ids": [c for c in claim_ids if c]}


def buyer_components(org: m.Organisation, f: _Facts, tables: dict) -> dict:
    roles = [r for r in f.roles[org.id] if r.role in LENDER_ROLES]
    c = {}
    # the higher of the spreadsheet's index and the cited evidence: the index was built from fewer lists than we
    # now hold, so a lender seen on many partner lists must not be held down by an old low index value
    lb = research_lead_buying(f.current[org.id])
    if org.id in f.lbs:
        v, comps = f.lbs[org.id]
        if lb and lb[0] > v:
            c["lead_buying"] = _component(lb[0], f"{lb[1]} (index {v:g} is lower)", LEAD_BUYING_RESEARCH_METHOD, lb[2])
        else:
            c["lead_buying"] = _component(round(v, 1), f"{v:g} (Lead-buying strength sheet, row {comps.get('row')})",
                                          "Lead-buying strength index (0-100): partner lists 30, organic 20, paid 15, "
                                          "disclosed 15, affiliate programme 10, conferences 5, hiring 5", [])
    elif lb:
        c["lead_buying"] = _component(lb[0], lb[1], LEAD_BUYING_RESEARCH_METHOD, lb[2])
    sizes = []
    for metric, label in (("cfpb_complaints_12m", "CFPB complaints 12m"),
                          ("idr_complaints_12m", "complaints 12m (ASIC IDR data)"), ("ahrefs_organic_visits", "organic visits/mo"),
                          ("ahrefs_paid_spend_usd", "paid search $/mo")):
        if (org.id, metric) in f.metrics:
            v, cid = f.metrics[(org.id, metric)]
            sizes.append((_log_scale(v, f.top[metric]), f"{label} {v:,.0f}", cid))
    if sizes:
        best = max(sizes, key=lambda x: x[0] or 0)
        c["size"] = _component(best[0], "; ".join(x[1] for x in sizes),
                               "Estimate: largest of complaint volume, organic traffic and paid spend, each on a log "
                               "scale against the largest in the database (no disclosed originations yet)",
                               [x[2] for x in sizes])
    loan_max = next((float(r.loan_max) for r in roles if r.loan_max is not None), None)
    if loan_max is not None:
        # Subprime pingtree leads suit small-dollar lenders. Our high-revenue buyers lend up to ~$2,500-5,000 and our
        # high-volume buyers less; lenders whose loans run to $10k+ are prime/near-prime and rarely buy these leads.
        fit = (75 if loan_max <= 1000 else 100 if loan_max <= 5000 else 70 if loan_max <= 10000
               else 40 if loan_max <= 25000 else 20)
        c["price_volume_fit"] = _component(fit, f"max loan ${loan_max:,.0f}",
                                           "Loan size vs our buyers: up to $1,000 = volume buyer (75), $1,000-5,000 = "
                                           "best fit (100), to $10k = 70, to $25k = 40, above = 20 (prime lending)",
                                           [cid for r in roles for cid in r.claim_ids])
    elif (org.id, "idr_complaints_12m") in f.metrics:
        # Australia, no loan sizes yet: the products its customers complain about show what it lends
        mix = {k: f.metrics.get((org.id, f"idr_complaints_{k}_12m"), (0, None)) for k in
               ("sacc", "personal_loans", "lines_of_credit", "bnpl", "debt_management")}
        total = max(f.metrics[(org.id, "idr_complaints_12m")][0], 1)
        share = lambda *ks: sum(mix[k][0] for k in ks) / total  # noqa: E731
        if mix["sacc"][0] > 0:
            fit, why = 100, "small amount credit contracts"
        elif share("personal_loans", "lines_of_credit") >= 0.3:
            fit, why = 70, f"mostly personal loans / lines of credit ({share('personal_loans', 'lines_of_credit'):.0%})"
        elif share("debt_management") >= 0.3:
            fit, why = 60, "debt management"
        elif share("bnpl") >= 0.3:
            fit, why = 45, "buy now, pay later"
        elif share("personal_loans", "lines_of_credit") > 0:
            fit, why = 30, f"some personal loans ({share('personal_loans', 'lines_of_credit'):.0%}), mostly other products"
        else:
            fit, why = 20, "no small-dollar products (cards, home or business lending)"
        c["price_volume_fit"] = _component(fit, f"products complained about: {why}",
                                           "Australia: product mix from ASIC complaints data, as a stand-in for loan "
                                           "size: any small amount credit contracts = best fit (100); otherwise by "
                                           "share of complaints: personal loans / lines of credit 30%+ = 70, debt "
                                           "management 30%+ = 60, BNPL 30%+ = 45, some personal loans = 30, none = 20",
                                           [cid for _, cid in mix.values() if cid] or
                                           [f.metrics[(org.id, "idr_complaints_12m")][1]])
    au_cat = f.current[org.id].get("au_lender_category")
    if au_cat and _text(au_cat[0]) in AU_TYPE_FIT:
        cat = _text(au_cat[0])
        c["type_fit"] = _component(AU_TYPE_FIT[cat], cat.replace("_", " "),
                                   "Australia, what it mainly offers (research): small amount credit 100, medium amount "
                                   "90, personal loans 70, consumer leases 60, wage advance 55, BNPL 50, debt relief 45, "
                                   "car / asset finance 20, bank or credit union 10", [au_cat[1]])
    elif roles:
        best = max(roles, key=lambda r: tables["type_fit"].get(r.role, 0))
        c["type_fit"] = _component(tables["type_fit"].get(best.role, 0), best.role, "Best lender role", best.claim_ids)
    seg = next((r.segment for r in roles if r.segment), None)
    if seg:
        c["segment"] = _component(tables["segment"].get(seg, 50), seg, "Segment from research",
                                  [cid for r in roles if r.segment for cid in r.claim_ids])
    elif "segment_text" in f.current[org.id]:
        v, cid = f.current[org.id]["segment_text"]
        seg = segment_from_text(_text(v))
        if seg:
            c["segment"] = _component(tables["segment"].get(seg, 50), f"{seg} ({_text(v)[:80]})",
                                      "Segment from research or the spreadsheet text", [cid])
    c["state_overlap"] = _component(None, None, "Waiting for traffic-by-state data from the internal source")
    return c


def supply_components(org: m.Organisation, f: _Facts, tables: dict) -> dict:
    roles = [r for r in f.roles[org.id] if r.role in SUPPLY_ROLES]
    c = {}
    if (org.id, "ahrefs_organic_visits") in f.metrics:
        v, cid = f.metrics[(org.id, "ahrefs_organic_visits")]
        share = max([TRAFFIC_LOAN_SHARE.get(r.role, 0.5) for r in roles] or [0.5])
        raw = _log_scale(v, f.top["ahrefs_organic_visits"])
        c["traffic"] = _component(round(raw * share, 1) if raw is not None else None,
                                  f"{v:,.0f} organic visits/mo, counted at {share:.0%}",
                                  "Ahrefs whole-site visits on a log scale, counted only in part for sites whose traffic "
                                  "isn't loan traffic (news and publishers 25%, paid media 30%, apps 40%, CPA 50%, content "
                                  "60%, comparison 80%, networks and connectors 100%). Page-level sizing comes in Phase 4.",
                                  [cid])
    if roles:
        best = max(roles, key=lambda r: tables["relevance"].get(r.role, 0))
        c["relevance"] = _component(tables["relevance"].get(best.role, 0), best.role,
                                    "Subprime-loan intent by supply category", best.claim_ids)
    pr = f.current[org.id].get("priority")
    if pr:
        c["sheet_priority"] = _component(tables["sheet_priority"].get(pr[0]), pr[0], "Priority A/B/C from the traffic file",
                                         [pr[1]])
    how = f.current[org.id].get("how_to_work_with")
    if how:
        t = str(how[0]).lower()
        ease = 80 if any(k in t for k in ("sign up", "self-serve", "self serve", "apply", "affiliate", "publisher")) else \
            40 if any(k in t for k in ("relationship", "negotiat", "deal", "reciprocal")) else 60
        c["ease"] = _component(ease, how[0], "Self-serve sign-up = 80, relationship deal = 40, other = 60", [how[1]])
    group = org.parent_id or (org.id if f.children[org.id] else None)
    n = f.children[group] if group else 0
    c["owner_leverage"] = _component(min(100, 20 * n) if n else 0, f"{n} organisations in the owner group",
                                     "20 points per organisation one contact unlocks, max 100", [])
    c["overlap"] = _component(None, None, "Waiting for our current traffic sources from the internal source")
    return c


MISSING_SCORE = 25  # an unknown is treated as below average, so thin records don't outrank researched ones


def combine(components: dict, weights: dict, available: set[str], missing_score: float = MISSING_SCORE
            ) -> tuple[float, list[str]]:
    """Weighted average. Components no organisation has data for yet (`available` excludes them) are left out
    for everyone; a component missing for just this organisation scores `missing_score`."""
    total_w, total = 0.0, 0.0
    missing = []
    for k, w in weights.items():
        if k not in available:
            continue
        comp = components.get(k)
        if comp is None or comp["score"] is None:
            missing.append(k)
            components[k] = _component(None, None, f"No data: scored {missing_score:g} (unknown)")
            score = missing_score
        else:
            score = comp["score"]
        total_w += w
        total += w * score
    return (round(total / total_w, 1) if total_w else 0.0), missing


def rescore(store: Store, score_types=("buyer_value", "supply_value"), org_ids: set[int] | None = None,
            audit: bool = True) -> dict:
    """Recompute scores. A new score row is written only when the value, the components or the weights version
    changed, so history records real movements rather than a copy per run. org_ids limits which organisations get
    new rows (component availability is still judged across everyone, so scores stay comparable)."""
    s = store.s
    f = _Facts(s)
    latest = {(r.entity_id, r.score_type): r for r in s.execute(text(
        "SELECT entity_id, score_type, value, weights_version_id, components FROM latest_score "
        "WHERE score_type IN ('buyer_value', 'supply_value')"))}
    orgs = list(s.scalars(select(m.Organisation).where(m.Organisation.lifecycle.in_(("active", "candidate")))))
    out = {}
    now = datetime.now(timezone.utc)
    for st in score_types:
        wv = current_weights(s, st)
        weights, tables = wv.weights["weights"], wv.weights.get("tables", DEFAULT_TABLES)
        # values added to the defaults after a weights version was saved still count (e.g. a new role)
        tables = {k: {**DEFAULT_TABLES.get(k, {}), **v} for k, v in tables.items()}
        scored = []
        for org in orgs:
            roles = {r.role for r in f.roles[org.id]}
            if st == "buyer_value":
                if not is_lender(roles, org.id in f.lbs):
                    continue
                scored.append((org, buyer_components(org, f, tables)))
            else:
                if not roles & set(SUPPLY_ROLES):
                    continue
                scored.append((org, supply_components(org, f, tables)))
        available = {k for _, comps in scored for k, c in comps.items() if c["score"] is not None}
        written = 0
        for org, comps in scored:
            if org_ids is not None and org.id not in org_ids:
                continue
            value, missing = combine(comps, weights, available)
            for k, comp in comps.items():
                comp["weight"] = weights.get(k, 0) if k in available else 0
            components = {"components": comps, "missing": missing, "weights_label": wv.label,
                          "not_yet_available": sorted(set(weights) - available)}
            prev = latest.get((org.id, st))
            if prev is not None and prev.weights_version_id == wv.id and float(prev.value) == float(value) \
                    and prev.components == json.loads(json.dumps(components, default=str)):
                continue  # unchanged: no new history row
            s.add(m.Score(entity_id=org.id, score_type=st, value=value, weights_version_id=wv.id, computed_at=now,
                          components=components))
            written += 1
        out[st] = {"scored": len(scored), "changed": written, "weights": wv.label,
                   "not_yet_available": sorted(set(weights) - available)}
    if audit:
        store.audit("scores.rescore", "score", None, None, {**out, "at": now.isoformat()})
    s.flush()
    return out
