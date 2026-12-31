# SPDX-License-Identifier: Apache-2.0

"""CTEM Cases: how one installed version stands on a flaw, for any product (#6750, pure).

:func:`verdict` is the one comparison of the gate and of the case. It is given versions and ranges, never a name to
recognise: what it cannot read from the numbers it answers as unknown, with the reason.

- The affected ranges the source states decide first (:func:`by_ranges`), each on the product it is stated for.
- Else the version is compared with the fix of its own release line. Where the fixes of a flaw differ before their last
  number is where the lines part (:func:`branch_points`): 15.8.4 beside 26.7.2 part at the first number, 10.0.26100.x
  beside 10.0.26200.x at the third. 4.8.4813 and 4.8.9366 differ in their last number: two fixes of one line.
- A release number and a build number (4.8.1.0 and 4.8.9366.0) are not on one scale: neither is below the other.

For the reasons of :data:`KEPT` the data places the version nowhere: :func:`gate_reading` and :func:`case_reading`
then read the fixes alone, as they did before the ranges were read.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from functools import lru_cache
from itertools import pairwise
from typing import NamedTuple

from app.services.ctem.assets.fixed_version import compare_versions, parse_version, same_version

BELOW, FIXED, NOT_AFFECTED, UNKNOWN = "below", "fixed", "not_affected", "unknown"

#: The version is older than every fixed line: the source names no fix for it, and it is older than all of them.
OLDER_LINE = "older_than_every_fixed_line"
#: The version is between two stated ranges, on a line none of them speaks of.
BETWEEN_RANGES = "between_two_stated_ranges"
#: The version is on another build than every fix or range that could speak of it: a release beside, or an older one.
OTHER_BUILD = "on_a_build_nothing_speaks_of"
#: Why a version is not placed.
NO_LINE = "no_fix_on_its_line"
OTHER_SCALE = "not_the_same_numbering"
INCOMPLETE = "leaves_out_the_number_that_decides"
BETWEEN = "between_two_fixes_of_its_line"
DISAGREE = "the_ranges_of_the_products_it_may_be_disagree"
SEVERAL_PRODUCTS = "the_name_covers_several_products"
CONTRADICTS = "the_range_starts_after_it_ends"

#: Two numbers at one place are a release and a build when one is under the first and the other from the second on.
_RELEASE_UNDER, _BUILD_FROM = 100, 1000
#: A first number in here is a year: a product numbered by date, later than its own smaller numbers.
_YEARS = range(1990, 2100)

_LEADING = re.compile(r"(?:\d+:)?v?(\d+(?:\.\d+)*)", re.IGNORECASE)
_DOTTED = re.compile(r"(?<![\w.])\d+(?:\.\d+)+")
_JOINED = re.compile(r"\s+and\s+|[,;&]", re.IGNORECASE)
#: ``4.2.0.1 or later`` is the version it starts with.
_ONWARD = re.compile(r"\s+(?:or|and)\s+(?:later|above|newer|higher|greater)\b.*$", re.IGNORECASE)
_FROM = re.compile(r"^(?:>=|==?)\s*")
_OLDER = re.compile(r"^<|\b(?:and|or)\s+(?:earlier|below|older|prior|lower)\b", re.IGNORECASE)
_BOUND = re.compile(r"(<=|<|>=|>|==|=)?\s*(v?\d[\w.+:~-]*\*?)", re.IGNORECASE)
_SPAN = re.compile(r"(v?\d+(?:\.\w+)+)\s*-\s*(v?\d+(?:\.\w+)+)", re.IGNORECASE)
#: ``8.2.x`` and ``8.2.*`` name the line 8.2: as the start of a range, 8.2.
_ANY_LAST = re.compile(r"(?:\.(?:x|\*))+$", re.IGNORECASE)
#: ``1.5.4 Build 260428``: a version, then words and whole numbers. Another dotted number or a sign is no such end.
_WORDED = re.compile(r"(<=?)\s*(v?\d+(?:\.\d+)+)(\s+(?=[^\s\d.<>=*]*[a-z(])[^.<>=*]*)", re.IGNORECASE)
#: A name closed by its own range, outside a bracket: ``acme >= 8.0.0, < 8.23.2``.
_INLINE = re.compile(r"([^<>=(]*[^<>=(\s])\s*((?:<=|<|>=|>|==|=)\s*v?\d.*)", re.IGNORECASE)
#: The bracket that closes a reported version, its build tag: ``27.0.1 (26A434)``.
_BRACKET = re.compile(r"\s*\([^()]*\)\s*$")
#: A commit identifier in the place of a version: it orders nothing.
_COMMIT = re.compile(r"(?=[0-9a-f]*[a-f])[0-9a-f]{7,40}", re.IGNORECASE)

Point = tuple[int, ...]
Bounds = tuple[tuple[str, str], ...]


class Verdict(NamedTuple):
    status: str
    reason: str | None = None
    #: The fix the version was compared with, or the bound that closes the range it is in.
    fix: str | None = None
    #: Whether a range the source states decided, and not a fix.
    stated: bool = False


class _Range(NamedTuple):
    product: str
    bounds: Bounds
    #: The numbers of its start (``()`` without one: a start at 0 says nothing) and of its end.
    low: Point
    high: Point
    end: str | None
    #: The end as the source wrote it, when words follow its numbers: it says nothing of a version with these numbers.
    worded: str | None = None


# --- Numbers ----------------------------------------------------------------------------------------------------------


def _visible(value: str | None) -> str:
    """*value* without the characters nobody sees (zero-width spaces, marks): they are no part of a version."""
    text = str(value or "")
    if not text.isascii():
        text = "".join(ch for ch in text if unicodedata.category(ch) != "Cf")
    return text.strip()


@lru_cache(maxsize=65536)
def numbers(version: str) -> Point:
    """The leading dotted numbers of *version*, its epoch and ``v`` left out."""
    head = _LEADING.match(_visible(version))
    return tuple(int(n) for n in head[1].split(".")) if head else ()


@lru_cache(maxsize=65536)
def read_version(value: str | None) -> tuple[str, bool]:
    """``(version, whether a name precedes it)`` of a reported *value*: ``Windows 11 10.0.26200.9911``, ``Tahoe 26.7``.

    A value that starts with a number is the version as written, a closing bracket left out: ``26.7 (25G56)`` is
    26.7. Behind a name the longest dotted number is, and what it leaves out is not known: the name is a release.
    """
    text = _BRACKET.sub("", _visible(value))
    if _LEADING.match(text):
        return text, False
    found = _DOTTED.findall(text)
    return (max(found, key=len), True) if found else ("", False)


def parts_of(fixes: Iterable[str]) -> list[str]:
    """The fixes one by one: a joined one (``4.8.1 AND 4.8.2``) is split, one that is no version left out.

    ``>= 8.7.2`` is the fix 8.7.2. ``< 7.13.0`` and ``2.5.3 and earlier`` name older versions, not a fix.
    """
    return list(dict.fromkeys(part for fix in fixes for part in _parts_of(str(fix or ""))))


@lru_cache(maxsize=65536)
def _parts_of(fix: str) -> tuple[str, ...]:
    text = _visible(fix)
    if _OLDER.search(text):
        return ()
    split = (part.strip() for part in _JOINED.split(_FROM.sub("", _ONWARD.sub("", text))))
    return tuple(p for p in split if parse_version(p) is not None and not _COMMIT.fullmatch(p))


def _shared(left: Point, right: Point) -> int:
    count = 0
    while count < min(len(left), len(right)) and left[count] == right[count]:
        count += 1
    return count


def _last(point: Point) -> int:
    """The place of the last number of *point* that is not zero."""
    return max((n for n, value in enumerate(point) if value), default=0)


def branch_points(fixes: Iterable[str]) -> frozenset[Point]:
    """The numbers after which the release lines of a product part, read from the *fixes* of one flaw."""
    points: set[Point] = set()
    known = sorted({numbers(f) for f in fixes} - {()})
    for left, right in pairwise(known):
        width = max(len(left), len(right))
        a, b = (p + (0,) * (width - len(p)) for p in (left, right))
        at = _shared(a, b)
        if at < width and (at == 0 or at < max(_last(left), _last(right))):
            points.add(a[:at])
    return frozenset(points)


def _other_scale(left: Point, right: Point) -> bool:
    """Whether *left* and *right* part on a release number and a build number (``4.8.1`` and ``4.8.9366``).

    Behind a shared build both go on with a revision: 10.0.17763.0 and 10.0.17763.9020 are on one scale.
    """
    at = _shared(left, right)
    if at >= min(len(left), len(right)) or any(_is_build(n, i) for i, n in enumerate(left[:at])):
        return False
    low, high = sorted((left[at], right[at]))
    return low < _RELEASE_UNDER and _is_build(high, at)


def _is_build(number: int, place: int) -> bool:
    return number >= _BUILD_FROM and not (place == 0 and number in _YEARS)


def _on_build(left: Point, right: Point) -> bool:
    """Whether both are on one build: the numbers they share hold one (10.0.19045.4894 and 10.0.19045.5011)."""
    return any(_is_build(n, i) for i, n in enumerate(left[: _shared(left, right)]))


def _side_by_side(left: Point, right: Point) -> bool:
    """Whether both are numbered by a build and part on it: two releases side by side, not one after the other."""
    at = _shared(left, right)
    if at == 0 or at >= min(len(left), len(right)) or at >= max(_last(left), _last(right)):
        return False
    return min(left[at], right[at]) >= _BUILD_FROM


def _two_builds(left: Point, right: Point) -> bool:
    """Whether both part on a build number, the last one included; behind a shared build they are two revisions."""
    at = _shared(left, right)
    return at < min(len(left), len(right)) and min(left[at], right[at]) >= _BUILD_FROM and not _on_build(left, right)


def _leaves_out(have: Point, bound: Point, *, named: bool) -> bool:
    """Whether *have* stops where *bound* goes on with a number that decides (``4.8`` for ``4.8.9366``)."""
    if len(have) >= len(bound) or bound[: len(have)] != have:
        return False
    rest = next((n for n in bound[len(have) :] if n), 0)
    return rest >= _BUILD_FROM or (named and rest > 0)


# --- The ranges a source states ---------------------------------------------------------------------------------------


@lru_cache(maxsize=65536)
def bounds_of(text: str) -> Bounds | None:
    """The bounds of one stated range (``>= 3.0.0, < 3.0.21``, ``1.0.0-6.8.5``, ``< 5.*``), ``None`` when unreadable."""
    raw = _visible(text)
    if span := _SPAN.fullmatch(raw):
        return ((">=", span[1]), ("<=", span[2]))
    found = _BOUND.findall(raw)
    if not found or _BOUND.sub("", raw).replace(",", "").strip():
        return None
    if any(parse_version(v) is None or _COMMIT.fullmatch(v) for _op, v in found):
        return None
    return tuple(((op or "=").replace("==", "="), v) for op, v in found)


def stated_ranges(name: str, version: str) -> tuple[str, list[str]]:
    """``(product, ranges)`` of an affected Software: its name ends with the start of the range its *version* closes.

    ``("OpenSSL 3.0.0", "<3.0.21")`` is ``("OpenSSL", [">= 3.0.0, < 3.0.21"])``. An end that joins several versions
    (``<2.0.50727.9069 & 4.8.4803.0``) is one range each. Nothing read (``*``, a commit identifier) is ``[]``.
    """
    product, ranges = _stated_ranges(name, version)
    return product, list(ranges)


@lru_cache(maxsize=65536)
def _stated_ranges(name: str, version: str) -> tuple[str, list[str]]:
    name, version = _visible(name), _visible(version)
    if (inline := _INLINE.fullmatch(name)) and (read := bounds_of(inline[2])):
        # #7491: the name holds its whole range (``acme >= 8.0.0, < 8.23.2``): no part of it is the product.
        return inline[1], [", ".join(f"{o} {v}" for o, v in read)]
    product, _, low = name.rpartition(" ")
    low = _ANY_LAST.sub("", low)
    if not product or parse_version(low) is None:
        product, low = name.strip(), ""
    elif _COMMIT.fullmatch(low):
        low = ""
    text = version.strip()
    if text in {"<*", "<=*"}:
        # Every version from the start on.
        return product, [f">= {low}"] if low else []
    op = re.match(r"<=?", text)
    if op is None:
        read = bounds_of(text)
        return product, [", ".join(f"{o} {v}" for o, v in read)] if read else []
    ends = [f"{op[0]} {end}" for end in parts_of([text[op.end() :]])]
    joined = len(ends) > 1
    out = []
    for end in ends:
        read = bounds_of(end)
        if read is None and (worded := _WORDED.fullmatch(end)):
            read = ((worded[1], worded[2]),)
        if read is None or len(read) != 1:
            continue
        # A start on another line than one of several ends says nothing of that end.
        # One equal to it (``133.0.6943.126`` and ``<133.0.6943.126``) states the end alone.
        starts = (
            low
            and not same_version(low, read[0][1])
            and not (joined and _shared(numbers(low), numbers(read[0][1])) < 2)
        )
        out.append(f">= {low}, {end}" if starts else end)
    return product, out


@lru_cache(maxsize=65536)
def _range(product: str, text: str) -> _Range | None:
    start, comma, last = _visible(text).rpartition(", ")
    worded = _WORDED.fullmatch(last)
    bounds = bounds_of(f"{start}{comma}{worded[1]} {worded[2]}" if worded else text)
    if bounds is None:
        return None
    end = next((v for op, v in bounds if op in {"<", "<="}), None)
    low = next((numbers(v) for op, v in bounds if op in {">", ">="}), ())
    return _Range(
        product,
        bounds,
        low if any(low) else (),
        numbers(end) if end else (),
        end,
        last[worded.start(2) :] if worded else None,
    )


def _holds(version: str, have: Point, op: str, bound: str) -> bool:
    if bound.endswith("*"):
        prefix = numbers(bound)
        return have[: len(prefix)] <= prefix
    cmp = compare_versions(version, bound)
    if cmp is None:
        return False
    if op == "=":
        # A listed version names its line: 5.4 is 5.4 and 5.4.4, never 5.40.
        listed = numbers(bound)
        return cmp == 0 or (len(listed) > 1 and have[: len(listed)] == listed)
    if op == "<=" and len(numbers(bound)) > 1 and have[: len(numbers(bound))] == numbers(bound):
        # So does an end that is itself affected: 5.5.247 is in ``<= 5.5``.
        return True
    if op in {">", ">="} and have == numbers(bound):
        # The start of a range is read on its numbers: ``22.1`` is on the range that starts at ``22.1-EVO``.
        return True
    return {"<": cmp < 0, "<=": cmp <= 0, ">": cmp > 0, ">=": cmp >= 0}[op]


def _past(version: str, have: Point, own: _Range, others: Sequence[_Range]) -> bool:
    """Whether *version* is past the end of its *own* range, on the line this range speaks of.

    The line is what its start and its end share. Without another range after the version nothing else claims it;
    with one, the version is nearer to the end it passed than to what comes next: 11.4.9 is past ``< 11.4.4`` beside
    ``>= 11.5.0``, 21.3 is past nothing beside 21.2 and 21.4.
    """
    line = own.high[: _shared(own.low, own.high)]
    if have[: len(line)] != line or not _reached(version, own):
        return False
    after = [r.low or r.high for r in others if r is not own and r.end and not _reached(version, r)]
    return all(_shared(have, own.high) > _shared(have, a) for a in after)


def _reached(version: str, own: _Range) -> bool:
    if own.end is None:
        return False
    return (compare_versions(version, own.end.rstrip("*").rstrip(".")) or 0) >= 0 and not _holds(
        version, numbers(version), "<=" if own.end.endswith("*") else "<", own.end
    )


def by_ranges(
    version: str, ranges: Mapping[str, Sequence[str]], *, named: bool = False, partial: bool = False
) -> Verdict | None:
    """How *version* stands on the *ranges* the source states per product it may be; ``None`` when they do not decide.

    Inside a range is below. Past the end of a range on its own line, or at or above every end, is not affected; a
    list of single versions never says that another one is safe. Older than every end, or between two ranges, is no
    proof: the start of a range is only where its source began to look. When another product's range, passed by the
    version, ends as near to it as the one that holds it, the row does not say which one it is. *partial*: the row
    names less than these products, so a range on another build than the version's may speak of another release.
    """
    have = numbers(version)
    read = [_range(product, text) for product, texts in ranges.items() for text in texts]
    known = [r for r in read if r is not None]
    ended = [r for r in known if r.end]
    if any(r.worded and have[: len(r.high)] == r.high for r in ended):
        # ``1.5.4`` against ``< 1.5.4 Build 260428``: the words decide, and nothing here orders them.
        return None
    held, scale, contradicts = [], [], False
    for one in known:
        if one.end and not one.end.endswith("*"):
            if one.low and one.low > one.high:
                # Only a version below the end, on its line, is placed: the start says nothing.
                contradicts = True
                if _shared(have, one.high) >= 2 and _holds(version, have, "<", one.end):
                    held.append(one)
                continue
            if _other_scale(have, one.high) or _leaves_out(have, one.high, named=named):
                scale.append(one)
                continue
        if all(_holds(version, have, op, v) for op, v in one.bounds):
            held.append(one)
    near = max((_shared(have, r.high) if r.end else len(have) for r in held), default=-1)
    if scale and max(_shared(have, r.high) for r in scale) >= near:
        return Verdict(UNKNOWN, OTHER_SCALE, stated=True)
    if partial and ended and all(_side_by_side(have, r.high) for r in ended if not r.end.endswith("*")):  # type: ignore[union-attr]
        return Verdict(UNKNOWN, OTHER_BUILD, stated=True)
    if held:
        holders = {r.product for r in held}
        passed = [r for r in ended if r.product not in holders and _past(version, have, r, ())]
        if any(_on_build(have, r.high) and _shared(have, r.high) > near for r in passed):
            # The version is on the build of the range it passed, and no range that holds it is: this one is its own.
            return Verdict(NOT_AFFECTED, stated=True)
        if any(_shared(have, r.high) >= near for r in passed):
            return Verdict(UNKNOWN, DISAGREE, stated=True)
        ends = [r for r in held if r.end]
        nearest = max(ends, key=lambda r: (_shared(have, r.high), [-n for n in r.high]), default=None)
        return Verdict(BELOW, None, (nearest.worded or nearest.end) if nearest else None, stated=True)
    if contradicts:
        return Verdict(UNKNOWN, CONTRADICTS, stated=True)
    if len(known) < len(read) or not ended:
        return None
    if all(_reached(version, r) for r in ended) or any(_past(version, have, r, ended) for r in ended):
        return Verdict(NOT_AFFECTED, stated=True)
    if not any(_reached(version, r) for r in ended):
        return Verdict(UNKNOWN, OLDER_LINE, stated=True)
    return Verdict(UNKNOWN, BETWEEN_RANGES, stated=True)


# --- The comparison ---------------------------------------------------------------------------------------------------


def verdict(
    version: str | None,
    fixes: Iterable[str],
    *,
    ranges: Mapping[str, Sequence[str]] | None = None,
    partial: bool = False,
    every_fix: bool = False,
) -> Verdict:
    """How *version* stands on a flaw: its stated *ranges* per product, else its *fixes*.

    *every_fix*: the fixes are those of several flaws, so all of a line's are needed. Those of one flaw between which
    the version falls are fixes of two products of one line: unknown. *partial*: see :func:`by_ranges`.
    """
    text, named = read_version(version)
    have = numbers(text)
    if not have or parse_version(text) is None:
        return Verdict(UNKNOWN)
    found = _by_fixes(text, have, parts_of(fixes), named=named, every_fix=every_fix)
    stated = by_ranges(text, ranges, named=named, partial=partial) if ranges else None
    if stated is None or (stated.reason == OLDER_LINE and found.reason == NO_LINE):
        # Older than every stated end, but not than every fix: the fixes show it is on none of their lines.
        return found
    if stated.status == NOT_AFFECTED and found.reason == OTHER_SCALE:
        # Past the ranges of the other lines; the fix of its own is on another numbering.
        return found
    if stated.reason in {OTHER_SCALE, CONTRADICTS} or found.fix is None or found.reason is not None:
        return stated
    # A fix nearer to the version than the end of every range is the one of its own line: 15.8 for 15.8.1, beside
    # ranges that end at 15.8 and at 26.6.2.
    known = [r for product, texts in (ranges or {}).items() for t in texts if (r := _range(product, t)) and r.end]
    at = _shared(have, numbers(found.fix))
    near = _shared(have, numbers(stated.fix)) if stated.status == BELOW and stated.fix else None
    if near is None:
        near = (
            _listed(text, have, ranges or {})
            if stated.status == BELOW
            else max((_shared(have, r.high) for r in known), default=0)
        )
    if at <= near:
        return stated
    if stated.status == BELOW and found.status == FIXED:
        own = {r.high for r in known if not r.low and _shared(have, r.high) >= at}
        if len(own) > 1:
            # Two ends of one line and no start: the versions of several products under one name.
            return Verdict(UNKNOWN, SEVERAL_PRODUCTS, stated=True)
    return found


def _listed(text: str, have: Point, ranges: Mapping[str, Sequence[str]]) -> int:
    """How near the listed versions are to *text*: all of it when one is the version itself.

    One that only names its line (``5.11`` for 5.11.21) is less near than a fix on that line.
    """
    listed = [r.bounds[0][1] for p, ts in ranges.items() for t in ts if (r := _range(p, t)) and r.bounds[0][0] == "="]
    own = [v for v in listed if have[: len(numbers(v))] == numbers(v)]
    if not own or any(compare_versions(text, v) == 0 for v in own):
        return len(have)
    return max(len(numbers(v)) for v in own) - 1


def _by_fixes(text: str, have: Point, known: list[str], *, named: bool, every_fix: bool) -> Verdict:
    if not known:
        return Verdict(UNKNOWN)
    if len(have) == 1 and all(on_a_build(f) for f in known):
        # ``22H2`` or ``133`` beside a fix numbered by a build: it does not show the build.
        return Verdict(UNKNOWN, INCOMPLETE)
    points = branch_points(known)
    depth = max((len(p) + 1 for p in points if p == have[: len(p)]), default=0)
    if depth and len(have) < depth:
        return Verdict(UNKNOWN, INCOMPLETE)
    # A version on none of the lines the fixes show is compared with no fix.
    own = [] if points and not depth else [f for f in known if numbers(f)[:depth] == have[:depth]]
    if own:
        if any(_other_scale(have, numbers(f)) for f in own):
            return Verdict(UNKNOWN, OTHER_SCALE)
        return _on_line(text, have, own, named=named, every_fix=every_fix, one=not depth)
    if depth > 1 and have[depth - 1] >= _BUILD_FROM:
        return Verdict(UNKNOWN, OTHER_BUILD)
    # 3.5.0 beside 3.4.2, 3.5.1.16 and 3.5.2 is older than the fixes it is nearest to.
    at = max(_shared(have, numbers(f)) for f in known)
    if all((compare_versions(text, f) or 0) < 0 for f in known if not at or _shared(have, numbers(f)) == at):
        return Verdict(UNKNOWN, OLDER_LINE)
    return Verdict(UNKNOWN, NO_LINE)


def _on_line(text: str, have: Point, own: list[str], *, named: bool, every_fix: bool, one: bool) -> Verdict:
    ordered = sorted(own, key=lambda f: parse_version(f) or ())
    above = [f for f in ordered if (compare_versions(text, f) or 0) < 0]
    fix = above[0] if above else ordered[-1]
    want = numbers(fix)
    at = _shared(have, want)
    # Fixes of one line say nothing of where the lines part: a version that differs before its last number may be on another.
    if one and at < min(len(have), len(want)) and at < max(_last(have), _last(want)):
        if not above:
            return Verdict(UNKNOWN, NO_LINE)
        if _side_by_side(have, want):
            return Verdict(UNKNOWN, OTHER_BUILD)
    if not above:
        return Verdict(FIXED, None, fix)
    if _leaves_out(have, want, named=named):
        return Verdict(UNKNOWN, INCOMPLETE, fix)
    if len(above) < len(own):
        passed = max((f for f in own if f not in above), key=lambda f: (_shared(have, numbers(f)), numbers(f)))
        # Between two fixes the nearer one is the one of its line: 8.7.1 is below 8.7.2, whatever 8.5.5 says.
        if at <= _shared(have, numbers(passed)):
            # Two builds of one line are two products (4.8.4813 and 4.8.9366); two patch numbers place it nowhere.
            if _two_builds(numbers(passed), want):
                return Verdict(UNKNOWN, SEVERAL_PRODUCTS, fix)
            if not every_fix:
                return Verdict(UNKNOWN, BETWEEN, fix)
    return Verdict(BELOW, None, above[-1] if every_fix else fix)


def names_release(ranges: Mapping[str, Sequence[str]]) -> bool:
    """Whether the *ranges* stated for one reference are all on one build: the reference is that release alone."""
    ends = [r.high for product, texts in ranges.items() for t in texts if (r := _range(product, t)) and r.end]
    builds = {end[: at + 1] for end in ends for at, n in enumerate(end) if _is_build(n, at)}
    first = {min((b for b in builds if end[: len(b)] == b), key=len, default=()) for end in ends}
    return len(first) == 1 and first != {()}


def other_scale(version: str | None, bound: str | None) -> bool:
    """Whether one is a release number and the other a build number: neither is below the other."""
    return _other_scale(numbers(read_version(version)[0]), numbers(str(bound or "")))


@lru_cache(maxsize=65536)
def on_a_build(version: str | None) -> bool:
    """Whether *version* holds a build number, a numbering of its product alone (10.0.26200.9911)."""
    return any(_is_build(n, at) for at, n in enumerate(numbers(read_version(version)[0])))


def says_revision(version: str | None) -> bool:
    """Whether *version* goes on after its build: 10.0.26200.9911 does, 10.0.26200, 22H2 and 1809 do not."""
    have = numbers(read_version(version)[0])
    return any(_is_build(n, at) for at, n in enumerate(have[:-1]))


@lru_cache(maxsize=65536)
def build_line(version: str | None) -> Point | None:
    """The numbers of *version* up to its build (``10.0.26200.10251`` is on 10.0.26200), ``None`` without a build."""
    have = numbers(read_version(version)[0])
    return next((have[: at + 1] for at, n in enumerate(have) if _is_build(n, at)), None)


def build_of(value: str | None) -> str | None:
    """The version *value* reports when it holds a build number (``Windows 11 10.0.26200.9911``), else ``None``."""
    text = read_version(value)[0]
    return text if on_a_build(text) else None


def moved_past(build: str | None, closed_on: Iterable[str | None]) -> bool:
    """Whether a device on *build* left every build its source closed the finding on (#6721).

    *closed_on* are the builds the closed findings name. Proven only by a finding closed on a lower revision of the
    same build, and by none closed on this one or a higher one: a source that stops reporting a device still on the
    build it was found on, or a device moved to another release, proves nothing.
    """
    line = build_line(build)
    same = [b for given in closed_on if (b := build_of(given)) and build_line(b) == line]
    return line is not None and bool(same) and all(compare_versions(str(build_of(build)), b) == 1 for b in same)


def release_lines(versions: Iterable[str]) -> dict[str, Point | str]:
    """The release line of each fixed *version* of one product (#3954).

    Its build when it holds one, else its first number; the first two when fixes that share the first differ on the
    second. A version that does not parse is a line of its own.
    """
    known = {v: numbers(read_version(v)[0]) if parse_version(v) is not None else () for v in versions}
    seconds: dict[Point, set[Point]] = {}
    for point in known.values():
        seconds.setdefault(point[:1], set()).add(point[1:2])
    return {
        v: (build_line(v) or point[: 2 if len(seconds[point[:1]]) > 1 else 1]) if point else v.strip().lower()
        for v, point in known.items()
    }


def system_line(version: str | None) -> Point | None:
    """The release line of an operating system's *version*: its build when it holds one, else its first number."""
    return build_line(version) or numbers(read_version(version)[0])[:1] or None


def on_another_release(version: str | None, release: str) -> bool:
    """Whether an operating system's *version* is a release number and says another one than *release* (#6694).

    A build, ``22H2`` or no version does not say the release it is of.
    """
    have, want = numbers(read_version(version)[0]), numbers(release)
    written = str(version or "").strip()
    if not have or not want or on_a_build(written) or re.match(r"\d+[a-z]", written, re.IGNORECASE):
        return False
    return have[0] != want[0] and not _other_scale(have, want)


def highest_per_system_line(fixes: Iterable[str]) -> list[str]:
    """The highest of *fixes* on each release line of one operating system, lowest line first (#6694).

    Several flaws leave several fixes of one line, all needed. A value that is no version is kept, last.
    """
    values = list(dict.fromkeys(fixes))
    best: dict[Point, str] = {}
    for value in values:
        if (line := system_line(value)) is not None and (
            line not in best or (compare_versions(read_version(value)[0], read_version(best[line])[0]) or 0) > 0
        ):
            best[line] = value
    return [best[line] for line in sorted(best)] + [v for v in values if system_line(v) is None]


def _on_no_build_of(have: Point, fixes: Iterable[str]) -> bool:
    """Whether *have* and every one of *fixes* hold a build, and none the same (6.2.9200 beside 6.3.9600)."""
    mine = build_line(".".join(map(str, have)))
    lines = [build_line(f) for f in fixes]
    return mine is not None and bool(lines) and None not in lines and mine not in lines


def on_another_build(version: str | None, release: str) -> bool:
    """Whether *version* is on another build than the one *release* names (10.0.19045.5371 and 10.0.17763.0)."""
    return _side_by_side(numbers(read_version(version)[0]), numbers(release))


def complete_first(versions: Iterable[str]) -> list[str]:
    """The *versions* one device reports, those behind a release name left out when another is written whole."""
    known = [(v, read_version(v)) for v in versions]
    read = [(v, named) for v, (text, named) in known if text]
    return [v for v, named in read if not named] or [v for v, _named in read]


def range_ends(ranges: Mapping[str, Sequence[str]]) -> list[str]:
    """The versions the *ranges* end before: each is the first one not affected, so a fix."""
    read = (bounds_of(text) for texts in ranges.values() for text in texts)
    return list(dict.fromkeys(v for bounds in read for op, v in bounds or () if op == "<" and not v.endswith("*")))


# --- The two places ---------------------------------------------------------------------------------------------------

#: The reasons for which the source places the version nowhere, so each place reads the fixes alone.
KEPT = frozenset({OLDER_LINE, BETWEEN_RANGES, OTHER_BUILD, BETWEEN})


def gate_reading(
    said: Verdict, version: str | None, fixes: Iterable[str], *, system: bool = False, release: bool = False
) -> str:
    """What the gate answers on *said*: the signal opens on a version older than every fixed line (:data:`KEPT`).

    *system*: the version is the one of the device's operating system, whose builds are releases side by side.
    *release*: the reference names one of them, so a device on another build does not run it. Without it the build may
    be a release its source stopped listing: unknown, as in the case.
    """
    text, known = read_version(version)[0], parts_of(fixes)
    have = numbers(text)
    if system and (said.reason in KEPT or not said.stated) and _on_no_build_of(have, known):
        return NOT_AFFECTED if release else UNKNOWN
    if said.reason not in KEPT:
        return said.status
    if said.reason == OLDER_LINE:
        return BELOW
    if not known:
        return UNKNOWN
    near = max(_shared(have, numbers(f)) for f in known)
    own = [f for f in known if _shared(have, numbers(f)) == near] if near >= 2 else []
    lower = [(compare_versions(text, f) or 0) < 0 for f in own or known]
    return BELOW if (any(lower) if own else all(lower)) else NOT_AFFECTED


def system_reading(said: Verdict, version: str | None) -> str:
    """What both places answer on the version of the device's own operating system.

    A release no fix or range speaks of may have its own fix or none: unknown. So may one that differs from the only
    fix by its first number, older or newer (26.5.2 and 27.2, 16 and 15).
    """
    if said.reason in KEPT:
        return UNKNOWN
    if said.status in {BELOW, FIXED} and not said.stated and said.fix:
        return said.status if _shared(numbers(read_version(version)[0]), numbers(said.fix)) else UNKNOWN
    return said.status


def case_reading(said: Verdict, version: str | None, fixes: Iterable[str], *, system: bool = False) -> str:
    """What the case answers on *said*: a version is compared with the fix of its major, or major.minor, number."""
    return _case_reading(said, version, fixes, system=system)[0]


def _case_reading(
    said: Verdict, version: str | None, fixes: Iterable[str], *, system: bool = False
) -> tuple[str, str | None]:
    text, known = read_version(version)[0], parts_of(fixes)
    have = numbers(text)
    if system and (said.reason in KEPT or not said.stated) and _on_no_build_of(have, known):
        return UNKNOWN, None
    if said.reason not in KEPT:
        return said.status, said.fix
    if not known:
        return UNKNOWN, None
    if len(known) > 1:
        major = [f for f in known if numbers(f)[:1] == have[:1]]
        known = major if len({numbers(f)[1:2] for f in major}) < 2 else [f for f in major if numbers(f)[:2] == have[:2]]
    if not known:
        return UNKNOWN, None
    fix = max(known, key=lambda f: parse_version(f) or ())
    return (BELOW if (compare_versions(text, fix) or 0) < 0 else FIXED), fix


#: The reasons that say no fix is known for the version's own release line.
_NO_FIX_FOR_IT = frozenset({NO_LINE, OLDER_LINE, BETWEEN_RANGES, OTHER_BUILD})


class CaseVerdict(NamedTuple):
    status: str
    fix: str | None
    #: Whether nothing is known because no fix names the release line of the version.
    no_line: bool


def case_verdict(
    version: str | None,
    fixes: Iterable[str],
    *,
    ranges: Mapping[str, Sequence[str]] | None = None,
    partial: bool = False,
    system: bool = False,
    own_os: bool = False,
    at_least: bool = False,
) -> CaseVerdict:
    """How *version* stands on the *fixes* of a case, those of all its flaws: every one of a line is needed.

    *ranges*, *partial*: as :func:`verdict`. *system*: as :func:`case_reading`. *own_os*: as :func:`system_reading`,
    when the fixes are release numbers: builds side by side are told apart by :func:`case_reading`.
    *at_least*: the one fix is the version an upgrade asks for, so any later version on its numbering meets it.
    """
    known = list(fixes)
    said = verdict(version, known, ranges=ranges, partial=partial, every_fix=True)
    if own_os and not any(on_a_build(f) for f in (*parts_of(known), *range_ends(ranges or {}))):
        status = system_reading(said, version)
        fix = said.fix if status != UNKNOWN or said.reason == INCOMPLETE else None
    else:
        status, fix = _case_reading(said, version, known, system=system)
    text = read_version(version)[0]
    asked = known[0] if at_least and len(known) == 1 and said.reason == NO_LINE else None
    if status == UNKNOWN and asked and (compare_versions(text, asked) or 0) > 0:
        return CaseVerdict(FIXED, asked, False)
    if status in {FIXED, NOT_AFFECTED} and fix is None:
        fix = _nearest_passed(text, parts_of(known))
    read = bool(text)
    no_line = said.reason in _NO_FIX_FOR_IT or said.status != UNKNOWN
    return CaseVerdict(status, fix, status == UNKNOWN and read and no_line)


def _nearest_passed(version: str, fixes: Iterable[str]) -> str | None:
    """The fix a version its ranges clear is at or above, the one it shares most numbers with."""
    have = numbers(version)
    passed = [f for f in fixes if (compare_versions(version, f) or 0) >= 0]
    return max(passed, key=lambda f: (_shared(have, numbers(f)), numbers(f)), default=None)


def fix_for_line(version: str | None, fixes: Iterable[str]) -> str | None:
    """The fix of *fixes* that applies to *version*, ``None`` when it is on a line no fix names (#3954)."""
    said = case_verdict(version, fixes)
    return said.fix if said.status != UNKNOWN else None
