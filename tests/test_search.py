"""Against a real OpenSearch, because the rules about access are a part of its query."""

import json
import subprocess
import sys
import uuid

import pytest
from pydantic import SecretStr
from sqlalchemy import insert, select

from nuruiq_engine import places, search_index
from nuruiq_engine.config import Settings, get_settings
from nuruiq_engine.models import DocumentVersion, SearchChange, Section
from nuruiq_engine.search_index import ALIAS, OpenSearch, Refused, SearchUnavailable, pieces
from nuruiq_engine.worker import process, update_index
from tests.conftest import Cms, reader_pass

REPORT = b"Country,Year,Forest area (ha)\nKenya,2022,5226000\nDrained Wetlands,2022,..\n"


@pytest.fixture(autouse=True)
def opensearch():
    # One index for all tests: what is left of others is no longer in the database.
    with OpenSearch(get_settings().search_url, timeout=30) as client:
        for index in client.indices():
            client.drop(index.name)
        yield client


def publish(cms, content=REPORT, *, document=None, update=True, **metadata):
    cms.document_uuid = document or str(uuid.uuid4())
    answer = cms.send(content, **({"language": "en"} | metadata))
    assert answer.status_code == 202, answer.text
    process(answer.json()["job_id"])
    if update:
        update_index()
    return cms.document_uuid


def ask(portal, **query):
    answer = portal.request("POST", "/v1/search", json.dumps(query).encode())
    assert answer.status_code == 200, answer.text
    return answer.json()


def titles(portal, **query):
    return [item["title"] for item in ask(portal, **query)["items"]]


def facet(answer, name):
    return {one["key"]: one["count"] for one in answer["facets"][name]}


def test_a_document_is_found_with_its_passage(cms, portal):
    document = publish(
        cms,
        title="Forests of Kenya",
        countries=["KE"],
        domain="environment",
        publication_date="2023-05-01",
        source_url="https://example.org/a",
        licence="CC-BY-4.0",
    )
    publish(cms, b"a\nnothing about it\n", title="Other")
    answer = ask(portal, q="wetland")
    assert answer["total"] == 1
    (item,) = answer["items"]
    (passage,) = item.pop("passages")
    assert item == {
        "document_uuid": document,
        "title": "Forests of Kenya",
        "bundle": "dataset",
        "domain": "environment",
        "countries": ["KE"],
        "indicators": ["environment.forest_cover"],
        "language": "en",
        "licence": "CC-BY-4.0",
        "publication_date": "2023-05-01",
        "source_url": "https://example.org/a",
        "is_restricted": False,
        "is_doubtful": False,
        "is_cut": False,
    }
    assert (passage["row_start"], passage["row_end"], passage["page"]) == (1, 3, None)
    assert [part["text"] for part in passage["text"] if part["is_match"]] == ["Wetlands"]


@pytest.mark.parametrize(
    ("q", "is_found"),
    [
        ("", True),
        ("   ", True),
        ("forests", True),
        ("FOREST wetland", True),
        # From the title and the country, with a word of the text.
        ("overview wetlands", True),
        ("kenya drained", True),
        ("forest volcano", False),
        # Cells of a table are apart, and a comma in a cell is a part of its number.
        ("5226000", True),
        ('"2022 5226000"', True),
        ("2,022", False),
        ('"forest area"', True),
        ('"area forest"', False),
        # Nothing of this is a mistake, and nothing of it is an operator.
        ('"forest', True),
        ("forest -wetlands", True),
        ("forest | volcano", False),
        ("fores*", False),
        ("volcan~ (", False),
        ("access_level:restricted", False),
        ("*:*", False),
    ],
)
def test_what_words_find(cms, portal, q, is_found):
    publish(cms, title="Overview", countries=["KE"])
    assert ask(portal, q=q)["total"] == is_found


def test_html_in_a_document_stays_text(cms, portal):
    publish(cms, b"a\n<b>forest</b> <script>alert(1)</script>\n")
    (item,) = ask(portal, q="forest")["items"]
    text = item["passages"][0]["text"]
    assert "".join(part["text"] for part in text) == "a\n<b>forest</b> <script>alert(1)</script>"
    assert [part["text"] for part in text if part["is_match"]] == ["forest"]


def test_nothing_tells_of_a_restricted_document(cms, portal):
    publish(cms, title="Open", countries=["KE"])
    for level in ("restricted", "secret", None):
        publish(cms, title="Closed", access_level=level, countries=["UG"], language="sw")
    for query in ({}, {"q": "forest"}, {"countries": ["UG"]}, {"q": "closed"}):
        answer = ask(portal, **query)
        assert "Closed" not in json.dumps(answer)
        assert facet(answer, "countries") in ({"KE": 1}, {})
        assert facet(answer, "languages") in ({"en": 1}, {})
    assert ask(portal)["total"] == 1
    assert ask(portal, countries=["UG"])["total"] == 0


def test_readers_find_what_their_pass_allows(cms, portal):
    me, somebody = str(uuid.uuid4()), str(uuid.uuid4())
    publish(cms, title="Open", owner=somebody)
    publish(cms, title="Mine", access_level="restricted", owner=me, countries=["UG"])
    publish(cms, title="Other", access_level="restricted", owner=somebody, countries=["KE"])
    publish(cms, title="Nobody's", access_level="restricted")

    def seen(**query):
        answer = ask(portal, q="forest", **query)
        found = {one["title"]: one["is_restricted"] for one in answer["items"]}
        assert answer["total"] == len(found)
        assert ("Mine" in found) == ("UG" in facet(answer, "countries"))
        assert ("Other" in found) == ("KE" in facet(answer, "countries"))
        assert me not in json.dumps(answer)
        return found

    assert seen() == {"Open": False}
    assert seen(reader=None) == {"Open": False}
    assert seen(reader=reader_pass(me)) == {"Open": False, "Mine": True}
    assert seen(reader=reader_pass(somebody)) == {"Open": False, "Other": True}
    assert seen(reader=reader_pass(str(uuid.uuid4()))) == {"Open": False}
    everything = {"Open": False, "Mine": True, "Other": True, "Nobody's": True}
    assert seen(reader=reader_pass(me, "all")) == everything


def test_a_document_can_get_another_owner(cms, portal):
    me, somebody = str(uuid.uuid4()), str(uuid.uuid4())
    publish(cms, title="Moved", access_level="restricted", owner=me)
    assert titles(portal, reader=reader_pass(me)) == ["Moved"]
    # The same revision again: a person was deleted, and somebody else got the documents.
    known = cms.metadata(REPORT, title="Moved", language="en", access_level="restricted")
    assert cms.send(REPORT, metadata=known | {"owner": somebody}).status_code == 200
    assert titles(portal, reader=reader_pass(me)) == []
    assert titles(portal, reader=reader_pass(somebody)) == []
    update_index()
    assert titles(portal, reader=reader_pass(me)) == []
    assert titles(portal, reader=reader_pass(somebody)) == ["Moved"]
    assert cms.send(REPORT, metadata=known).status_code == 200
    update_index()
    assert titles(portal, reader=reader_pass(somebody)) == []


@pytest.mark.parametrize("change", ["restricted", "withdrawn"])
def test_a_change_counts_before_the_index_knows_it(cms, portal, change):
    document = publish(cms, title="Was open", countries=["KE"])
    assert ask(portal)["total"] == 1
    if change == "restricted":
        publish(cms, document=document, update=False, revision_id=2, access_level="restricted")
    else:
        assert cms.remove().status_code == 204
    # Nobody has updated the index, and it still has the document.
    answer = ask(portal)
    assert (answer["total"], facet(answer, "countries")) == (0, {})
    update_index()
    answer = ask(portal)
    assert (answer["total"], facet(answer, "countries")) == (0, {})


def test_a_new_revision_replaces_the_old_one(cms, portal):
    document = publish(cms, title="First")
    publish(cms, b"a\nabout volcanoes\n", document=document, revision_id=2, title="Second")
    assert titles(portal) == ["Second"]
    assert titles(portal, q="wetland") == []
    assert titles(portal, q="volcano") == ["Second"]


def test_a_document_that_cannot_be_read_is_found_by_its_title(cms, portal):
    publish(cms, b"%PDF-", title="Scanned forest map")
    (item,) = ask(portal, q="map")["items"]
    assert item["passages"] == []


def test_a_table_that_may_be_misread_is_not_searched(cms, portal):
    publish(cms, b"1,50;2,50\n3,50;volcano,50\n", title="Doubtful")
    assert titles(portal, q="volcano") == []
    assert ask(portal, q="doubtful")["items"][0]["is_doubtful"] is True


def test_filters_and_counts(cms, portal):
    publish(cms, title="A", countries=["KE", "UG"], publication_date="2023-01-01")
    publish(cms, title="B", countries=["UG"], publication_date="2024-01-01", bundle="article")
    publish(cms, b"a\nb\n", title="C", publication_date="2024-06-01")
    answer = ask(portal, countries=["KE"])
    assert [item["title"] for item in answer["items"]] == ["A"]
    # The other countries stay on offer; the rest counts only what the filter leaves.
    assert facet(answer, "countries") == {"KE": 1, "UG": 2}
    assert facet(answer, "years") == {2023: 1}
    assert facet(ask(portal), "bundles") == {"dataset": 2, "article": 1}
    assert facet(ask(portal), "indicators") == {"environment.forest_cover": 2}
    assert titles(portal, countries=["KE", "UG"], sort="newest") == ["B", "A"]
    assert titles(portal, countries=["UG"], years=[2024]) == ["B"]
    assert titles(portal, countries=["UG"], years=[2019]) == []
    names = {one["key"]: one["name"] for one in answer["facets"]["countries"]}
    assert names == {"KE": "Kenya", "UG": "Uganda"}
    assert answer["facets"]["indicators"][0]["name"] == "Forest cover"


def test_only_certain_figures_are_a_filter(cms, portal):
    # The year has a doubt, so a person has to look first.
    document = publish(cms, b"Country,Year,Forest area (ha)\nKenya,,5226000\n")
    assert facet(ask(portal), "indicators") == {}
    path = f"/v1/documents/{document}/observations/"
    found = cms.request("POST", path + "search", b"{}").json()["items"]
    decision = {
        "decision_id": str(uuid.uuid4()),
        "ids": [one["id"] for one in found],
        "decision": "confirmed",
        "reviewer": str(uuid.uuid4()),
    }
    assert cms.request("POST", path + "review", json.dumps(decision).encode()).is_success
    update_index()
    assert facet(ask(portal), "indicators") == {"environment.forest_cover": 1}


def test_pages_do_not_overlap(cms, portal):
    for number in range(5):
        publish(cms, title=str(number), update=False)
    update_index()
    seen = [title for offset in (0, 2, 4) for title in titles(portal, offset=offset, limit=2)]
    assert sorted(seen) == ["0", "1", "2", "3", "4"]
    assert ask(portal, offset=4, limit=2)["total"] == 5


def test_a_lost_index_is_built_again(cms, portal, opensearch, monkeypatch):
    monkeypatch.setattr(search_index, "BATCH", 2)
    for number in range(5):
        publish(cms, title=str(number), countries=["KE"], update=False)
    withdrawn = publish(cms, title="withdrawn")
    assert cms.remove().status_code == 204
    update_index()
    before = ask(portal, q="forest")
    (old,) = opensearch.indices()
    opensearch.drop(old.name)
    assert portal.request("POST", "/v1/search", b"{}").status_code == 503
    update_index()
    (new,) = opensearch.indices()
    assert new.name != old.name
    assert new.is_live
    after = ask(portal, q="forest")
    assert (after["total"], after["facets"]) == (5, before["facets"])
    assert withdrawn not in json.dumps(after)


def test_another_structure_gets_a_new_index_while_the_old_one_answers(
    cms, portal, opensearch, monkeypatch
):
    monkeypatch.setattr(search_index, "BATCH", 1)
    first = publish(cms, title="First")
    publish(cms, title="Second")
    monkeypatch.setattr(search_index, "FINGERPRINT", "new")
    # No time at all: one step at a time.
    assert search_index.update_index(0) is True
    old, new = sorted(opensearch.indices(), key=lambda index: not index.is_live)
    assert (old.is_live, new.is_live, new.fingerprint) == (True, False, "new")
    assert ask(portal)["total"] == 2
    # What changes meanwhile reaches both.
    publish(cms, document=first, update=False, revision_id=2, title="Changed")
    while search_index.update_index(0):
        assert sorted(titles(portal)) in (["Changed", "Second"], ["Second"])
    assert [(i.is_live, i.fingerprint) for i in opensearch.indices()] == [(True, "new")]
    assert sorted(titles(portal)) == ["Changed", "Second"]


def test_building_by_hand(cms, portal, opensearch):
    publish(cms)
    (old,) = opensearch.indices()
    search_index.rebuild()
    assert [i.is_live for i in opensearch.indices()] == [True]
    assert opensearch.indices()[0].number == old.number + 1
    assert ask(portal)["total"] == 1


def test_only_one_writer(cms, session):
    publish(cms, update=False)
    with search_index._only_writer(wait=True):
        update_index()
        assert session.query(SearchChange).count() > 0
    session.rollback()
    update_index()
    assert session.query(SearchChange).count() == 0


def test_a_change_during_the_update_is_not_lost(cms, portal, monkeypatch):
    document = publish(cms, title="First")
    publish(cms, document=document, update=False, revision_id=2, title="Second")
    entry = search_index.entry

    def slow(session, document_id):
        body = entry(session, document_id)
        monkeypatch.setattr(search_index, "entry", entry)
        publish(cms, document=document, update=False, revision_id=3, access_level="restricted")
        return body

    monkeypatch.setattr(search_index, "entry", slow)
    update_index()
    assert ask(portal)["total"] == 0


def test_one_refused_document_does_not_keep_the_others(cms, portal, session, monkeypatch):
    bad = publish(cms, title="Bad", update=False)
    publish(cms, title="Good", update=False)
    entry = search_index.entry
    monkeypatch.setattr(
        search_index,
        "entry",
        lambda s, one: entry(s, one) | ({"unknown": 1} if str(one) == bad else {}),
    )
    update_index()
    assert titles(portal) == ["Good"]
    assert {str(one.document_id) for one in session.query(SearchChange)} == {bad}
    monkeypatch.setattr(search_index, "entry", entry)
    update_index()
    assert sorted(titles(portal)) == ["Bad", "Good"]


def test_an_update_that_fails_is_done_later(cms, portal, monkeypatch):
    document = publish(cms, title="First")
    publish(cms, document=document, update=False, revision_id=2, title="Second")

    def away(*_):
        raise SearchUnavailable("ConnectError")

    with monkeypatch.context() as patch:
        patch.setattr(OpenSearch, "refresh", away)
        update_index()
        assert titles(portal) == []
    update_index()
    assert titles(portal) == ["Second"]


def test_a_write_that_arrives_late_changes_nothing(cms, portal, opensearch, monkeypatch):
    document = publish(cms, title="First")
    publish(cms, document=document, update=False, revision_id=2, title="Second")
    late = []

    def lost(_, *request):
        late.append(request)
        raise SearchUnavailable("ReadTimeout")

    with monkeypatch.context() as patch:
        patch.setattr(OpenSearch, "put", lost)
        update_index()
    for change in ("Third", None):
        if change:
            publish(cms, document=document, revision_id=3, title=change)
        else:
            cms.remove(3)
            update_index()
        with pytest.raises(Refused) as caught:
            opensearch.put(*late[0])
        assert caught.value.status == 409
        opensearch.refresh(late[0][0])
        assert titles(portal) == ([change] if change else [])


def test_every_run_makes_progress(cms, portal, session, opensearch):
    for number in range(3):
        publish(cms, title=str(number), update=False)
    # One document each, first while the index is built and then for changes.
    runs = 1
    while search_index.update_index(0):
        runs += 1
        assert runs < 20
    assert len(titles(portal)) == 3
    for number in range(3):
        publish(cms, title=f"new {number}", update=False)
    left = []
    while search_index.update_index(0):
        session.rollback()
        left.append(len({one.document_id for one in session.query(SearchChange)}))
        assert len(left) < 20
    assert left == sorted(left, reverse=True)
    assert len(titles(portal)) == 6


def test_a_failing_document_goes_to_the_end(cms, portal, session, opensearch, monkeypatch):
    publish(cms, title="Old")
    bad = publish(cms, title="Bad", update=False)
    publish(cms, title="Good", update=False)
    entry = search_index.entry

    def too_large(session, document_id):
        if str(document_id) == bad:
            raise MemoryError
        return entry(session, document_id)

    monkeypatch.setattr(search_index, "entry", too_large)
    # Each run has time for one document only.
    for _ in range(4):
        search_index.update_index(0)
    assert sorted(titles(portal)) == ["Good", "Old"]
    assert {str(one.document_id) for one in session.query(SearchChange)} == {bad}

    # Nor does it keep a lost index from being built, or make the worker try without a pause.
    opensearch.drop(opensearch.indices()[0].name)
    runs = 0
    while search_index.update_index(0):
        runs += 1
        assert runs < 10
    assert sorted(titles(portal)) == ["Good", "Old"]
    assert {str(one.document_id) for one in session.query(SearchChange)} == {bad}


def test_failing_documents_do_not_keep_the_worker_busy(cms, portal, monkeypatch):
    publish(cms, title="Old")
    entry = search_index.entry

    def too_large(session, document_id):
        raise MemoryError

    for number in range(4):
        publish(cms, title=str(number), update=False)
    monkeypatch.setattr(search_index, "entry", too_large)
    assert search_index.update_index(0) is False
    # Those that can be written still get their turn, one with each regular run.
    good = publish(cms, title="Good", update=False)
    monkeypatch.setattr(
        search_index, "entry", lambda s, one: (entry if str(one) == good else too_large)(s, one)
    )
    for _ in range(5):
        search_index.update_index(0)
    assert sorted(titles(portal)) == ["Good", "Old"]


def test_all_countries_are_found_by_name(cms, portal):
    codes = [row["code"] for row in places._rows() if row["kind"] == "country"]
    publish(cms, title="t" * 1000, countries=codes)
    for name in ("Afghanistan", "Zimbabwe"):
        assert ask(portal, q=name)["total"] == 1


def test_the_first_possible_document_is_copied_too(cms, portal, opensearch):
    publish(cms, document=str(uuid.UUID(int=0)), title="Zero")
    opensearch.drop(opensearch.indices()[0].name)
    update_index()
    assert titles(portal) == ["Zero"]


def test_an_old_structure_does_not_keep_old_content(cms, portal, opensearch, monkeypatch):
    document = publish(cms, title="Was open")
    publish(cms, title="Other")
    new = json.loads(json.dumps(search_index.STRUCTURE))
    new["mappings"]["properties"]["colour"] = {"type": "keyword"}
    entry = search_index.entry
    monkeypatch.setattr(search_index, "STRUCTURE", new)
    monkeypatch.setattr(search_index, "FINGERPRINT", "new")
    monkeypatch.setattr(
        search_index, "entry", lambda s, one: (b := entry(s, one)) and b | {"colour": "red"}
    )
    publish(cms, document=document, update=False, revision_id=2, title="Changed")
    search_index.update_index(0)
    # The old one still answers. It refuses the new field, so it loses the document.
    assert not all(index.fingerprint == "new" for index in opensearch.indices())
    while search_index.update_index(0):
        assert "Was open" not in titles(portal)
    assert sorted(titles(portal)) == ["Changed", "Other"]


def test_the_largest_entry_fits_into_the_memory_of_a_worker(cms, session):
    # Letters of four bytes, short sections, and all that each passage repeats.
    document = publish(
        cms,
        update=False,
        title="\U0001f333" * 1000,
        countries=["x" * 255] * 300,
    )
    version = session.scalar(select(DocumentVersion.id))
    session.execute(
        insert(Section),
        [
            {
                "version_id": version,
                "ordinal": number + 10,
                "page": 1,
                "content": "\U0001f333" * 200_000 if number < 40 else "short",
                "headings": ["\U0001f333" * 1000],
            }
            for number in range(10_000)
        ],
    )
    session.commit()
    code = f"""
import uuid
from nuruiq_engine import worker, search_index as i
worker.limit_memory()
from nuruiq_engine.config import get_settings
with i.OpenSearch(get_settings().search_url, 60) as search:
    search.create()
    index = search.indices()[0]
    print(i._write(search, [index], [uuid.UUID("{document}")], 0))
"""
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True)  # noqa: S603
    assert done.stdout.splitlines()[-1] == f"({{UUID('{document}')}}, set())", done.stderr


def test_without_opensearch(cms, portal, monkeypatch, session):
    for url in (None, "http://127.0.0.1:1"):
        monkeypatch.setattr(get_settings(), "search_url", url)
        publish(cms)
        answer = portal.request("POST", "/v1/search", b"{}")
        assert (answer.status_code, answer.json()["type"]) == (
            503,
            "urn:nuruiq:problem:search_unavailable",
        )
    # Kept for the time when there is one.
    assert session.query(SearchChange).count() > 0


def test_too_many_changes_are_no_empty_result(cms, portal, monkeypatch):
    publish(cms)
    monkeypatch.setattr("nuruiq_engine.search.MAX_PENDING", 0)
    assert ask(portal)["total"] == 1
    cms.remove()
    assert portal.request("POST", "/v1/search", b"{}").status_code == 503


def test_each_key_opens_only_its_own_door(cms, portal):
    publish(cms)
    assert cms.request("POST", "/v1/search", b"{}").status_code == 401
    portal.document_uuid = cms.document_uuid
    assert portal.status().status_code == 401
    assert portal.send().status_code == 401
    assert portal.remove().status_code == 401
    assert ask(portal)["total"] == 1


def test_without_a_portal_key_nobody_can_search(cms, monkeypatch):
    monkeypatch.setattr(get_settings(), "portal_keys", SecretStr(""))
    # An empty key would fit the empty setting.
    for key_id in ("", "portal"):
        nobody = Cms(cms.client, key_id=key_id, secret=b"")
        assert nobody.request("POST", "/v1/search", b"{}").status_code == 401


def test_short_portal_keys_are_refused():
    with pytest.raises(ValueError, match="32 characters"):
        Settings(portal_keys="portal:short")
    assert Settings(portal_keys="", search_url="").key("", portal=True) is None


@pytest.mark.parametrize(
    "query",
    [
        {"q": "a" * 201},
        {"limit": 51},
        {"offset": 9_901},
        {"years": ["2020"]},
        {"countries": "KE"},
        {"access_level": "restricted"},
        {"sort": "title"},
    ],
)
def test_wrong_searches_are_refused(portal, query):
    answer = portal.request("POST", "/v1/search", json.dumps(query).encode())
    assert answer.status_code == 422


def test_an_answer_of_opensearch_does_not_repeat_the_document(opensearch):
    with pytest.raises(Refused) as caught:
        opensearch.call("PUT", f"/{ALIAS}-x/_doc/1", {"title": "private"})
    assert "private" not in str(caught.value)


def test_pieces_end_at_words_and_lose_nothing():
    text = "\n".join(f"word{number} " * 7 for number in range(1000))
    found = list(pieces(text))
    assert max(map(len, found)) <= search_index.PASSAGE_CHARACTERS
    assert " ".join(found).split() == text.split()
    assert "".join(pieces("x" * 10_000)) == "x" * 10_000
    assert list(pieces(" \n ")) == []


def test_long_documents_are_cut_and_say_so(cms, portal, monkeypatch):
    monkeypatch.setattr(search_index, "MAX_PASSAGES", 2)
    publish(cms, b"a\n" + b"forest and so on\n" * 1000 + b"volcano\n")
    assert ask(portal, q="forest")["items"][0]["is_cut"] is True
    assert ask(portal, q="volcano")["total"] == 0
