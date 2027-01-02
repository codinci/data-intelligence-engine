"""How good are the answers?

    python -m evaluation.answers.measure ask building MODEL   ask what has no reply yet
    python -m evaluation.answers.measure recheck building MODEL   check its replies again
    python -m evaluation.answers.measure report               print the results

Asking needs PostgreSQL, OpenSearch and the model. Checking again does without the model, after a
change to the checks of the engine. Both erase the documents of a test database.
The report needs nothing, and a test checks it: the published numbers are those of the replies.
"""

import csv
import json
import re
import statistics
import sys
import time
import tomllib
import uuid
from collections.abc import Iterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import text

from nuruiq_engine.answers import INSTRUCTIONS, SCHEMA, Passage, Result, ask, check, find_passages
from nuruiq_engine.config import get_settings
from nuruiq_engine.db import session_factory
from nuruiq_engine.language_model import InvalidReply, LanguageModel, Reply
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
                tuple(filter(None, row["answer"].split("|"))),
            )
            for row in csv.DictReader(file)
        ]


def has(text: str, answer: str) -> bool:
    """Not as a part of another number or word."""
    # Neither 2023, 1.23, .23, -23 nor 1 234 has the number 23 or 234. A unit can follow at once.
    before = r"(?<![\w.])(?<!\w,)(?<![^\w]-)(?<!^-)"
    if re.match(r"\d{3}(?!\d)", answer):
        before += r"(?<!\d )"
    # Also with the narrow spaces that divide thousands.
    text = " ".join(text.replace("−", "-").split())
    text = re.sub(r"(?<![^\s(])(?<!\d )- (?=\d)", "-", text)
    after = r"(?!\d|[.,]\d| \d{3}(?!\d))" if answer[-1].isdigit() else r"(?!\w)"
    return re.search(before + re.escape(answer) + after, text, re.IGNORECASE) is not None


def grade(question: Question, reply: dict[str, Any]) -> str:
    """Right only if the first quote has the answer, and is from a report that we expect.

    Another page of it is as good, because many say the same thing twice.
    """
    if reply["status"] != "answered":
        # Also right if the model made something up and the engine noticed it.
        return "silent" if question.pages else "right"
    first = reply["statements"][0]
    reports = {page.partition(":")[0] for page in question.pages}
    is_there = any(has(first["quote"], answer) for answer in question.answers)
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
        "median": statistics.median(reply["seconds"] for reply in used),
        "slowest": max(reply["seconds"] for reply in used),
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
            model.reply(INSTRUCTIONS, "Question: Ready?", SCHEMA, _deadline())
        for question in questions(name):
            if question.id in known:
                continue
            with session_factory()() as session:
                passages = find_passages(session, question.question, None)
            result = ask(model, question.question, passages, _deadline())
            reply = result.reply
            places = _places(reports, result.passages)
            yield {
                "id": question.id,
                "status": result.status,
                "reason": result.reason,
                "passages": places,
                "statements": _statements(result, places),
                "reply": reply.content if reply else "",
                "prompt_tokens": reply.prompt_tokens if reply else 0,
                "reply_tokens": reply.reply_tokens if reply else 0,
                "seconds": round(reply.seconds, 1) if reply else 0,
            }


def _deadline() -> float:
    return time.monotonic() + get_settings().model_timeout_seconds


def recheck(name: str) -> Iterator[dict[str, Any]]:
    """The same replies of the model, with the checks as they are now."""
    lines = kept(name, get_settings().model_name).read_text(encoding="utf-8").splitlines()
    asked = {question.id: question for question in questions(name)}
    reports = load()
    for old in map(json.loads, lines):
        with session_factory()() as session:
            passages = find_passages(session, asked[old["id"]].question, None)
        # Without those for which the model had no room.
        passages = passages[: len(old["passages"])]
        places = _places(reports, passages)
        if places != old["passages"]:
            raise SystemExit(f"{old['id']} has other passages now, so it has to be asked again.")
        if old["reply"]:
            reply = Reply(old["reply"], old["prompt_tokens"], old["reply_tokens"], old["seconds"])
            result = check(reply, passages)
            old |= {
                "status": result.status,
                "reason": result.reason,
                "statements": _statements(result, places),
            }
        yield old


def _places(reports: dict[uuid.UUID, str], passages: Sequence[Passage]) -> list[str]:
    return [f"{reports[one.source.document_uuid]}:{one.source.page}" for one in passages]


def _statements(result: Result, places: list[str]) -> list[dict[str, str]]:
    return [{"page": places[one.source], "quote": one.quote} for one in result.statements]


def main(arguments: list[str]) -> None:
    match arguments:
        case ["ask" | "recheck" as task, name, model] if name in SETS:
            get_settings().model_name = model
            for reply in ask_all(name) if task == "ask" else recheck(name):
                print(json.dumps(reply, ensure_ascii=False), flush=True)
        case ["report"]:
            print("\n".join(table()))
        case _:
            raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
