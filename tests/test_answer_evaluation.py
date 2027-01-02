"""The published numbers about answers are those of the replies that were kept."""

import hashlib

import pytest
from evaluation.answers.measure import (
    HERE,
    REPORTS,
    SETS,
    Question,
    grade,
    has,
    questions,
    table,
)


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
    statements = [{"page": page, "quote": quote} for page, quote in quotes]
    question = Question("x", "How much?", pages, ("5 ha",))
    assert grade(question, {"status": status, "statements": statements}) == expected


@pytest.mark.parametrize(
    ("text", "answer", "expected"),
    [
        ("It was 23 ha.", "23", True),
        ("It was 23.", "23", True),
        ("It was 26.3μg/m³.", "26.3", True),
        ("In 2023", "23", False),
        ("It was -23.", "23", False),
        ("It was −23.", "23", False),
        ("It was − 23.", "23", False),
        ("It was 1 234.", "1", False),
        ("It was 1\u202f234.", "1", False),
        ("It was .23.", "23", False),
        ("It was 1 234.", "234", False),
        ("Wales 13.0 14.1", "14.1", True),
        ("It was 0.1 ha.", "0.1 ha", True),
        ("It was 20.1 ha.", "0.1 ha", False),
        ("It was 23.5 ha.", "23", False),
        ("It was 1,023 ha.", "023", False),
        ("In xingtai and Handan", "Xingtai", True),
    ],
)
def test_an_answer_is_a_whole_number_or_word(text, answer, expected):
    assert has(text, answer) is expected
