"""Parse a bounded C integer expression for launch geometry analysis."""

import re


_TOKEN = re.compile(r"[A-Za-z_]\w*|\d+|==|!=|[()+*/%?:-]")
_PRECEDENCE = {"==": 1, "!=": 1, "+": 2, "-": 2, "*": 3, "/": 3, "%": 3}


def parse(text):
    tokens = _TOKEN.findall(text)
    if not tokens or len(tokens) > 96 or "".join(tokens) != "".join(text.split()):
        raise ValueError("expression is outside the supported integer subset")
    position = 0

    def peek():
        return tokens[position] if position < len(tokens) else None

    def take(expected=None):
        nonlocal position
        token = peek()
        if token is None or (expected is not None and token != expected):
            raise ValueError("incomplete integer expression")
        position += 1
        return token

    def expression(minimum=0):
        token = take()
        if token == "(":
            lhs = expression()
            take(")")
        elif token.isdecimal():
            if len(token) > 10 or (len(token) > 1 and token[0] == "0"):
                raise ValueError("only bounded decimal integer literals are supported")
            lhs = int(token)
        elif re.fullmatch(r"[A-Za-z_]\w*", token):
            lhs = token
        else:
            raise ValueError("unsupported expression operand")
        while (priority := _PRECEDENCE.get(peek(), -1)) >= minimum:
            lhs = (take(), lhs, expression(priority + 1))
        if minimum == 0 and peek() == "?":
            take("?")
            yes = expression()
            take(":")
            lhs = ("?:", lhs, yes, expression())
        return lhs

    ast = expression()
    if peek() is not None:
        raise ValueError("extra tokens after integer expression")
    return ast


def ceiling_input(ast, width):
    """Recognize exact ceil-div forms over a positive, bounded integer input."""
    def name(value):
        return isinstance(value, str) and value != width

    match ast:
        case ("/", ("-", ("+", n, b), 1), denominator) if name(n) and b == denominator == width:
            return n
        case ("+", ("/", ("-", n, 1), denominator), 1) if name(n) and denominator == width:
            return n
        case ("+", ("/", n, b), ("?:", (op, ("%", same, m), 0), yes, no)) if (
            name(n) and n == same and b == m == width
            and ((op == "==" and (yes, no) == (0, 1)) or (op == "!=" and (yes, no) == (1, 0)))
        ):
            return n
        case _:
            return None
