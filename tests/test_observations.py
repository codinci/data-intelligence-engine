"""Figures from a registered file to the answer that the CMS shows."""

import json
import threading
import uuid

import pytest
from sqlalchemy import func, select

from nuruiq_engine import jobs, observation_store, worker
from nuruiq_engine.db import session_factory
from nuruiq_engine.models import Observation, ObservationReview, Section
from tests.conftest import Cms

REPORT = b"""Country,Year,Forest area (ha),Remark
Kenya,2020,500,
Uganda,2020,..,
Ethiopia,,700,
"""
EDITOR = str(uuid.uuid4())


def publish(cms, content=REPORT, **metadata):
    metadata = {"domain": "environment", "language": "en"} | metadata
    response = cms.send(content, **metadata)
    worker.process(response.json()["job_id"])
    return cms.status().json()


def post(cms, action, body):
    path = f"/v1/documents/{cms.document_uuid}/observations/{action}"
    return cms.request("POST", path, json.dumps(body).encode())


def figures(cms, **query):
    response = post(cms, "search", query)
    assert response.status_code == 200, response.text
    return response.json()


def decide(cms, decision, *ids):
    return post(cms, "review", {"ids": ids, "decision": decision, "reviewer": EDITOR})


def test_figures_are_stored_with_their_source(cms, session):
    status = publish(cms)
    assert status["observations"] == {
        "accepted": 1,
        "needs_review": 1,
        "confirmed": 0,
        "rejected": 0,
    }
    answer = figures(cms)
    kenya, ethiopia = answer["items"]
    assert (answer["revision_id"], answer["next"]) == (1, None)
    assert kenya | {"id": 0} == {
        "id": 0,
        "indicator_key": "environment.forest_cover",
        "indicator": "Forest cover",
        "measure_key": "area",
        "measure": "Forest area",
        "value": "500",
        "unit": "ha",
        "raw_text": "500 ha",
        "quote": "Kenya | 2020 | Forest area (ha) | 500",
        "period": "2020",
        "period_start": "2020-01-01",
        "period_end": "2021-01-01",
        "place": "Kenya",
        "place_code": "KE",
        "page": None,
        "block": None,
        "row": 2,
        "headings": [],
        "method": "table",
        "doubts": [],
        "confidence": 0.95,
        "status": "accepted",
        "pack_version": "1.0.0",
        "schema_version": 1,
        "conflicts": [],
    }
    # The year is missing, and stays missing. There is no row for Uganda at all.
    assert (ethiopia["period"], ethiopia["period_start"], ethiopia["status"]) == (
        None,
        None,
        "needs_review",
    )
    assert ethiopia["doubts"] == ["period_missing"]
    stored = session.scalars(select(Observation)).all()
    section = session.scalars(select(Section)).one()
    assert {o.section_id for o in stored} == {section.id}


def test_nothing_in_a_doubtful_file_is_accepted(cms):
    # The title makes the first row shorter than the others.
    status = publish(cms, b"Forest\n" + REPORT)
    assert status["status"] == "needs_review"
    assert status["observations"]["accepted"] == 0


@pytest.mark.parametrize(("domain", "total"), [("environment", 2), (None, 2), ("agriculture", 0)])
def test_the_domain_says_what_to_look_for(cms, domain, total):
    assert sum(publish(cms, domain=domain)["observations"].values()) == total


def test_the_country_of_a_document_is_a_hint(cms):
    content = b"Year,Forest area (ha)\n2020,500\n2021,600\n"
    publish(cms, content, countries=["KE"])
    assert [(o["place"], o["place_code"]) for o in figures(cms)["items"]] == [(None, "KE")] * 2
    other = Cms(cms.client)
    publish(other, content, countries=["KE", "UG"])
    assert [o["place_code"] for o in figures(other)["items"]] == [None, None]


def test_pages_of_figures(cms):
    rows = "".join(f"Kenya,{1950 + i},{i + 1}00\n" for i in range(60))
    publish(cms, f"Country,Year,Forest area (ha)\n{rows}".encode())
    first = figures(cms, limit=50)
    second = figures(cms, limit=50, after=first["next"])
    assert [len(first["items"]), len(second["items"]), second["next"]] == [50, 10, None]
    assert first["counts"]["accepted"] == 60
    assert figures(cms, status="needs_review")["items"] == []


def test_a_decision_holds_when_the_file_is_read_again(cms, session):
    publish(cms)
    kenya, ethiopia = figures(cms)["items"]
    answer = decide(cms, "confirmed", ethiopia["id"])
    assert answer.json()["counts"]["confirmed"] == 1
    assert decide(cms, "rejected", kenya["id"]).status_code == 200
    # The last decision counts, and the first is not forgotten.
    assert decide(cms, "confirmed", kenya["id"]).status_code == 200
    assert [r.decision for r in session.scalars(select(ObservationReview))] == [
        "confirmed",
        "rejected",
        "confirmed",
    ]

    worker.process(cms.reprocess().json()["job_id"])
    again = figures(cms)
    assert [o["status"] for o in again["items"]] == ["confirmed", "confirmed"]
    assert again["items"][0]["id"] != kenya["id"]
    # The same file in a new revision too, but not in another document.
    publish(cms, revision_id=2)
    assert figures(cms)["counts"]["confirmed"] == 2
    other = Cms(cms.client)
    publish(other)
    assert figures(other)["counts"]["confirmed"] == 0


def test_a_decision_does_not_hold_for_what_is_read_in_another_way(cms, monkeypatch):
    publish(cms)
    decide(cms, "confirmed", *[o["id"] for o in figures(cms)["items"]])
    publish(cms, REPORT.replace(b"2020", b"2021"), revision_id=2)
    assert figures(cms)["counts"]["confirmed"] == 0


def test_a_decision_about_figures_that_are_gone(cms, session):
    publish(cms)
    kenya, ethiopia = figures(cms)["items"]
    worker.process(cms.reprocess().json()["job_id"])
    new = figures(cms)["items"][0]
    # All or none.
    response = decide(cms, "confirmed", new["id"], ethiopia["id"])
    assert response.status_code == 409
    assert response.json()["type"].endswith(":observations_changed")
    assert figures(cms)["counts"]["confirmed"] == 0
    assert session.scalar(select(func.count()).select_from(ObservationReview)) == 0
    assert kenya["id"] != new["id"]


def test_a_document_cannot_change_figures_of_another(cms):
    publish(cms)
    other = Cms(cms.client)
    publish(other)
    ids = [o["id"] for o in figures(cms)["items"]]
    assert decide(other, "rejected", *ids).status_code == 409
    assert figures(cms)["counts"]["rejected"] == 0


def test_conflicting_figures_are_kept_and_reported(cms):
    publish(cms)
    other = Cms(cms.client)
    publish(other, REPORT.replace(b"500", b"600"), access_level="restricted")
    close = Cms(cms.client)
    publish(close, REPORT.replace(b"500", b"502"))

    (kenya, ethiopia) = figures(cms)["items"]
    (conflict,) = kenya["conflicts"]
    assert (conflict["document_uuid"], conflict["value"], conflict["unit"], conflict["row"]) == (
        other.document_uuid,
        "600",
        "ha",
        2,
    )
    # Without a year, nobody can say that two figures are about the same thing.
    assert ethiopia["conflicts"] == []
    # What a person rejected, and what is withdrawn, contradicts nothing.
    decide(other, "rejected", conflict["id"])
    assert figures(cms)["items"][0]["conflicts"] == []
    decide(other, "confirmed", conflict["id"])
    assert len(figures(cms)["items"][0]["conflicts"]) == 1
    other.remove()
    assert figures(cms)["items"][0]["conflicts"] == []


def test_an_old_revision_contradicts_nothing(cms):
    publish(cms)
    other = Cms(cms.client)
    publish(other, REPORT.replace(b"500", b"600"))
    # Its new file is registered, but was not read yet.
    other.send(REPORT, revision_id=2)
    assert figures(cms)["items"][0]["conflicts"] == []
    assert figures(other)["items"] == []


def test_a_withdrawn_document_leaves_no_figures_and_no_decisions(cms, session):
    publish(cms)
    decide(cms, "confirmed", *[o["id"] for o in figures(cms)["items"]])
    publish(cms, REPORT.replace(b"500", b"600"), revision_id=2)
    decide(cms, "confirmed", *[o["id"] for o in figures(cms)["items"]])
    # Only the first revision goes, and with it what was decided about its file.
    assert cms.remove(1).status_code == 204
    assert session.scalar(select(func.count()).select_from(ObservationReview)) == 2
    session.rollback()
    cms.remove(2)
    for table in (Observation, ObservationReview):
        assert session.scalar(select(func.count()).select_from(table)) == 0
    assert post(cms, "search", {}).status_code == 404


def test_a_file_that_fails_has_no_figures(cms):
    publish(cms)
    status = publish(cms, b"%PDF-1.7 pretending", revision_id=2)
    assert (status["status"], status["observations"]) == ("failed", None)
    assert figures(cms)["items"] == []


def test_what_was_not_searched_is_not_hidden(cms, monkeypatch):
    monkeypatch.setattr(observation_store, "MAX_OBSERVATIONS", 1)
    status = publish(cms)
    assert status["warnings"] == ["figures_incomplete"]
    assert sum(status["observations"].values()) == 1


def test_the_text_is_stored_when_there_is_no_time_for_figures(cms, session, monkeypatch):
    monkeypatch.setattr("nuruiq_engine.extraction.ROWS_PER_SECTION", 1)
    monkeypatch.setattr(worker.settings, "soft_time_limit_seconds", 0)
    status = publish(cms)
    assert (status["status"], status["warnings"]) == ("completed", ["figures_incomplete"])
    assert session.scalar(select(func.count()).select_from(Section)) == 4


@pytest.mark.parametrize(
    "body",
    [
        b"",
        b"[]",
        b'{"limit": 101}',
        b'{"after": -1}',
        b'{"status": "queued"}',
        b'{"query": "x"}',
        b'{"after": 99999999999999999999}',
    ],
)
def test_wrong_queries_are_refused(cms, body):
    publish(cms)
    path = f"/v1/documents/{cms.document_uuid}/observations/search"
    assert cms.request("POST", path, body).status_code == 422


@pytest.mark.parametrize(
    "change",
    [{"ids": []}, {"ids": [0]}, {"ids": [1] * 101}, {"decision": "accepted"}, {"reviewer": "me"}],
)
def test_wrong_decisions_are_refused(cms, change):
    publish(cms)
    body = {"ids": [1], "decision": "confirmed", "reviewer": EDITOR} | change
    assert post(cms, "review", body).status_code == 422


def test_figures_need_a_signature(cms):
    publish(cms)
    path = f"/v1/documents/{cms.document_uuid}/observations/search"
    assert cms.client.post(path, content=b"{}").status_code == 401


def test_a_decision_waits_for_the_file_that_is_read_again(cms, session):
    """It is about the old figures then, so it must not be stored for the new ones."""
    publish(cms)
    ids = [o["id"] for o in figures(cms)["items"]]
    job_id = uuid.UUID(cms.reprocess().json()["job_id"])
    answers = []
    with session_factory().begin() as reading:
        job = jobs.claim(reading, job_id, worker.timedelta(seconds=60))
        reading.execute(Section.__table__.delete())
        thread = threading.Thread(
            target=lambda: answers.append(decide(cms, "confirmed", *ids).status_code)
        )
        thread.start()
        thread.join(1)
        assert thread.is_alive(), answers
        assert job is not None
    thread.join(10)
    assert answers == [409]
    assert session.scalar(select(func.count()).select_from(ObservationReview)) == 0
