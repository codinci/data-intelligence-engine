"""One form for every sign, so that the same text is written in one way."""

import re
import unicodedata

RAISED = frozenset("⁰¹²³⁴⁵⁶⁷⁸⁹")
# A word that is divided at the end of a line.
BROKEN = re.compile(r"(?<=[a-z])(-\n[ \t]*)(?=[a-z])")


class Folded:
    """Text in which every sign has one form, with the way back to the original.

    A raised digit that follows a digit is no part of it: "10³" is not 103, and a note at
    the end of "2,544¹⁴" does not make it larger. Such a digit gets a "^". A word that is
    divided between two lines becomes whole again.
    """

    def __init__(self, original: str) -> None:
        self.original = original
        out: list[str] = []
        self.origin: list[int] = []
        broken = {i for match in BROKEN.finditer(original) for i in range(*match.span(1))}
        for i, character in enumerate(original):
            folded = (
                "" if i in broken else self._fold(character, out[-1] if out else "", original, i)
            )
            out.append(folded)
            self.origin.extend([i] * len(folded))
        self.origin.append(len(original))
        self.text = "".join(out)

    @staticmethod
    def _fold(character: str, before: str, original: str, i: int) -> str:
        if character.isascii():
            return character
        if character in RAISED:
            unit = (before[-1:] == "m" and character in "²³") or before == "-"
            again = i > 0 and original[i - 1] in RAISED
            return ("" if unit or again else "^") + unicodedata.normalize("NFKC", character)
        if character in "’‘\u02bc":
            return "'"
        if character in "−⁻₋\u2010\u2011":
            return "-"
        if character in "\u00ad\u200b\u2060\ufeff":
            return ""
        return unicodedata.normalize("NFKC", character).replace("\u2212", "-")

    def span(self, start: int, end: int) -> tuple[int, int]:
        """Where a part of the folded text is in the original."""
        return self.origin[start], self.origin[end - 1] + 1 if end > start else self.origin[start]


def fold(text: str) -> str:
    return Folded(text).text


def spaced(pattern: str) -> str:
    """A regular expression in which a space also stands for several, or for a line break."""
    return pattern.replace(" ", r"\s{1,9}")
