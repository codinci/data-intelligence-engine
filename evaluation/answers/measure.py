"""How good are the answers?

    python -m evaluation.answers.measure ask building MODEL   ask what has no reply yet
    python -m evaluation.answers.measure report               print the results

Asking needs PostgreSQL, OpenSearch and the model, and erases the documents of a test database.
The report needs nothing, and a test checks it: the published numbers are those of the replies.
"""

import csv
import json
import sys
import tomllib
import uuid
from collections.abc import Iterator
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import text

from nuruiq_engine.answers import INSTRUCTIONS, SCHEMA, ask, find_passages
from nuruiq_engine.config import get_settings
from nuruiq_engine.db import session_factory
from nuruiq_engine.language_model import InvalidReply, LanguageModel
from nuruiq_engine.models import Document, DocumentVersion, JobStatus, ProcessingJob, Section
from nuruiq_engine.search_index import note_change, rebuild

HERE = Path(__file__).parent
REPORTS = ("first", "second", "third")
SETS = ("building", "unseen")


@dataclass(frozen=True)
class Question:
    id: str
    question: str
    # Each as "report:page". None if no report answers it.
    pages: tuple[str, ...]
    # One of them has to be in the answer.
    answers: tuple[str, ...]


def questions(name: str) -> list[Question]:
    with (HERE / f"{name}.csv").open(encoding="utf-8", newline="") as file:
        return [
            Question(
                row["id"],
                row["question"],
                tuple(filter(None, row["pages"].split("|"))),
                tuple(row["answer"].split("|")),
            )
            for row in csv.DictReader(file)
        ]


def grade(question: Question, reply: dict[str, Any]) -> str:
    """Right only if the first quote has the answer, and is from a report that we expect.

    Another page of it is as good, because many say the same thing twice.
    """
    if reply["status"] != "answered":
        # Also right if the model made something up and the engine noticed it.
        return "silent" if question.pages else "right"
    first = reply["statements"][0]
    reports = {page.partition(":")[0] for page in question.pages}
    is_there = any(answer.casefold() in first["quote"].casefold() for answer in question.answers)
    is_right = is_there and first["page"].partition(":")[0] in reports
    return "right" if is_right else "wrong"


def report(name: str, file: Path) -> dict[str, Any]:
    asked = {question.id: question for question in questions(name)}
    lines = file.read_text(encoding="utf-8").splitlines()
    replies = {reply["id"]: reply for reply in map(json.loads, lines)}
    if replies.keys() != asked.keys():
        raise SystemExit(f"{file.name} is not about the questions of {name}.")
    graded = {key: grade(question, replies[key]) for key, question in asked.items()}
    known = [key for key, question in asked.items() if question.pages]
    unknown = [key for key in asked if key not in known]
    seconds = sorted(reply["seconds"] for reply in replies.values() if reply["seconds"])
    used = [reply for reply in replies.values() if reply["seconds"]]
    return {
        "found": sum(bool({*asked[key].pages} & {*replies[key]["passages"]}) for key in known),
        "known": len(known),
        "right": sum(graded[key] == "right" for key in known),
        "silent": sum(graded[key] == "silent" for key in known),
        "wrong": sum(graded[key] == "wrong" for key in known),
        "unknown": len(unknown),
        "refused": sum(graded[key] == "right" for key in unknown),
        "unverified": sum(reply["status"] == "unverified" for reply in replies.values()),
        "median": seconds[len(seconds) // 2],
        "slowest": seconds[-1],
        "prompt": round(sum(reply["prompt_tokens"] for reply in used) / len(used)),
        "reply": round(sum(reply["reply_tokens"] for reply in used) / len(used)),
    }


def table() -> Iterator[str]:
    yield (
        "| Questions | Model | Page found | Right | No answer | Wrong | Not in the reports, "
        "and refused | Stopped by the check | Median | Slowest | Tokens read, written |"
    )
    yield "|" + "---|" * 11
    for name in SETS:
        for file in sorted((HERE / "replies").glob(f"{name}-*.jsonl")):
            got = report(name, file)
            model = file.stem.removeprefix(f"{name}-")
            yield (
                f"| {name} | {model} | {got['found']} of {got['known']} "
                f"| {got['right']} of {got['known']} | {got['silent']} | {got['wrong']} "
                f"| {got['refused']} of {got['unknown']} | {got['unverified']} "
                f"| {got['median']:.1f} s | {got['slowest']:.1f} s "
                f"| {got['prompt']}, {got['reply']} |"
            )


def load() -> dict[uuid.UUID, str]:
    """The pages of all reports, as if the CMS had sent them. Returns the name of each report."""
    if not get_settings().database_url.endswith("_test"):
        raise SystemExit("This erases the database, so it has to be one for tests.")
    names = {}
    with session_factory().begin() as session:
        session.execute(text("TRUNCATE document, search_change RESTART IDENTITY CASCADE"))
        for folder in (HERE.parent / name for name in REPORTS):
            about = tomllib.loads((folder / "documents.toml").read_text(encoding="utf-8"))
            for name, document in about.items():
                key = uuid.uuid5(uuid.NAMESPACE_URL, document["url"])
                names[key] = name
                session.add(Document(id=key, access_level="public", latest_revision_id=1))
                session.flush()
                countries = [document["country"]] if "country" in document else []
                version = DocumentVersion(
                    document_id=key,
                    revision_id=1,
                    sha256=document["sha256"],
                    file_name=f"{name}.pdf",
                    byte_size=1,
                    meta={
                        "title": document["title"],
                        "bundle": "research_report",
                        "countries": countries,
                    },
                )
                session.add(version)
                session.flush()
                session.add(
                    ProcessingJob(
                        version_id=version.id, status=JobStatus.COMPLETED, correlation_id="x"
                    )
                )
                pages = {
                    int(file.stem.rpartition("-p")[2]): file
                    for file in (folder / "pages").glob(f"{name}-p*.txt")
                }
                for ordinal, (page, file) in enumerate(sorted(pages.items())):
                    session.add(
                        Section(
                            version_id=version.id,
                            ordinal=ordinal,
                            page=page,
                            content=file.read_text(encoding="utf-8"),
                        )
                    )
                note_change(session, version.id)
    rebuild()
    return names


def kept(name: str, model: str) -> Path:
    return HERE / "replies" / f"{name}-{model.replace(':', '-')}.jsonl"


def ask_all(name: str) -> Iterator[dict[str, Any]]:
    file = kept(name, get_settings().model_name)
    lines = file.read_text(encoding="utf-8").splitlines() if file.exists() else []
    # Nothing is asked twice, or one could choose the better reply.
    known = {json.loads(line)["id"] for line in lines}
    reports = load()
    with LanguageModel(get_settings()) as model:
        # Loading it into memory is not a part of the first answer.
        with suppress(InvalidReply):
            model.reply(INSTRUCTIONS, "Question: Ready?", SCHEMA)
        for question in questions(name):
            if question.id in known:
                continue
            with session_factory()() as session:
                passages = find_passages(session, question.question, None)
            places = [f"{reports[p.source.document_uuid]}:{p.source.page}" for p in passages]
            result = ask(model, question.question, passages)
            reply = result.reply
            yield {
                "id": question.id,
                "status": result.status,
                "reason": result.reason,
                "passages": places,
                "statements": [
                    {"page": places[one.source], "quote": one.quote, "text": one.text}
                    for one in result.statements
                ],
                "reply": reply.content if reply else "",
                "prompt_tokens": reply.prompt_tokens if reply else 0,
                "reply_tokens": reply.reply_tokens if reply else 0,
                "seconds": round(reply.seconds, 1) if reply else 0,
            }


def main(arguments: list[str]) -> None:
    match arguments:
        case ["ask", name, model] if name in SETS:
            get_settings().model_name = model
            for reply in ask_all(name):
                print(json.dumps(reply, ensure_ascii=False), flush=True)
        case ["report"]:
            print("\n".join(table()))
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
