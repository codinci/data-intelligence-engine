"""Search in documents.

Who may see what is a part of the question to the index. Filtering its answer would still
tell how many documents there are that one may not see, and what they are about.
"""

import secrets
import uuid
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from nuruiq_engine.config import get_settings
from nuruiq_engine.domains import packs
from nuruiq_engine.models import SearchChange
from nuruiq_engine.places import name_of
from nuruiq_engine.readers import Pass, Reader, may_find, reader_of
from nuruiq_engine.schemas import Short
from nuruiq_engine.search_index import ALIAS, OpenSearch, SearchUnavailable

# Then the index is far behind, and a search would be wrong or slow.
MAX_PENDING = 10_000
MAX_PASSAGES = 3
# What one can filter by, and the field of the index.
FACETS = {
    "bundles": "bundle",
    "domains": "domain",
    "countries": "countries",
    "indicators": "indicators",
    "languages": "language",
    "years": "year",
}

Choice = Annotated[list[Short], Field(max_length=50)]


class SearchIn(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    # Without it, all documents.
    q: Annotated[str, Field(max_length=200)] = ""
    # Within one filter, one value is enough. All filters have to match.
    bundles: Choice = []
    domains: Choice = []
    countries: Choice = []
    indicators: Choice = []
    languages: Choice = []
    years: Annotated[list[Annotated[int, Field(ge=1, le=9999)]], Field(max_length=50)] = []
    sort: Literal["relevance", "newest"] = "relevance"
    offset: Annotated[int, Field(ge=0, le=9_900)] = 0
    limit: Annotated[int, Field(ge=1, le=50)] = 20
    # Who asks, signed by the CMS. Without it, a visitor.
    reader: Pass | None = None


class Fragment(BaseModel):
    text: str
    is_match: bool


class PassageOut(BaseModel):
    page: int | None = None
    row_start: int | None = None
    row_end: int | None = None
    block_start: int | None = None
    block_end: int | None = None
    headings: list[str] = []
    # Plain text in parts, never HTML: what a document says is not to be trusted.
    text: list[Fragment]


class HitOut(BaseModel):
    document_uuid: uuid.UUID
    title: str
    bundle: str
    domain: str | None
    countries: list[str]
    indicators: list[str]
    language: str | None
    licence: str | None
    publication_date: date | None
    source_url: str | None
    # Not everybody can see this document.
    is_restricted: bool
    is_doubtful: bool
    is_cut: bool
    passages: list[PassageOut]


class FacetValue(BaseModel):
    key: str | int
    # Only where the engine knows one.
    name: str | None
    count: int


class SearchOut(BaseModel):
    total: int
    items: list[HitOut]
    facets: dict[str, list[FacetValue]]


def search(session: Session, query: SearchIn) -> SearchOut:
    reader = reader_of(query.reader)
    url = get_settings().search_url
    if url is None:
        raise SearchUnavailable("ENGINE_SEARCH_URL is not set.")
    # Before the index is asked: what is written into it afterwards can only be newer.
    hidden = waiting_documents(session)
    mark = secrets.token_hex(16)
    with OpenSearch(url, timeout=10) as client:
        # Not in part: a count over half of the index would look like a true one.
        found = client.call(
            "POST",
            f"/{ALIAS}/_search?allow_partial_search_results=false",
            question(query, reader, hidden, mark),
        )
    if found.get("timed_out"):
        raise SearchUnavailable("The search took too long.")
    return SearchOut(
        total=found["hits"]["total"]["value"],
        items=[_hit(hit, mark) for hit in found["hits"]["hits"]],
        facets={
            name: [
                FacetValue(key=one["key"], name=_name(name, one["key"]), count=one["doc_count"])
                for one in found["aggregations"][name]["values"]["buckets"]
            ]
            for name in FACETS
        },
    )


def waiting_documents(session: Session) -> list[str]:
    """Documents that the index has in an older state. Nobody may find them."""
    pending = session.scalars(select(SearchChange.document_id).distinct().limit(MAX_PENDING + 1))
    hidden = [str(document_id) for document_id in pending]
    if len(hidden) > MAX_PENDING:
        raise SearchUnavailable("The index is too far behind.")
    return hidden


def question(
    query: SearchIn, reader: Reader | None, hidden: list[str], mark: str
) -> dict[str, Any]:
    # What this reader may not see is not even counted.
    allowed: dict[str, Any] = {
        "filter": may_find(reader),
        "must_not": [{"terms": {"document_uuid": hidden}}],
    }
    if words := query.q.strip():
        allowed["must"] = [_passages(words, mark)]
    chosen = {
        name: {"terms": {field: values}}
        for name, field in FACETS.items()
        if (values := getattr(query, name))
    }
    newest = {"publication_date": {"order": "desc", "missing": "_last"}}
    by_score = ["_score"] if words and query.sort == "relevance" else []
    return {
        "query": {"bool": allowed},
        # After counting, so that a facet still offers the values that were not chosen.
        "post_filter": {"bool": {"filter": list(chosen.values())}},
        "aggs": {
            name: {
                "filter": {"bool": {"filter": [one for key, one in chosen.items() if key != name]}},
                "aggs": {"values": {"terms": {"field": field, "size": 300}}},
            }
            for name, field in FACETS.items()
        },
        "sort": [*by_score, newest, {"document_uuid": "asc"}],
        "from": query.offset,
        "size": query.limit,
        "track_total_hits": True,
        "timeout": "5s",
        "_source": {"excludes": ["passages", "owner", "year"]},
    }


def _passages(words: str, mark: str) -> dict[str, Any]:
    """All words in one passage, or in the title above it."""
    return {
        "nested": {
            "path": "passages",
            "score_mode": "max",
            "query": {
                "simple_query_string": {
                    "query": words,
                    "fields": ["passages.about^3", "passages.headings^2", "passages.content"],
                    "default_operator": "and",
                    # "Quotes" for a phrase. Nothing else is special, and nothing is an error.
                    "flags": "PHRASE|WHITESPACE",
                }
            },
            "inner_hits": {
                "size": MAX_PASSAGES,
                "_source": {"excludes": ["passages.about", "passages.content"]},
                "highlight": {
                    "pre_tags": [mark],
                    "post_tags": [mark],
                    "fields": {
                        "passages.content": {"number_of_fragments": 1, "fragment_size": 240}
                    },
                },
            },
        }
    }


def _hit(hit: dict[str, Any], mark: str) -> HitOut:
    inner = hit.get("inner_hits", {}).get("passages", {}).get("hits", {}).get("hits", [])
    passages = [
        PassageOut(
            **one["_source"],
            # Every second part stands between two marks.
            text=[
                Fragment(text=part, is_match=number % 2 == 1)
                for number, part in enumerate(texts[0].split(mark))
                if part
            ],
        )
        for one in inner
        if (texts := one.get("highlight", {}).get("passages.content"))
    ]
    source = hit["_source"]
    # Only what is certainly public counts as that.
    is_restricted = source.pop("access_level", None) != "public"
    return HitOut(**source, is_restricted=is_restricted, passages=passages)


def _name(facet: str, key: str | int) -> str | None:
    if facet == "countries":
        return name_of(str(key))
    if facet == "domains":
        pack = packs().get(str(key))
        return pack.name if pack else None
    if facet == "indicators":
        domain, _, indicator = str(key).partition(".")
        pack = packs().get(domain)
        return next((i.name for i in pack.indicators if i.key == indicator), None) if pack else None
    return None
