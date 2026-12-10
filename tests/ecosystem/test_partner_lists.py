"""Partner-list watcher with a made-up page in the Credible layout. Made-up names only."""
from sqlalchemy import select

from ecosystem import models as m
from ecosystem.partnerlists import SOURCES, parse, watch

URL = SOURCES[0][1]


def _page(lists: dict) -> str:
    out = ["<html><body><p>Intro</p>"]
    for net, names in lists.items():
        out.append(f'<p>Credible keeps this list up to date. Visit <a class="x" href="https://{net.lower()}.example/'
                   f'partners">{net}&#x27;s Partners</a>.</p><ul class="mb-16">')
        out += [f'<li class="mb-16 body">{n}</li>' for n in names]
        out.append("</ul>")
    return "".join(out) + "</body></html>"


def test_parse_reads_each_network_list():
    lists = parse(_page({"Kestrel Leads": ["Wren Loans", "Pike Servicing", "Wren Loans"], "Otter Media": ["Gnat Cash"]}))
    assert lists["Kestrel Leads"]["names"] == ["Wren Loans", "Pike Servicing"]
    assert lists["Kestrel Leads"]["url"] == "https://kestrel leads.example/partners"
    assert lists["Otter Media"]["names"] == ["Gnat Cash"]


def test_watch_records_known_lenders_and_cards_new_names(store):
    known = store.new_org("Wren Loans")
    store.s.flush()
    page = _page({"Kestrel Leads": ["Wren Loans", "Pike Servicing", "Heron Bank", "Moth Cash", "Vole Cash"]})
    out = watch(store, pages={URL: page}, max_new=2)
    assert out["matched"] == 1 and out["skipped_unlikely"] == 1 and out["new_cards"] == 2 and out["waiting"] == 1
    cur = store.s.scalar(select(m.Claim).where(m.Claim.entity_id == known.id, m.Claim.attribute == "partner_lists_named"))
    assert cur.value[0]["list"] == "Kestrel Leads"
    cards = list(store.s.scalars(select(m.ReviewItem).where(m.ReviewItem.kind == "new_entrant")))
    titles = sorted(c.title for c in cards)
    # the possible operator comes first
    assert any("possible operator" in t and "Pike Servicing" in t for t in titles)
    net = store.s.scalar(select(m.Organisation).where(m.Organisation.display_name == "Kestrel Leads"))
    assert store.s.scalar(select(m.Relationship).where(m.Relationship.from_id == net.id,
                                                       m.Relationship.to_id == known.id))
    # next run: the waiting name gets its card; existing cards are not repeated, even once decided
    cards[0].status = "rejected"
    out2 = watch(store, pages={URL: page}, max_new=2)
    assert out2["new_cards"] == 1 and out2["waiting"] == 0
    # a name new on the list since the last run is marked so
    out3 = watch(store, pages={URL: _page({"Kestrel Leads": ["Wren Loans", "Pike Servicing", "Heron Bank",
                                                             "Moth Cash", "Vole Cash", "Lark Credit"]})})
    new = store.s.scalar(select(m.ReviewItem).where(m.ReviewItem.title.like("%Lark Credit%")))
    assert out3["new_cards"] == 1 and any("new on the list" in r for r in new.payload["reasons"])


def test_layout_change_is_reported(store):
    out = watch(store, pages={URL: "<html>nothing here</html>"})
    run = store.s.scalar(select(m.JobRun).where(m.JobRun.job == "partner_lists").order_by(m.JobRun.id.desc()))
    assert out["lists"] == {} and "no partner lists" in run.errors[0]["message"]
