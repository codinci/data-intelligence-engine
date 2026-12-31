"""What the portal can show of the figures."""

import json
import uuid
from datetime import date

import pytest
from sqlalchemy import text, update
from sqlalchemy.dialects.postgresql import Range

from nuruiq_engine import portal_figures
from nuruiq_engine.models import Observation
from tests.conftest import Cms, reader_pass
from tests.test_observations import REPORT, decide, figures, publish

FOREST = "environment.forest_cover.area"


def ask(portal, **query):
    answer = portal.request("POST", "/v1/observations/search", json.dumps(query).encode())
    assert answer.status_code == 200, answer.text
    return answer.json()


def values(portal, **query):
    return [one["value"] for one in ask(portal, **query)["items"]]


def another(cms, content=REPORT, **metadata):
    other = Cms(cms.client)
    publish(other, content, **metadata)
    return other


def table(*rows):
    return "\n".join(["Country,Year,Forest area (ha)", *rows, ""]).encode()


def test_only_certain_figures_are_public(cms, portal):
    publish(cms, title="Forests")
    answer = ask(portal)
    (kenya,) = answer.pop("items")
    assert answer == {
        "total": 1,
        "documents": {
            cms.document_uuid: {"title": "Forests", "bundle": "dataset", "is_restricted": False}
        },
        "measures": [
            {"key": FOREST, "indicator": "Forest cover", "measure": "Forest area", "count": 1}
        ],
        "places": [{"key": "KE", "name": "Kenya", "count": 1}],
    }
    assert kenya | {"id": 0} == {
        "id": 0,
        "document_uuid": cms.document_uuid,
        "indicator_key": "environment.forest_cover",
        "indicator": "Forest cover",
        "measure_key": "area",
        "measure": "Forest area",
        "value": "500",
        "unit": "ha",
        "quote": "Kenya | 2020 | Forest area (ha) | 500",
        "period": "2020",
        "period_start": "2020-01-01",
        "period_end": "2021-01-01",
        "place": "Kenya",
        "place_code": "KE",
        "page": None,
        "block": None,
        "row": 2,
        "is_confirmed": False,
        "conflicts": [],
    }


def test_people_decide_what_is_public(cms, portal):
    publish(cms)
    kenya, ethiopia = (one["id"] for one in figures(cms)["items"])
    decide(cms, "confirmed", ethiopia)
    assert [(o["value"], o["is_confirmed"]) for o in ask(portal)["items"]] == [
        ("700", True),
        ("500", False),
    ]
    decide(cms, "rejected", kenya)
    assert values(portal) == ["700"]


@pytest.mark.parametrize("change", ["restricted", "removed", "replaced"])
def test_what_is_not_public_is_gone_at_once(cms, portal, change):
    publish(cms)
    assert ask(portal)["total"] == 1
    if change == "removed":
        cms.remove()
    elif change == "restricted":
        cms.send(REPORT, revision_id=2, access_level="restricted")
    else:
        # Registered, but not read yet.
        cms.send(REPORT, revision_id=2)
    nothing = {"total": 0, "items": [], "documents": {}, "measures": [], "places": []}
    assert ask(portal) == nothing
    assert ask(portal, document_uuid=cms.document_uuid) == nothing


def test_nothing_tells_of_a_restricted_document(cms, portal):
    publish(cms)
    hidden = another(cms, REPORT.replace(b"500", b"600"), access_level="restricted")
    # The CMS learns of it, and decides who may see it.
    assert len(figures(cms)["items"][0]["conflicts"]) == 1
    answer = ask(portal)
    assert answer["items"][0]["conflicts"] == []
    assert hidden.document_uuid not in json.dumps(answer)
    assert ask(portal, document_uuid=hidden.document_uuid)["total"] == 0
    assert ask(portal, document_uuid=str(uuid.uuid4()))["total"] == 0


def test_readers_see_what_their_pass_allows(cms, portal):
    me, somebody = str(uuid.uuid4()), str(uuid.uuid4())
    publish(cms, title="Open")
    mine = another(
        cms, REPORT.replace(b"500", b"600"), title="Mine", access_level="restricted", owner=me
    )
    other = another(
        cms,
        REPORT.replace(b"500", b"700"),
        title="Other",
        access_level="restricted",
        owner=somebody,
    )
    nobodys = another(cms, REPORT.replace(b"500", b"800"), access_level="restricted")

    def seen(**query):
        answer = ask(portal, places=["KE"], **query)
        everything = json.dumps(answer)
        values = sorted(one["value"] for one in answer["items"])
        # The counts and the contradictions say the same as the list.
        assert answer["total"] == answer["places"][0]["count"] == len(values)
        for one in answer["items"]:
            against = sorted(c["value"] for c in one["conflicts"])
            assert against == [v for v in values if v != one["value"]]
        for value, document in (("600", mine), ("700", other), ("800", nobodys)):
            assert (document.document_uuid in everything) == (value in values)
        return values

    assert seen() == ["500"]
    assert seen(reader=reader_pass(me)) == ["500", "600"]
    assert seen(reader=reader_pass(somebody)) == ["500", "700"]
    assert seen(reader=reader_pass(str(uuid.uuid4()))) == ["500"]
    assert seen(reader=reader_pass(me, "all")) == ["500", "600", "700", "800"]
    documents = ask(portal, reader=reader_pass(me))["documents"]
    assert {one["title"]: one["is_restricted"] for one in documents.values()} == {
        "Open": False,
        "Mine": True,
    }
    newest = ask(portal, places=["KE"], newest=True, reader=reader_pass(me))
    assert newest["total"] == 2


def test_public_documents_that_disagree_are_named(cms, portal):
    publish(cms, title="Mine")
    other = another(cms, REPORT.replace(b"500", b"600"), title="Other")
    answer = ask(portal, document_uuid=cms.document_uuid)
    (kenya,) = answer["items"]
    (conflict,) = kenya["conflicts"]
    assert conflict | {"id": 0} == {
        "id": 0,
        "document_uuid": other.document_uuid,
        "value": "600",
        "unit": "ha",
        "page": None,
        "row": 2,
    }
    assert answer["documents"][other.document_uuid]["title"] == "Other"


def test_a_doubtful_figure_contradicts_nothing_in_public(cms, portal):
    publish(cms)
    # The first row is shorter, so nobody knows whether it was read well.
    another(cms, b"Forest\n" + REPORT.replace(b"500", b"600"))
    assert len(figures(cms)["items"][0]["conflicts"]) == 1
    assert ask(portal)["items"][0]["conflicts"] == []


def test_filters_and_what_one_can_choose(cms, portal):
    publish(cms, table("Kenya,2020,500", "Kenya,2010,400", "Uganda,2020,300"))
    rain = b"Country,Year,Annual greenhouse gas emissions (t CO2e)\nKenya,2020,7\n"
    another(cms, rain)
    assert values(portal, measures=[FOREST]) == ["500", "400", "300"]
    assert values(portal, measures=[FOREST], places=["UG"]) == ["300"]
    assert values(portal, measures=[FOREST], from_year=2015) == ["500", "300"]
    assert values(portal, measures=[FOREST], to_year=2015) == ["400"]
    assert values(portal, from_year=2010, to_year=2010) == ["400"]

    answer = ask(portal, measures=[FOREST], places=["UG"])
    # Each without the choice of its own kind, so that one can choose more.
    assert {one["key"]: one["count"] for one in answer["places"]} == {"KE": 2, "UG": 1}
    assert {one["key"]: one["count"] for one in answer["measures"]} == {FOREST: 1}


def test_pages(cms, portal):
    publish(cms, table(*(f"Kenya,{year},{year}" for year in range(2000, 2007))))
    assert values(portal, limit=3) == ["2006", "2005", "2004"]
    assert values(portal, limit=3, offset=6) == ["2000"]
    # In the order of the document.
    assert values(portal, limit=2, document_uuid=cms.document_uuid) == ["2000", "2001"]


@pytest.mark.parametrize(
    "query",
    [
        {"from_year": 2020, "to_year": 2010},
        {"from_year": "2020"},
        {"to_year": 9999},
        {"limit": 5_001},
        {"offset": 10_001},
        {"measures": ["forest"]},
        {"places": ["K\x00"]},
        {"document_uuid": "x"},
        {"status": "needs_review"},
    ],
)
def test_wrong_queries_are_refused(portal, query):
    path = "/v1/observations/search"
    assert portal.request("POST", path, json.dumps(query).encode()).status_code == 422


def test_only_the_portal_may_ask(cms):
    assert cms.request("POST", "/v1/observations/search", b"{}").status_code == 401


def test_queries_that_take_too_long_together_are_no_empty_answer(cms, portal, monkeypatch):
    publish(cms)

    def slow(session, ids):
        # Each of them alone would be fast enough.
        for _ in range(4):
            session.execute(text("SELECT pg_sleep(0.2)"))
        return {}

    monkeypatch.setattr(portal_figures, "TIMEOUT_MS", 500)
    with monkeypatch.context() as patch:
        patch.setattr(portal_figures, "_documents", slow)
        answer = portal.request("POST", "/v1/observations/search", b"{}")
        assert (answer.status_code, answer.json()["type"]) == (
            503,
            "urn:nuruiq:problem:figures_unavailable",
        )
    # The next one gets a connection that works.
    assert ask(portal)["total"] == 1


def test_only_the_newest_revision_counts(cms, portal, session):
    """Also in the moment before the figures of the old one are marked."""
    publish(cms)
    other = another(cms, REPORT.replace(b"500", b"600"))
    other.send(REPORT, revision_id=2)
    session.execute(update(Observation).values(is_current=True))
    session.commit()
    answer = ask(portal)
    assert [one["value"] for one in answer["items"]] == ["500"]
    assert answer["items"][0]["conflicts"] == []
    assert [answer["total"], answer["measures"][0]["count"], answer["places"][0]["count"]] == [
        1
    ] * 3


def test_the_newest_figures_of_each_place(cms, portal):
    kenya = ["Kenya,2020,500", "Kenya,2010,400"]
    uganda = ["Uganda,2015,300", "Uganda,2090,900"]
    publish(cms, table(*kenya, *uganda, "Atlantis,2020,1"))
    another(cms, table("Kenya,2020,600", "Kenya,2019,450"))
    # What they say about the same year is all there. The future is not known yet.
    assert sorted(values(portal, newest=True)) == ["300", "500", "600"]
    assert len(ask(portal, newest=True, places=["KE"])["items"][0]["conflicts"]) == 1
    assert values(portal, newest=True, to_year=2012) == ["400"]
    assert values(portal, newest=True, places=["UG"]) == ["300"]

    answer = ask(portal, newest=True, places=["UG"])
    assert answer["total"] == 1
    assert {one["key"]: one["count"] for one in answer["places"]} == {"KE": 2, "UG": 1}


def test_a_long_period_is_not_newer_than_a_year_in_it(cms, portal, session):
    publish(cms, table("Kenya,2024,400", "Kenya,2023,500"))
    long = update(Observation).where(Observation.value == 400)
    session.execute(long.values(period=Range(date(1990, 1, 1), date(2025, 1, 1))))
    session.commit()
    assert values(portal) == ["500", "400"]
    assert values(portal, newest=True) == ["500"]


def test_a_newer_figure_that_is_not_public_does_not_replace_one(cms, portal):
    publish(cms, table("Kenya,2020,500"))
    another(cms, table("Kenya,2022,700"), access_level="restricted")
    assert values(portal, newest=True) == ["500"]


def test_the_pack_says_what_a_dashboard_shows(cms, portal):
    answer = portal.request("GET", "/v1/domains")
    assert answer.status_code == 200
    (environment,) = answer.json()["domains"]
    assert (environment["key"], environment["name"]) == ("environment", "Environment")
    assert environment["dashboard"][0] == {
        "key": "environment.forest_cover.share",
        "indicator": "Forest cover",
        "measure": "Forest as a share of the land area",
        "unit": "%",
    }
    assert cms.request("GET", "/v1/domains").status_code == 401
