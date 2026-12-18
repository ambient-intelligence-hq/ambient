"""`where` filters in a manifest: the only expressions it has.

    status == not_followed
    status in [not_yet, not_followed]
    source.origin == model and status == not_followed
    confidence < 0.6 or (flag != true and source.kind not in [a, b])

A field is a bare name (a field of the rows the step runs on) or
`<layer>.<field>`. A value is a bare word, a quoted string, a number, `true`,
`false` or `null`. `and` binds tighter than `or`; parentheses group.

Parsing happens when a manifest is loaded, so a bad filter is reported then,
with where it went wrong, never in the middle of a run.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Callable, Union

_TOKEN = re.compile(r"""
    \s*(?:
      (?P<str>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*')
    | (?P<num>-?\d+(?:\.\d+)?)(?![\w.])
    | (?P<op>==|!=|<=|>=|<|>)
    | (?P<punct>[()\[\],])
    | (?P<word>[A-Za-z_][\w.-]*)
    )""", re.X)

_KEYWORDS = {"and", "or", "not", "in"}
_COMPARE = {"==", "!=", "<", "<=", ">", ">="}


class FilterError(ValueError):
    pass


@dataclass(frozen=True)
class Compare:
    field: str
    op: str            # == != < <= > >= in "not in"
    value: Any         # a list for in / not in


@dataclass(frozen=True)
class BoolOp:
    op: str            # and / or
    parts: tuple["Expr", ...]


Expr = Union[Compare, BoolOp]


def _tokens(text: str) -> list[tuple[str, Any]]:
    out: list[tuple[str, Any]] = []
    pos = 0
    text = text.rstrip()
    while pos < len(text):
        m = _TOKEN.match(text, pos)
        if not m or m.end() == pos:
            raise FilterError(f"can't read the filter at: {text[pos:pos + 20]!r}")
        pos = m.end()
        if m.group("str") is not None:
            raw = m.group("str")[1:-1]
            out.append(("value", re.sub(r"\\(.)", r"\1", raw)))
        elif m.group("num") is not None:
            n = m.group("num")
            out.append(("value", float(n) if "." in n else int(n)))
        elif m.group("op") is not None:
            out.append(("op", m.group("op")))
        elif m.group("punct") is not None:
            out.append((m.group("punct"), m.group("punct")))
        else:
            word = m.group("word")
            out.append(("kw", word) if word in _KEYWORDS else ("word", word))
    return out


def _literal(word: str) -> Any:
    return {"true": True, "false": False, "null": None}.get(word, word)


class _Parser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.toks = _tokens(text)
        self.i = 0

    def peek(self) -> tuple[str, Any] | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self, kind: str, value: Any = None) -> Any:
        tok = self.peek()
        if tok is None or tok[0] != kind or (value is not None and tok[1] != value):
            want = repr(value) if value is not None else kind
            got = "the end" if tok is None else repr(tok[1])
            raise FilterError(f"expected {want} but found {got} in {self.text!r}")
        self.i += 1
        return tok[1]

    def parse(self) -> Expr:
        if not self.toks:
            raise FilterError("the filter is empty")
        expr = self.or_()
        if self.peek() is not None:
            raise FilterError(f"unexpected {self.peek()[1]!r} in {self.text!r}")
        return expr

    def or_(self) -> Expr:
        parts = [self.and_()]
        while self.peek() == ("kw", "or"):
            self.i += 1
            parts.append(self.and_())
        return parts[0] if len(parts) == 1 else BoolOp("or", tuple(parts))

    def and_(self) -> Expr:
        parts = [self.atom()]
        while self.peek() == ("kw", "and"):
            self.i += 1
            parts.append(self.atom())
        return parts[0] if len(parts) == 1 else BoolOp("and", tuple(parts))

    def atom(self) -> Expr:
        if self.peek() == ("(", "("):
            self.i += 1
            expr = self.or_()
            self.take(")")
            return expr
        field = self.take("word")
        tok = self.peek()
        if tok == ("kw", "in") or tok == ("kw", "not"):
            negate = tok[1] == "not"
            self.i += 1
            if negate:
                self.take("kw", "in")
            return Compare(field, "not in" if negate else "in", self.list_())
        op = self.take("op")
        return Compare(field, op, self.value())

    def value(self) -> Any:
        tok = self.peek()
        if tok is None:
            raise FilterError(f"a value is missing at the end of {self.text!r}")
        if tok[0] == "value":
            self.i += 1
            return tok[1]
        if tok[0] == "word":
            self.i += 1
            return _literal(tok[1])
        raise FilterError(f"expected a value but found {tok[1]!r} in {self.text!r}")

    def list_(self) -> tuple[Any, ...]:
        self.take("[")
        items = []
        if self.peek() != ("]", "]"):
            items.append(self.value())
            while self.peek() == (",", ","):
                self.i += 1
                items.append(self.value())
        self.take("]")
        return tuple(items)


def parse_filter(text: str) -> Expr:
    return _Parser(text).parse()


def fields(expr: Expr) -> list[str]:
    """The fields a filter reads, in order, without repeats."""
    seen: list[str] = []

    def walk(e: Expr) -> None:
        if isinstance(e, Compare):
            if e.field not in seen:
                seen.append(e.field)
        else:
            for p in e.parts:
                walk(p)

    walk(expr)
    return seen


def to_text(expr: Expr) -> str:
    """A normal form: the same filter written differently gives the same text."""
    def val(v: Any) -> str:
        if isinstance(v, tuple):
            return "[" + ", ".join(val(x) for x in v) + "]"
        if isinstance(v, str):
            return '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
        if v is None:
            return "null"
        if isinstance(v, bool):
            return "true" if v else "false"
        return repr(v)

    if isinstance(expr, Compare):
        return f"{expr.field} {expr.op} {val(expr.value)}"
    return "(" + f" {expr.op} ".join(to_text(p) for p in expr.parts) + ")"


_MISSING = object()


def _compare(op: str, have: Any, want: Any) -> bool:
    if op == "in":
        return have is not _MISSING and have in want
    if op == "not in":
        return have is _MISSING or have not in want
    if have is _MISSING:
        return op == "!=" and want is not None
    if op == "==":
        return have == want
    if op == "!=":
        return have != want
    if not isinstance(have, (int, float)) or isinstance(have, bool) \
            or not isinstance(want, (int, float)) or isinstance(want, bool):
        return False
    return {"<": have < want, "<=": have <= want, ">": have > want, ">=": have >= want}[op]


def matches(expr: Expr, get: Callable[[str], Any]) -> bool:
    """Whether a row passes. `get(field)` returns the field's value, or raises
    KeyError when the row has no such field (a step that did not run on it)."""
    if isinstance(expr, BoolOp):
        results = (matches(p, get) for p in expr.parts)
        return all(results) if expr.op == "and" else any(results)
    try:
        have = get(expr.field)
    except KeyError:
        have = _MISSING
    return _compare(expr.op, have, expr.value)
