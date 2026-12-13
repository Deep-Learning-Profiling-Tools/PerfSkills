"""Find a lexical forward and transpose pair through an intermediate array."""

import re

from source_work import _loops
from source_work_context import _bound


_NAME = r"[A-Za-z_]\w*"
_INDEX = rf"\[\s*({_NAME})\s*\]"
_DOT = re.compile(rf"\b({_NAME})\s*\+=\s*({_NAME}){_INDEX}{_INDEX}\s*\*\s*({_NAME}){_INDEX}{_INDEX}\s*;")


def _terms(code):
    loops = list(_loops(code))
    for term in _DOT.finditer(code):
        enclosing = [(index, header) for start, stop, index, header in loops if start < term.start() < stop]
        if enclosing:
            index, header = enclosing[-1]
            accumulator, matrix, first, second, operand, x, y = term.groups()
            if (bound := _bound(index, header)) and index in (x, y) and (first == index) != (second == index):
                yield term, index, bound, accumulator, matrix, first, second, operand


def contraction(workspace, definition):
    """Return one source relation that may admit algebraic simplification."""
    path, text, code, _, start, end = definition
    if end - start > 16384:
        return {}
    body = code[start:end]
    terms = list(_terms(body))[:24]

    def site(match):
        line = text.count("\n", 0, start + match.start()) + 1
        return [line, " ".join(match[0].split()).rstrip(";")]

    for term, index, bound, accum, matrix, first, second, _ in terms:
        if second != index:
            continue
        for reverse, other, size, _, name, row, col, intermediate in terms:
            if (reverse.start() <= term.start() or name != matrix or bound != size or row != other or col != first):
                continue
            pattern = re.compile(rf"\b{intermediate}{_INDEX}{_INDEX}\s*=(?!=)\s*[^;{{}}]{{0,160}}\b{accum}\b[^;{{}}]{{0,160}};")
            middle = pattern.search(body, term.end(), reverse.start())
            if middle and first in middle.groups():
                return {"file": str(path.relative_to(workspace)), "bound": bound,
                        "forward": site(term), "intermediate": site(middle), "transpose": site(reverse),
                        "verify": "If the middle coefficients are fixed and separable, compare composing the contractions. Check the setup writer, rounding and staging footprint."}
    return {}
