"""Lead-gen partner-list watcher.

Lead networks (EPCVIP, AmONE, LendingTree, SearchROI and others) publish the lenders they sell leads to, and
Credible's "lending partners" page copies those lists in one place, each under "<network>'s Partners". A lender on
those lists buys leads, so the lists are the most direct public sign of a lead buyer, including companies with no
consumer website of their own (servicers and operators behind tribal or storefront brands).

Weekly (schedule "partner_lists", free): fetch the page, match each name to an organisation (exact normalised name or
alias, US market), record which lists it is on (claim partner_lists_named + a sells_leads_to edge from the network),
and for names we don't have, create a candidate record and a 'new entrant' card for a person to decide. Names that
look like an operator rather than a consumer brand ("... Servicing", "... Partners", "... Ventures", "Ltd") are
flagged. Banks, mortgage and insurance names are skipped. At most MAX_NEW_CARDS new cards a run (names new since the
last run first, then possible operators), so a backlog arrives a few dozen at a time; the rest wait for the next run.
Text from the page is data only.
"""
import hashlib
import html as htmllib
import re
from datetime import datetime, timezone

import httpx
from sqlalchemy import select

from . import models as m
from .jobs import job
from .normalise import compact, norm_domain
from .store import Store

SOURCES = [("Credible lending partners", "https://www.credible.com/lending-partners")]
METHOD = "partner_lists:v1"
MAX_NEW_CARDS = 40
USER_AGENT = "Mozilla/5.0 (compatible; market-map partner-list check)"
OPERATOR_LIKE = re.compile(r"servic|partners\b|ventures?\b|holdings?\b|management\b|\bltd\b|\blimited\b|funding\b|"
                           r"consulting|capital group", re.I)
SKIP = re.compile(r"\bbank\b|bancorp|mortgage|insurance|credit union|home loans?\b|student|\brefi\b|realty|"
                  r"american express|\bciti\b", re.I)
_HEAD = re.compile(r">([^<>]{1,120}?)(?:&#x27;|&#39;|'|’)s Partners</a>", re.I)
_LI = re.compile(r"<li[^>]*>(.*?)</li>", re.I | re.S)
_TAG = re.compile(r"<[^>]+>")


def parse(page: str) -> dict[str, dict]:
    """{network: {'names': [...], 'url': link to the network's own list}} from the HTML."""
    out: dict[str, dict] = {}
    heads = list(_HEAD.finditer(page))
    for i, h in enumerate(heads):
        network = htmllib.unescape(h.group(1)).strip()
        start, end = h.end(), heads[i + 1].start() if i + 1 < len(heads) else len(page)
        ul = re.search(r"<ul[^>]*>(.*?)</ul>", page[start:end], re.I | re.S)
        if not ul:
            continue
        a = page.rfind("<a", 0, h.start())
        href = re.search(r'href="([^"]+)"', page[a:h.start()]) if a >= 0 else None
        names = []
        for li in _LI.findall(ul.group(1)):
            name = re.sub(r"\s+", " ", htmllib.unescape(_TAG.sub(" ", li))).strip(" .,;")
            if 2 <= len(name) <= 120 and name not in names:
                names.append(name)
        if names and network not in out:
            out[network] = {"names": names, "url": htmllib.unescape(href.group(1)) if href else None}
    return out


def _variants(name: str) -> list[str]:
    """'Upgrade (Upgrade, Universal Credit)' → the name, the part before the bracket and each bracketed name."""
    out = [name]
    head = re.split(r"\s*[(\[]", name)[0].strip()
    if head and head != name:
        out.append(head)
    for inner in re.findall(r"[(\[]([^)\]]+)[)\]]", name):
        out += [x.strip() for x in re.split(r",|;", inner) if x.strip()]
    for part in re.split(r"\s+(?:d/b/a|dba)\s+", name, flags=re.I)[1:]:
        out.append(part.strip())
    return out


def match(store: Store, name: str) -> int | None:
    """One organisation for a listed name (US market), or None when there is none or more than one."""
    s = store.s
    found: set[int] = set()
    for v in _variants(name):
        d = norm_domain(v) if re.search(r"\.[a-z]{2,}$", v.strip(), re.I) else None
        if d:
            owner = store.domain_owner(d)
            if owner is not None and store.org(owner).market == "US":
                found.add(store.org(owner).id)
                continue
        key = compact(v)
        if not key:
            continue
        ids = set(s.scalars(select(m.NameAlias.entity_id).join(m.Organisation, m.Organisation.id == m.NameAlias.entity_id)
                            .where(m.NameAlias.alias_compact == key, m.Organisation.lifecycle != "merged",
                                   m.Organisation.market == "US")))
        found |= {store.org(i).id for i in ids}
        if found:
            break
    return next(iter(found)) if len(found) == 1 else None


def _latest(s, entity_id: int, attribute: str):
    return s.scalar(select(m.Claim).where(m.Claim.entity_id == entity_id, m.Claim.attribute == attribute,
                                          m.Claim.status == "accepted").order_by(m.Claim.id.desc()).limit(1))


def _network_org(store: Store, network: str, src: m.Source) -> m.Organisation:
    oid = match(store, network)
    if oid is not None:
        return store.org(oid)
    org = store.new_org(network, lifecycle="candidate")
    store.add_alias(org.id, network, None)
    store.role(org.id, "lead_network_pingtree", store.claim(org.id, "lender_type_text",
                                                            "lead network (publishes the lenders it sells leads to)",
                                                            src, confidence="medium", method=METHOD))
    return org


def _record(store: Store, org_id: int, lists: list[dict], src: m.Source) -> m.Claim | None:
    """partner_lists_named = every list the organisation is on; a new claim only when that changes."""
    old = _latest(store.s, org_id, "partner_lists_named")
    merged = {x["list"]: x for x in ((old.value if old is not None and isinstance(old.value, list) else []) + lists)}
    value = sorted(merged.values(), key=lambda x: x["list"])
    if old is not None and old.value == value:
        return old
    return store.claim(org_id, "partner_lists_named", value, src, confidence="high", method=METHOD)


def watch(store: Store, pages: dict[str, str] | None = None, max_new: int = MAX_NEW_CARDS) -> dict:
    """The scheduled job. pages = {url: html} for tests; otherwise each source is fetched."""
    s = store.s
    out = {"lists": {}, "matched": 0, "new_cards": 0, "waiting": 0, "skipped_unlikely": 0, "ambiguous_or_new": 0}
    home, store.market = store.market, "US"
    with job(s, "partner_lists", {"max_new": max_new}, store.actor) as ctx:
        unknown: dict[str, dict] = {}   # name -> {'lists': [...], 'new': bool}
        for title, url in SOURCES:
            if pages is not None:
                page = pages.get(url, "")
            else:
                r = httpx.get(url, headers={"User-Agent": USER_AGENT}, follow_redirects=True, timeout=60)
                r.raise_for_status()
                page = r.text
            lists = parse(page)
            if not lists:
                ctx.error(f"{title}: no partner lists found on the page (its layout may have changed)")
                continue
            now = datetime.now(timezone.utc)
            src = m.Source(source_type="site_read", url=url, title=f"{title}, {now:%d %b %Y}", retrieved_at=now,
                           content_sha256=hashlib.sha256(page.encode()).hexdigest())
            s.add(src)
            s.flush()
            for network, data in lists.items():
                net = _network_org(store, network, src)
                prev = _latest(s, net.id, "partner_list_snapshot")
                before = set((prev.value or {}).get("names", [])) if prev is not None else None
                if before != set(data["names"]):
                    store.claim(net.id, "partner_list_snapshot", {"names": data["names"], "url": data["url"]}, src,
                                confidence="high", method=METHOD)
                out["lists"][network] = len(data["names"])
                entry = {"list": network, "url": data["url"] or url}
                for name in data["names"]:
                    oid = match(store, name)
                    if oid is not None and oid != net.id:
                        c = _record(store, oid, [entry], src)
                        store.edge(net.id, oid, "sells_leads_to", "inferred", c,
                                   {"evidence": f"on {network}'s published partner list"})
                        out["matched"] += 1
                        continue
                    if SKIP.search(name):
                        out["skipped_unlikely"] += 1
                        continue
                    u = unknown.setdefault(name, {"lists": [], "new": False})
                    u["lists"].append(entry)
                    u["new"] = u["new"] or (before is not None and name not in before)
            ctx.wrote()
        # names we don't have: new since last run first, then possible operators, then the rest
        todo = []
        for name, u in unknown.items():
            key = f"new_entrant:partner_list:{compact(name)}"
            if s.scalar(select(m.ReviewItem.id).where(m.ReviewItem.dedupe_key == key)) is not None:
                continue   # a card exists (open or decided): never ask twice
            todo.append((not u["new"], not OPERATOR_LIKE.search(name), name, u, key))
        todo.sort(key=lambda t: (t[0], t[1], t[2].lower()))
        out["ambiguous_or_new"] = len(todo)
        for _, _, name, u, key in todo[:max_new]:
            src = s.scalar(select(m.Source).where(m.Source.url == SOURCES[0][1]).order_by(m.Source.id.desc()).limit(1))
            org = store.new_org(name, lifecycle="candidate")
            store.add_alias(org.id, name, None)
            c = _record(store, org.id, u["lists"], src)
            for e in u["lists"]:
                net_id = match(store, e["list"])
                if net_id is not None:
                    store.edge(net_id, org.id, "sells_leads_to", "inferred", c,
                               {"evidence": f"on {e['list']}'s published partner list"})
            operator = bool(OPERATOR_LIKE.search(name))
            names = ", ".join(e["list"] for e in u["lists"])
            reasons = [f"on the published partner list of {names} (it buys leads from them)"]
            if operator:
                reasons.append("the name looks like an operator, servicer or funder rather than a consumer brand: "
                               "research who it runs or funds")
            if u["new"]:
                reasons.append("new on the list since the last check")
            store.review("new_entrant", key,
                         f"On lead-gen partner lists{' (possible operator)' if operator else ''}: {name}", [org.id],
                         {"reasons": reasons, "url": u["lists"][0]["url"], "source": "partner_list",
                          "lists": [e["list"] for e in u["lists"]], "possible_operator": operator})
            out["new_cards"] += 1
            ctx.wrote(2)
        out["waiting"] = max(0, len(todo) - max_new)
        ctx.run.args = {**ctx.run.args, "result": out}
    store.market = home
    return out
