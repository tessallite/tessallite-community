"""SQLite functions with PostgreSQL semantics for the catalogue imitation (Bug-10539).

The catalogue translator (``catalogue_sql`` + ``shared.sqlglot_pg_catalogue``)
emits calls to these functions; ``CatalogueDB`` registers them on both of its
SQLite handles. Representation (see ``shared.sqlglot_pg_catalogue``):

* arrays are held in PostgreSQL's text form: ``{a,b,"c d",NULL}``; the
  ``int2vector`` / ``oidvector`` form ``1 2`` is a zero-based vector;
* booleans are 0 / 1; reg* values are OIDs.

A function that must fail (PostgreSQL raises) raises :class:`CatalogueFunctionError`;
``CatalogueDB`` reports its message instead of SQLite's generic
"user-defined function raised exception".
"""
from __future__ import annotations

import collections
import json
import re
import threading
from re import _compiler as _sre_compiler
from re import _constants as _sre
from re import _parser as _sre_parser


class CatalogueFunctionError(Exception):
    """A catalogue function call failed the way PostgreSQL's would.

    *sqlstate* is reported with the message; ``None`` keeps the catalogue's
    default for a failed statement.
    """

    def __init__(self, message: str, sqlstate: str | None = None) -> None:
        super().__init__(message)
        self.sqlstate = sqlstate


# Most elements one generate_series or array value may hold, and the longest
# text one value may be (SQLite's length limit on the catalogue uses the same
# number). They bound the memory a single catalogue statement can take; no
# catalogue query needs more.
MAX_SET_ELEMENTS = 1_000_000
MAX_VALUE_BYTES = 16 * 1024 * 1024


def _set_too_large(what: str) -> CatalogueFunctionError:
    return CatalogueFunctionError(
        f"{what} exceeds the catalogue limit of {MAX_SET_ELEMENTS:,} elements",
        sqlstate="54000",
    )


def _value_too_large(what: str) -> CatalogueFunctionError:
    return CatalogueFunctionError(
        f"{what} exceeds the catalogue limit of {MAX_VALUE_BYTES:,} bytes",
        sqlstate="54000",
    )


# The statement budget (deadline and cancel) of the catalogue statement running
# on this thread. ``CatalogueDB`` sets it for the length of one statement; the
# functions here call ``check_budget`` while they loop, so a long call stops
# with the statement instead of running past its deadline.
_statement = threading.local()
# Loop iterations between two budget checks.
_CHECK_INTERVAL = 4096


def set_statement_check(check) -> None:
    """Install (or, with ``None``, remove) this thread's statement check."""
    _statement.check = check


def check_budget() -> None:
    check = getattr(_statement, "check", None)
    if check is not None:
        check()


def _utf8_len(text: str) -> int:
    """Bytes *text* takes in UTF-8."""
    return len(text) if text.isascii() else len(text.encode("utf-8", "surrogatepass"))


class _Bounded:
    """Accumulates the parts of one array or text value within the limits.

    Every producer of a combined value adds its parts here, so the element
    count and the size are checked before each part is kept. The size is the
    value's UTF-8 bytes: *frame* bytes around it (braces, brackets), the
    *separator* bytes between parts and each part's own bytes as written,
    quoting and escapes included. ``reserve`` admits a part before it is
    built; ``add`` admits and keeps one already built.
    """

    def __init__(self, what: str, *, elements: bool = True,
                 frame: int = 0, separator: int = 0) -> None:
        self._what = what
        self._elements = elements
        self._separator = separator
        self.parts: list = []
        self._bytes = frame

    def reserve(self, size: int) -> None:
        if self._elements and len(self.parts) >= MAX_SET_ELEMENTS:
            raise _set_too_large(self._what)
        size += self._separator if self.parts else 0
        if self._bytes + size > MAX_VALUE_BYTES:
            raise _value_too_large(self._what)
        if len(self.parts) % _CHECK_INTERVAL == 0:
            check_budget()
        self._bytes += size

    def add(self, part, size: int) -> None:
        self.reserve(size)
        self.parts.append(part)


_INT_RE = re.compile(r"-?\d+\Z")
_VECTOR_PART_RE = re.compile(r"\S+")


# ---------------------------------------------------------------------------
# Arrays
# ---------------------------------------------------------------------------

def parse_array(text) -> list | None:
    """Elements of a PostgreSQL array / vector text value (None for NULL)."""
    if text is None:
        return None
    text = str(text).strip()
    if not text.startswith("{"):
        # int2vector / oidvector: space separated
        items: list = []
        for part in _VECTOR_PART_RE.finditer(text):
            if len(items) >= MAX_SET_ELEMENTS:
                raise _set_too_large("array value")
            if len(items) % _CHECK_INTERVAL == 0:
                check_budget()
            items.append(_scalar(part.group()))
        return items
    body = text[1:-1] if text.endswith("}") else text[1:]
    items = []
    i, n = 0, len(body)
    while i < n:
        if len(items) >= MAX_SET_ELEMENTS:
            raise _set_too_large("array value")
        if len(items) % _CHECK_INTERVAL == 0:
            check_budget()
        if body[i] == '"':
            i += 1
            chars = []
            while i < n and body[i] != '"':
                if body[i] == "\\" and i + 1 < n:
                    i += 1
                chars.append(body[i])
                i += 1
                if i % _CHECK_INTERVAL == 0:
                    check_budget()
            i += 1  # closing quote
            items.append("".join(chars))
        else:
            j = body.find(",", i)
            j = n if j < 0 else j
            token = body[i:j].strip()
            items.append(None if token == "NULL" else _scalar(token))
            i = j
        while i < n and body[i] in ", ":
            i += 1
    return items


def _scalar(token: str):
    return int(token) if _INT_RE.match(token) else token


_ARRAY_QUOTE_RE = re.compile(r'[{}",\\\s]')


def _array_element(item) -> tuple[str, bool, int]:
    """An array element's text, whether it is written quoted, and its size
    as written (quotes and escapes included), without building the quoted
    form."""
    if item is None:
        return "NULL", False, 4
    text = str(item)
    if text == "" or text.upper() == "NULL" or _ARRAY_QUOTE_RE.search(text):
        return text, True, _utf8_len(text) + 2 + text.count("\\") + text.count('"')
    return text, False, _utf8_len(text)


def _array_bounded(what: str) -> _Bounded:
    """Parts of one array's text form: braces around, commas between."""
    return _Bounded(what, frame=2, separator=1)


def format_array(items, what: str = "array value") -> str:
    """PostgreSQL text form of *items*, within the element and size limits."""
    out = _array_bounded(what)
    for item in items:
        if isinstance(item, (list, tuple)):
            nested = format_array(item, what)
            out.add(nested, _utf8_len(nested))
            continue
        text, quoted, size = _array_element(item)
        out.reserve(size)
        if quoted:
            text = '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'
        out.parts.append(text)
    return "{" + ",".join(out.parts) + "}"


def _is_vector(text) -> bool:
    return text is not None and not str(text).strip().startswith("{")


def pg_array(*items) -> str:
    """``ARRAY[a, b, ...]``."""
    return format_array(items)


def pg_array_cat(left, right, left_is_array, right_is_array):
    """``||`` with an array operand: concatenation (a NULL array is empty)."""
    items = _array_bounded("array concatenation")
    for value, is_array in ((left, left_is_array), (right, right_is_array)):
        for item in (parse_array(value) or []) if is_array else (value,):
            items.add(item, _array_element(item)[2])
    if left is None and right is None:
        return None
    return format_array(items.parts, "array concatenation")


class PgArrayAgg:
    """``array_agg`` / ``ARRAY(SELECT ...)``: PostgreSQL text array, NULL when empty."""

    def __init__(self) -> None:
        self._items = _array_bounded("array_agg result")
        self._seen = False

    def step(self, value) -> None:
        self._items.add(value, _array_element(value)[2])
        self._seen = True

    def finalize(self):
        return format_array(self._items.parts, "array_agg result") if self._seen else None


def pg_array_element(array, index):
    """``arr[i]``: 1-based for arrays, 0-based for int2vector / oidvector."""
    items = parse_array(array)
    if items is None or index is None:
        return None
    position = int(index) - (0 if _is_vector(array) else 1)
    if 0 <= position < len(items):
        return items[position]
    return None


def pg_array_contains(array, value) -> int | None:
    """``value = ANY(arr)``."""
    items = parse_array(array)
    if items is None or value is None:
        return None
    wanted = str(value)
    if any(item is not None and str(item) == wanted for item in items):
        return 1
    return None if any(item is None for item in items) else 0


def pg_array_json(array) -> str:
    """JSON list for ``json_each`` (``unnest`` / ``_pg_expandarray``)."""
    out = _Bounded("array value", frame=2, separator=2)
    for item in parse_array(array) or ():
        out.reserve(_json_size(item))
        out.parts.append(json.dumps(item, ensure_ascii=False))
    return "[" + ", ".join(out.parts) + "]"


_JSON_ESCAPED_RE = re.compile(r'["\\\x00-\x1f]')


def _json_size(item) -> int:
    """Bytes ``json.dumps(item, ensure_ascii=False)`` writes, without
    writing it: a string's quotes and escapes (two bytes for a quote, a
    backslash or a short control escape, six for ``\\u00XX``)."""
    if not isinstance(item, str):
        return len(json.dumps(item))  # an integer or null: short
    extra = sum(
        1 if found.group() in '"\\\b\f\n\r\t' else 5
        for found in _JSON_ESCAPED_RE.finditer(item)
    )
    return _utf8_len(item) + 2 + extra


def pg_json_build_object(*arguments) -> str:
    """``json_build_object(k, v, ...)``; each value comes with its type OID."""
    if len(arguments) % 3:
        raise CatalogueFunctionError("argument list must have even number of elements", sqlstate="22023")
    out = _Bounded("json_build_object result", frame=2, separator=2)
    for key, value, oid in zip(*[iter(arguments)] * 3):
        if key is None:
            raise CatalogueFunctionError("null value not allowed for object key", sqlstate="22004")
        if value is not None and oid == 16:
            text = "true" if value else "false"
        elif value is not None and oid in (114, 3802):  # json, jsonb
            text = str(value)
        else:
            text = json.dumps(value, ensure_ascii=False)
        pair = f"{json.dumps(str(key), ensure_ascii=False)} : {text}"
        out.add(pair, _utf8_len(pair))
    return "{" + ", ".join(out.parts) + "}"


def pg_series_json(start, stop, step=1) -> str:
    """JSON list for ``json_each`` (``generate_series``), built a number at a
    time within the element and size limits."""
    if start is None or stop is None or step is None:
        return "[]"
    start, stop, step = int(start), int(stop), int(step)
    if step == 0:
        raise CatalogueFunctionError("step size cannot equal zero")
    series = range(start, stop + (1 if step > 0 else -1), step)
    if len(series) > MAX_SET_ELEMENTS:
        raise _set_too_large("generate_series result")
    out = _Bounded("generate_series result", frame=2, separator=2)
    for number in series:
        text = str(number)
        out.add(text, len(text))
    return "[" + ", ".join(out.parts) + "]"


def array_upper(array, dimension):
    items = parse_array(array)
    if not items or dimension is None or int(dimension) != 1:
        return None
    return len(items) - (1 if _is_vector(array) else 0)


def array_lower(array, dimension):
    items = parse_array(array)
    if not items or dimension is None or int(dimension) != 1:
        return None
    return 0 if _is_vector(array) else 1


def array_length(array, dimension):
    items = parse_array(array)
    if not items or dimension is None or int(dimension) != 1:
        return None
    return len(items)


def cardinality(array):
    items = parse_array(array)
    return None if items is None else len(items)


def array_to_string(array, separator, null_string=None):
    items = parse_array(array)
    if items is None or separator is None:
        return None
    separator = str(separator)
    out = _Bounded("array_to_string result", elements=False,
                   separator=_utf8_len(separator))
    for item in items:
        if item is None:
            if null_string is None:
                continue
            text = str(null_string)
        else:
            text = str(item)
        out.add(text, _utf8_len(text))
    return separator.join(out.parts)


# ---------------------------------------------------------------------------
# Operators and scalar helpers
# ---------------------------------------------------------------------------

def pg_regex_match(value, pattern, case_insensitive) -> int | None:
    """``~`` / ``~*`` (POSIX regular expression match).

    The pattern is read by Python's regular-expression parser and matched by
    a state-set simulation whose work grows linearly with the value's length,
    never by backtracking. Compiling and matching both call ``check_budget``
    as they go, so the statement's deadline and cancel stop them.
    """
    if value is None or pattern is None:
        return None
    flags = re.IGNORECASE if case_insensitive else 0
    return 1 if _regex_program(str(pattern), flags).search(str(value)) else 0


# Longest pattern, most automaton states and most compile work (states plus
# character-class members) one pattern may take; PostgreSQL also refuses a
# pattern that would need too large an automaton.
_MAX_REGEX_PATTERN = 64 * 1024
_MAX_REGEX_STATES = 10_000
_MAX_REGEX_COMPILE_WORK = 1_000_000
# Compiled programs kept for reuse: how many, and the largest one admitted
# (pattern length and states), so the cache stays small.
_REGEX_CACHE_ENTRIES = 128
_REGEX_CACHE_PATTERN = 1024
_REGEX_CACHE_STATES = 1000


def _regex_too_complex() -> CatalogueFunctionError:
    return CatalogueFunctionError(
        "invalid regular expression: regular expression is too complex",
        sqlstate="2201B",
    )

_ANCHORS = frozenset({
    _sre.AT_BEGINNING, _sre.AT_BEGINNING_STRING, _sre.AT_END,
    _sre.AT_END_STRING, _sre.AT_BOUNDARY, _sre.AT_NON_BOUNDARY,
})


def _is_word(ch: str, ascii_only: bool) -> bool:
    """A word character, as ``\\b`` / ``\\B`` read it."""
    if ascii_only and not ch.isascii():
        return False
    return ch.isalnum() or ch == "_"


class _RegexProgram:
    """A pattern compiled to a Thompson automaton.

    Node kinds: ``("char", test, next)`` consumes one character that *test*
    accepts; ``("split", [next, ...])`` is an empty transition to each;
    ``("at", (code, flags), next)`` is an empty transition taken where the
    anchor holds; ``("match",)`` accepts.
    """

    def __init__(self, pattern: str, flags: int) -> None:
        if len(pattern) > _MAX_REGEX_PATTERN:
            raise _regex_too_complex()
        check_budget()
        try:
            parsed = _sre_parser.parse(pattern, flags)
        except re.error as exc:
            raise CatalogueFunctionError(
                f"invalid regular expression: {exc}", sqlstate="2201B",
            ) from exc
        except RecursionError as exc:
            raise _regex_too_complex() from exc
        self._nodes: list[list] = []
        # Matching work of each node: one, plus its character-class members.
        self._cost: list[int] = []
        self._work = 0
        self._tests: dict[tuple, object] = {}
        accept = self._emit("match")
        try:
            self._start = self._sequence(list(parsed), accept, parsed.state.flags)
        except RecursionError as exc:
            raise _regex_too_complex() from exc

    @property
    def size(self) -> int:
        return len(self._nodes)

    def _charge(self, cost: int = 1) -> None:
        """Count compile work, whether or not it emits a state, against the
        compile ceiling and the statement's budget."""
        self._work += cost
        if self._work > _MAX_REGEX_COMPILE_WORK:
            raise _regex_too_complex()
        check_budget()

    def _emit(self, kind: str, a=None, b=None, cost: int = 1) -> int:
        if len(self._nodes) >= _MAX_REGEX_STATES:
            raise _regex_too_complex()
        self._charge(cost)
        self._nodes.append([kind, a, b])
        self._cost.append(cost)
        return len(self._nodes) - 1

    def _sequence(self, items: list, nxt: int, flags: int) -> int:
        self._charge()  # a body that emits nothing is still work to repeat
        for op, av in reversed(items):
            nxt = self._item(op, av, nxt, flags)
        return nxt

    def _item(self, op, av, nxt: int, flags: int) -> int:
        if op in (_sre.LITERAL, _sre.NOT_LITERAL, _sre.ANY, _sre.IN):
            cost = 1 + (len(av) if op is _sre.IN else 0)
            if self._work + cost > _MAX_REGEX_COMPILE_WORK:
                raise _regex_too_complex()
            return self._emit("char", self._char_test(op, av, flags), nxt, cost)
        if op is _sre.AT and av in _ANCHORS:
            return self._emit("at", (av, flags), nxt)
        if op is _sre.BRANCH:
            return self._emit("split", [self._sequence(list(alt), nxt, flags) for alt in av[1]])
        if op is _sre.SUBPATTERN:
            _group, add_flags, del_flags, body = av
            return self._sequence(list(body), nxt, (flags | add_flags) & ~del_flags)
        if op in (_sre.MAX_REPEAT, _sre.MIN_REPEAT):
            low, high, body = av
            body = list(body)
            if not body:
                return nxt  # an empty body repeated is still empty
            if high is _sre.MAXREPEAT:
                loop = self._emit("split", [])
                self._nodes[loop][1] = [self._sequence(body, loop, flags), nxt]
                tail = loop
            else:
                tail = nxt
                for _ in range(high - low):
                    tail = self._emit("split", [self._sequence(body, tail, flags), nxt])
            for _ in range(low):
                tail = self._sequence(body, tail, flags)
            return tail
        raise CatalogueFunctionError(
            "regular expression back-references, look-around and atomic "
            "groups are not supported in catalogue queries",
            sqlstate="0A000",
        )

    def _char_test(self, op, av, flags: int):
        """A test for one character: ``.``, a literal or a character class.

        A literal or class is matched by Python's regular-expression engine,
        compiled from this one parsed item under the flags in scope, so case
        folding (``~*``) and ``\\d`` / ``\\w`` / ``\\s`` mean what they mean
        to that engine. The item consumes exactly one character, so no
        backtracking is possible. A test is compiled once per program; its
        compile work, which expands each range over its Basic Multilingual
        Plane part, is charged first.
        """
        if op is _sre.ANY:
            dotall = bool(flags & _sre.SRE_FLAG_DOTALL)
            return lambda ch: dotall or ch != "\n"
        if op in (_sre.LITERAL, _sre.NOT_LITERAL) and not flags & _sre.SRE_FLAG_IGNORECASE:
            wanted = chr(av)
            if op is _sre.LITERAL:
                return lambda ch: ch == wanted
            return lambda ch: ch != wanted
        key = (op, tuple(av) if op is _sre.IN else av, flags)
        test = self._tests.get(key)
        if test is None:
            if op is _sre.IN:
                self._charge(sum(
                    max(min(value[1], 0xFFFF) - value[0] + 1, 1)
                    for kind, value in av if kind is _sre.RANGE
                ))
            item = _sre_parser.SubPattern(_sre_parser.State(), [(op, av)])
            program = _sre_compiler.compile(item, flags)
            test = self._tests[key] = lambda ch: program.fullmatch(ch) is not None
        return test

    @staticmethod
    def _anchor_holds(code, flags: int, text: str, pos: int) -> bool:
        n = len(text)
        multiline = bool(flags & _sre.SRE_FLAG_MULTILINE)
        if code is _sre.AT_BEGINNING:
            return pos == 0 or (multiline and text[pos - 1] == "\n")
        if code is _sre.AT_BEGINNING_STRING:
            return pos == 0
        if code is _sre.AT_END:
            if multiline:
                return pos == n or text[pos] == "\n"
            return pos == n or (pos == n - 1 and text[pos] == "\n")
        if code is _sre.AT_END_STRING:
            return pos == n
        ascii_only = bool(flags & _sre.SRE_FLAG_ASCII)
        before = pos > 0 and _is_word(text[pos - 1], ascii_only)
        after = pos < n and _is_word(text[pos], ascii_only)
        if code is _sre.AT_BOUNDARY:
            return before != after
        return before == after  # AT_NON_BOUNDARY

    def _closure(self, starts: list[int], text: str, pos: int) -> tuple[list[int], bool, int]:
        """The character nodes reachable from *starts* at *pos* without
        consuming input, whether the match node is reachable, and how many
        nodes were visited."""
        nodes = self._nodes
        stack = list(starts)
        seen: set[int] = set()
        reached: list[int] = []
        matched = False
        while stack:
            index = stack.pop()
            if index in seen:
                continue
            seen.add(index)
            node = nodes[index]
            kind = node[0]
            if kind == "char":
                reached.append(index)
            elif kind == "split":
                stack.extend(reversed(node[1]))
            elif kind == "at":
                if self._anchor_holds(node[1][0], node[1][1], text, pos):
                    stack.append(node[2])
            else:
                matched = True
        return reached, matched, len(seen)

    def search(self, text: str) -> bool:
        nodes, cost = self._nodes, self._cost
        pending: list[int] = []
        work = 0
        for pos in range(len(text) + 1):
            # Unanchored search: a match may also start at this position.
            current, matched, visited = self._closure(pending + [self._start], text, pos)
            if matched:
                return True
            if pos == len(text):
                return False
            ch = text[pos]
            pending = [nodes[index][2] for index in current if nodes[index][1](ch)]
            work += visited + sum(cost[index] for index in current)
            if work >= _CHECK_INTERVAL:
                check_budget()
                work = 0
        return False


_regex_cache: collections.OrderedDict[tuple[str, int], _RegexProgram] = collections.OrderedDict()
_regex_cache_lock = threading.Lock()


def _regex_program(pattern: str, flags: int) -> _RegexProgram:
    """The compiled program of *pattern*, from the cache when it is there.

    Only small programs are kept, at most ``_REGEX_CACHE_ENTRIES`` of them,
    least recently used first out.
    """
    key = (pattern, flags)
    with _regex_cache_lock:
        program = _regex_cache.get(key)
        if program is not None:
            _regex_cache.move_to_end(key)
            return program
    program = _RegexProgram(pattern, flags)
    if len(pattern) <= _REGEX_CACHE_PATTERN and program.size <= _REGEX_CACHE_STATES:
        with _regex_cache_lock:
            _regex_cache[key] = program
            while len(_regex_cache) > _REGEX_CACHE_ENTRIES:
                _regex_cache.popitem(last=False)
    return program


def pg_bool_text(value):
    """``bool::text``."""
    if value is None:
        return None
    return "true" if int(value) else "false"


def quote_ident(value):
    """``quote_ident``: quote when not a plain lower-case identifier."""
    if value is None:
        return None
    text = str(value)
    if re.fullmatch(r"[a-z_][a-z0-9_]*", text) and text not in _RESERVED_WORDS:
        return text
    return '"' + text.replace('"', '""') + '"'


def quote_literal(value):
    if value is None:
        return None
    text = str(value)
    if "\\" in text:
        return "E'" + text.replace("\\", "\\\\").replace("'", "''") + "'"
    return "'" + text.replace("'", "''") + "'"


# Reserved key words (PostgreSQL 15, category R) — quote_ident quotes them.
_RESERVED_WORDS = frozenset("""
all analyse analyze and any array as asc asymmetric both case cast check collate
column constraint create current_catalog current_date current_role current_time
current_timestamp current_user default deferrable desc distinct do else end
except false fetch for foreign from grant group having in initially intersect
into lateral leading limit localtime localtimestamp not null offset on only or
order placing primary references returning select session_user some symmetric
system_user table then to trailing true union unique user using variadic when
where window with
""".split())


def parse_qualified_name(text: str) -> tuple[str | None, str]:
    """``schema.name`` / ``"Quoted".name`` -> (schema, name) with PostgreSQL folding."""
    parts: list[str] = []
    i, n = 0, len(text)
    while i < n:
        if text[i] == '"':
            j = i + 1
            chars = []
            while j < n:
                if text[j] == '"':
                    if j + 1 < n and text[j + 1] == '"':
                        chars.append('"')
                        j += 2
                        continue
                    break
                chars.append(text[j])
                j += 1
            parts.append("".join(chars))
            i = j + 1
        else:
            j = text.find(".", i)
            j = n if j < 0 else j
            parts.append(text[i:j].strip().lower())
            i = j
        if i < n and text[i] == ".":
            i += 1
    if not parts or len(parts) > 3:
        raise CatalogueFunctionError(f'invalid name syntax: "{text}"')
    if len(parts) == 1:
        return None, parts[0]
    return parts[-2], parts[-1]


# ---------------------------------------------------------------------------
# format_type (PostgreSQL's format_type_extended)
# ---------------------------------------------------------------------------

_SQL_TYPE_NAMES = {
    "bool": "boolean", "float4": "real", "float8": "double precision",
    "int2": "smallint", "int4": "integer", "int8": "bigint", "varbit": "bit varying",
    "varchar": "character varying", "interval": "interval",
}
NUMERIC_TYPMOD_SCALE_MASK = 0x7FF
_NUMERIC_TYPMOD_SCALE_SIGN = 0x400


def format_type(oid, typmod, types: dict[int, dict]) -> str | None:
    """``format_type(type_oid, typemod)``; *types* maps OID -> pg_type row."""
    if oid is None:
        return None
    row = types.get(int(oid))
    if row is None:
        return "???"
    typmod_given = typmod is not None
    typmod = int(typmod) if typmod is not None else -1
    element = int(row.get("typelem") or 0)
    # a true array (int2vector / oidvector are plain-storage, not arrays)
    if element and int(row.get("typlen") or 0) == -1 and row.get("typstorage") != "p":
        inner = format_type(element, typmod if typmod_given else None, types)
        return f"{inner}[]"
    name = row["typname"]
    with_mod = typmod >= 0
    if name == "bpchar":
        if with_mod:
            return f"character({typmod - 4})"
        return "bpchar" if typmod_given else "character"
    if name in ("varchar", "bit", "varbit") and with_mod:
        base = {"varchar": "character varying", "bit": "bit", "varbit": "bit varying"}[name]
        return f"{base}({typmod - 4 if name == 'varchar' else typmod})"
    if name == "numeric":
        if with_mod:
            value = typmod - 4
            # PostgreSQL stores the scale as a signed 11-bit value.
            scale_bits = value & NUMERIC_TYPMOD_SCALE_MASK
            scale = (scale_bits ^ _NUMERIC_TYPMOD_SCALE_SIGN) - _NUMERIC_TYPMOD_SCALE_SIGN
            return f"numeric({(value >> 16) & 0xFFFF},{scale})"
        return "numeric"
    if name in ("time", "timetz", "timestamp", "timestamptz"):
        base = "time" if name.startswith("time") and not name.startswith("timestamp") else "timestamp"
        zone = " with time zone" if name.endswith("tz") else " without time zone"
        precision = f"({typmod})" if with_mod else ""
        return f"{base}{precision}{zone}"
    if name in _SQL_TYPE_NAMES:
        return _SQL_TYPE_NAMES[name]
    if name == "bit":
        return "bit"
    quoted = quote_ident(name)
    if name == "char":
        quoted = '"char"'
    namespace = row.get("nspname")
    if namespace and namespace not in ("pg_catalog", "public"):
        return f"{quote_ident(namespace)}.{quoted}"
    return quoted


def current_schemas(include_implicit) -> str:
    """``current_schemas(bool)`` for search_path ``"$user", public``."""
    if include_implicit is None:
        return None
    return format_array(["pg_catalog", "public"] if int(include_implicit) else ["public"])


# ---------------------------------------------------------------------------
# Encodings, sizes, privileges
# ---------------------------------------------------------------------------

# PostgreSQL's pg_enc (src/include/mb/pg_wchar.h), by encoding number.
_ENCODINGS = (
    "SQL_ASCII", "EUC_JP", "EUC_CN", "EUC_KR", "EUC_TW", "EUC_JIS_2004", "UTF8",
    "MULE_INTERNAL", "LATIN1", "LATIN2", "LATIN3", "LATIN4", "LATIN5", "LATIN6",
    "LATIN7", "LATIN8", "LATIN9", "LATIN10", "WIN1256", "WIN1258", "WIN866",
    "WIN874", "KOI8R", "WIN1251", "WIN1252", "ISO_8859_5", "ISO_8859_6",
    "ISO_8859_7", "ISO_8859_8", "WIN1250", "WIN1253", "WIN1254", "WIN1255",
    "WIN1257", "KOI8U", "SJIS", "BIG5", "GBK", "UHC", "GB18030", "JOHAB",
    "SHIFT_JIS_2004",
)


def pg_encoding_to_char(encoding):
    if encoding is None:
        return None
    number = int(encoding)
    return _ENCODINGS[number] if 0 <= number < len(_ENCODINGS) else ""


def pg_char_to_encoding(name):
    if name is None:
        return None
    lookup = str(name).upper().replace("-", "").replace("_", "")
    for number, known in enumerate(_ENCODINGS):
        if known.replace("_", "") == lookup:
            return number
    return -1


_SIZE_UNITS = (  # PostgreSQL 15 size_pretty_units: name, limit, half-round, bits
    ("bytes", 10 * 1024, False, 0), ("kB", 20 * 1024 - 1, True, 10),
    ("MB", 20 * 1024 - 1, True, 20), ("GB", 20 * 1024 - 1, True, 30),
    ("TB", 20 * 1024 - 1, True, 40), ("PB", 20 * 1024 - 1, True, 50),
)


def _c_div(value: int, divisor: int) -> int:
    """C integer division (truncates toward zero)."""
    quotient = abs(value) // divisor
    return quotient if value >= 0 else -quotient


def pg_size_pretty(size):
    """``pg_size_pretty(bigint)`` (PostgreSQL 15 algorithm)."""
    if size is None:
        return None
    size = int(size)
    for index, (name, limit, half_round, bits) in enumerate(_SIZE_UNITS):
        last = index == len(_SIZE_UNITS) - 1
        if last or abs(size) < limit:
            if half_round:
                size = _c_div(size + (1 if size >= 0 else -1), 2)
            return f"{size} {name}"
        following = _SIZE_UNITS[index + 1]
        shift = following[3] - bits - int(following[2]) + int(half_round)
        size = _c_div(size, 1 << shift)
    return None


# Privileges a read-only governed catalogue grants on the objects it lists.
_GRANTED = {
    "table": {"SELECT"},
    "column": {"SELECT"},
    "schema": {"USAGE"},
    "database": {"CONNECT"},
    "function": {"EXECUTE"},
    "type": {"USAGE"},
    "sequence": set(),
    "tablespace": set(),
    "language": set(),
    "foreign data wrapper": set(),
    "server": set(),
}
_KNOWN_PRIVILEGES = {
    "table": {"SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"},
    "column": {"SELECT", "INSERT", "UPDATE", "REFERENCES"},
    "schema": {"USAGE", "CREATE"},
    "database": {"CONNECT", "CREATE", "TEMPORARY", "TEMP"},
    "function": {"EXECUTE"},
    "type": {"USAGE"},
    "sequence": {"USAGE", "SELECT", "UPDATE"},
    "tablespace": {"CREATE"},
    "language": {"USAGE"},
    "foreign data wrapper": {"USAGE"},
    "server": {"USAGE"},
}


def privilege_granted(kind: str, privileges) -> int:
    """PostgreSQL's privilege-string check: true when ANY listed privilege holds.

    The gateway is read-only: it grants reading what the caller's persona
    lists, never writing.
    """
    if privileges is None:
        raise CatalogueFunctionError("privilege string must not be null")
    granted = False
    for item in str(privileges).split(","):
        word = item.strip().upper()
        with_grant = word.endswith(" WITH GRANT OPTION")
        word = word.removesuffix(" WITH GRANT OPTION").strip()
        if word not in _KNOWN_PRIVILEGES[kind]:
            raise CatalogueFunctionError(f'unrecognized privilege type: "{item.strip()}"')
        if word in _GRANTED[kind] and not with_grant:
            granted = True
    return 1 if granted else 0
