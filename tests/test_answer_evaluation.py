"""The published numbers about answers are those of the replies that were kept."""

import hashlib

import pytest
from evaluation.answers.measure import HERE, REPORTS, SETS, Question, grade, questions, table


def test_the_published_results_are_those_of_the_replies():
    published = (HERE / "results.md").read_text(encoding="utf-8")
    assert "\n".join(table()) in published, "Run evaluation.answers.measure report again."


@pytest.mark.parametrize("name", SETS)
def test_the_answer_is_on_the_page(name):
    asked = questions(name)
    assert len({question.id for question in asked}) == len(asked)
    for question in asked:
        for page in question.pages:
            report, _, number = page.partition(":")
            files = [HERE.parent / one / "pages" / f"{report}-p{number}.txt" for one in REPORTS]
            (text,) = (file.read_text(encoding="utf-8") for file in files if file.is_file())
            assert any(answer.casefold() in text.casefold() for answer in question.answers)


def test_the_unseen_questions_are_as_they_were_before_the_code():
    digest = hashlib.sha256((HERE / "unseen.csv").read_bytes()).hexdigest()
    assert digest == "d5535cfe8df0c7365d0bbde493f3c6117029b5d83fd096a8c101ab53cd60383a"


@pytest.mark.parametrize(
    ("status", "quotes", "pages", "expected"),
    [
        ("answered", [("a:2", "It is 5 ha.")], ("a:1",), "right"),
        ("answered", [("a:1", "It is 6 ha.")], ("a:1",), "wrong"),
        ("answered", [("b:1", "It is 5 ha.")], ("a:1",), "wrong"),
        ("answered", [("a:1", "It is 6 ha."), ("a:1", "It is 5 ha.")], ("a:1",), "wrong"),
        ("answered", [("a:1", "It is 5 ha.")], (), "wrong"),
        ("insufficient", [], ("a:1",), "silent"),
        ("unverified", [], ("a:1",), "silent"),
        ("insufficient", [], (), "right"),
        ("unverified", [], (), "right"),
    ],
)
def test_grades(status, quotes, pages, expected):
    statements = [{"page": page, "quote": quote, "text": "5 ha"} for page, quote in quotes]
    question = Question("x", "How much?", pages, ("5 ha",))
    assert grade(question, {"status": status, "statements": statements}) == expected
