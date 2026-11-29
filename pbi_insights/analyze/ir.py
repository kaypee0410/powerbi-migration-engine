"""Intermediate representation between DAX and SQL.

A translated measure is a small tree of these nodes. The important idea is `Agg`: an aggregate over
one table, carrying the CALCULATE filters that apply to it as a row-level predicate (`pred`). The
SQL generator renders it as SUM(CASE WHEN pred THEN x END), and uses `Agg.table` to work out the
grain each aggregate must be computed at (fact vs dimension), which is how fan-out is avoided.
"""
from __future__ import annotations

from dataclasses import dataclass, fields, replace


@dataclass(frozen=True)
class Col:
    table: str
    column: str


@dataclass(frozen=True)
class Lit:
    value: object


@dataclass(frozen=True)
class Null:
    pass


@dataclass(frozen=True)
class Star:
    pass


@dataclass(frozen=True)
class Ignore:
    """Filters a CALCULATE removes for its aggregates (ALL / REMOVEFILTERS / ALLEXCEPT / ALLSELECTED).

    The query generator computes such an aggregate in its own CTE: grouped by the visual's columns that are
    not covered, without the filters on covered columns (ALLSELECTED keeps the filters, it only drops the
    visual's own grouping), and joined back on the columns both share.
    """
    cols: tuple = ()             # ((table, column), ...): ALL(T[c]) / REMOVEFILTERS(T[c])
    tables: tuple = ()           # every column of these tables: ALL(T) covers T's expanded table
    keep: tuple = ()             # ((table, column), ...) that keep their filters (ALLEXCEPT)
    everything: bool = False     # ALL() / REMOVEFILTERS() with no argument
    selected: bool = False       # ALLSELECTED: only the visual's own grouping is removed

    def covers(self, table: str, column: str) -> bool:
        if (table, column) in self.keep:
            return False
        return self.everything or table in self.tables or (table, column) in self.cols

    def union(self, other: "Ignore") -> "Ignore | None":
        """Both sets removed (two modifiers, or nested CALCULATEs). None when ALLSELECTED meets ALL."""
        if self.selected != other.selected:
            return None
        keep = {k for k in self.keep if not other.covers(*k)} | {k for k in other.keep if not self.covers(*k)}
        return Ignore(tuple(sorted(set(self.cols) | set(other.cols))), tuple(sorted(set(self.tables) | set(other.tables))),
                      tuple(sorted(keep)), self.everything or other.everything, self.selected)

    def fields(self) -> str:
        """The covered columns in words: "Sales[Scenario]", "every column of Store (except Store[Region])"."""
        if self.everything:
            return "every column"
        out = ", ".join([f"{t}[{c}]" for t, c in self.cols] + [f"every column of {t}" for t in self.tables])
        if self.keep:
            out += " (except " + ", ".join(f"{t}[{c}]" for t, c in self.keep) + ")"
        return out

    def text(self) -> str:
        if self.everything:
            return "every filter" if not self.selected else "the visual's own grouping"
        return ("the visual's grouping on " if self.selected else "filters on ") + self.fields()


@dataclass(frozen=True)
class Agg:
    func: str                    # SUM AVG MIN MAX COUNT MEDIAN
    arg: object                  # row-level expression or Star()
    table: str                   # table whose rows are aggregated (the grain)
    distinct: bool = False
    pred: object = None          # row-level predicate from CALCULATE / FILTER
    ignore: Ignore | None = None  # filters removed by ALL / REMOVEFILTERS / ALLSELECTED around it


@dataclass(frozen=True)
class Bin:
    op: str                      # + - * / = <> < > <= >= AND OR
    left: object
    right: object


@dataclass(frozen=True)
class Un:
    op: str                      # NEG NOT
    x: object


@dataclass(frozen=True)
class Case:
    whens: tuple                 # ((condition, value), ...)
    default: object = None


@dataclass(frozen=True)
class Fn:
    name: str
    args: tuple


@dataclass(frozen=True)
class SafeDiv:
    num: object
    den: object
    alt: object = None


@dataclass(frozen=True)
class BlankArith:
    """DAX + / - where a blank operand counts as 0."""
    op: str
    left: object
    right: object


@dataclass(frozen=True)
class IsNull:
    x: object


@dataclass(frozen=True)
class InList:
    x: object
    values: tuple


@dataclass(frozen=True)
class Scalar:
    """Value computed on its own, ignoring the visual's filters (DAX ALL / FILTER(ALL(...)))."""
    expr: object
    table: str
    note: str = ""


@dataclass(frozen=True)
class OverValues:
    """An iterator over the values of one column, with a measure evaluated on each value (context transition):
    AVERAGEX(FILTER(ALL(T[Month]), T[Month] >= MAX(T[Month]) - 2 && ...), [COGS]) (a rolling average) or
    AVERAGEX(DATESYTD(Date[Date]), [SOH]) (a year-to-date average).

    `inner` is the measure on one value (its aggregates are grouped by `col`, without the filters in `drop`);
    `cond` picks the values of `col` per visual cell: `col` stands for the value, its aggregates (MAX(col) ...)
    are the cell's own values. AVERAGEX & co skip blank results, so only values with data count.
    """
    func: str                    # AVG SUM MIN MAX COUNT: how the per-value results combine; SET: `inner` over
                                 # the rows whose `col` is in range (time intelligence, not per value)
    inner: object
    col: Col
    cond: object
    drop: Ignore                 # filters each per-value evaluation replaces
    table: str                   # table of the aggregates in `inner`
    note: str = ""
    unsure: tuple = ()           # tables whose other columns' filters Power BI may keep or remove per value
    safe: tuple = ()             # ((table, column), ...) on those tables whose filters give the same result anyway
    shift: int | None = None     # SET only: DATEADD / SAMEPERIODLASTYEAR moves EACH of the cell's dates k months
    extra: tuple = ()            # more grouping columns besides `col` (SUMMARIZE(T, c1, c2) iterates (c1, c2))


@dataclass(frozen=True)
class OverRows:
    """A window over the visual's rows, when the rows are the values of `col`:
      RANK / DENSE_RANK   RANKX(ALLSELECTED(T[c]), [M], , DESC, DENSE): rank of the row's [M] (`order`)
      RUNNING_SUM         SUMX(TOPN(rank, ADDCOLUMNS(ALLSELECTED(T[c]), "X", [M]), [X]), [X]): the running total
                          of `summed` over the rows ordered by `order` (ties included)
      SUM                 SUMX(ADDCOLUMNS(ALLSELECTED(T[c]), "X", [M]), [X]): the total of `summed` over the rows
    Partitioned by the visual's other columns. `selected` = ALLSELECTED (the visual's rows); ALL also counts
    values a filter on T[c] removes, so a filter on it needs a review."""
    kind: str
    col: Col
    order: object = None
    desc: bool = True
    summed: object = None
    selected: bool = True
    note: str = ""
    # RUNNING_SUM from SUMX(TOPN(k, ..., [X], DESC, T[c], ASC), [X]): k = RANK / DENSE_RANK of the row, and the
    # tie-break makes TOPN keep exactly k rows: the running total at POSITION k of (order, tie) (a self-join)
    tie: Col | None = None
    tie_desc: bool = False
    k_dense: bool = False


@dataclass(frozen=True)
class Review:
    reason: str


IR_TYPES = (Col, Lit, Null, Star, Agg, Bin, Un, Case, Fn, SafeDiv, BlankArith, IsNull, InList, Scalar, OverValues,
            OverRows, Review)
BOOL_OPS = {"=", "<>", "<", ">", "<=", ">=", "AND", "OR"}


def children(node):
    if not isinstance(node, IR_TYPES):
        return
    for f in fields(node):
        v = getattr(node, f.name)
        if isinstance(v, IR_TYPES):
            yield v
        elif isinstance(v, tuple):
            for item in v:
                if isinstance(item, tuple):
                    for x in item:
                        if isinstance(x, IR_TYPES):
                            yield x
                elif isinstance(item, IR_TYPES):
                    yield item


def walk(node, into_scalar: bool = True):
    if not isinstance(node, IR_TYPES):
        return
    yield node
    if isinstance(node, Scalar) and not into_scalar:
        return
    if isinstance(node, OverValues) and not into_scalar:
        # only the cell-level values that pick the range (MAX(col) ...) belong to the visual's own groups
        yield from walk(node.cond, into_scalar)
        return
    for c in children(node):
        yield from walk(c, into_scalar)


def aggs_in(node, into_scalar: bool = False) -> list[Agg]:
    out = []
    for n in walk(node, into_scalar):
        if isinstance(n, Agg) and n not in out:
            out.append(n)
    return out


def map_aggs(node, fn):
    """Copy of `node` with every Agg replaced by fn(agg). Scalar values are left as they are."""
    if isinstance(node, Agg):
        return fn(node)
    if isinstance(node, (Scalar, OverValues)) or not isinstance(node, IR_TYPES):
        return node
    changes = {}
    for f in fields(node):
        v = getattr(node, f.name)
        if isinstance(v, IR_TYPES):
            nv = map_aggs(v, fn)
        elif isinstance(v, tuple):
            nv = tuple(tuple(map_aggs(x, fn) for x in item) if isinstance(item, tuple) else map_aggs(item, fn)
                       for item in v)
        else:
            continue
        if nv is not v:
            changes[f.name] = nv
    return replace(node, **changes) if changes else node


def cols_in(node) -> list[Col]:
    out = []
    for n in walk(node):
        if isinstance(n, Col) and n not in out:
            out.append(n)
    return out


def reviews_in(node) -> list[str]:
    return [n.reason for n in walk(node) if isinstance(n, Review)]


def has_agg(node) -> bool:
    return any(isinstance(n, Agg) for n in walk(node))


def is_boolean(node) -> bool:
    return (isinstance(node, Bin) and node.op in BOOL_OPS) or isinstance(node, (IsNull, InList)) \
        or (isinstance(node, Un) and node.op == "NOT") or (isinstance(node, Lit) and isinstance(node.value, bool)) \
        or (isinstance(node, Fn) and node.name.startswith("LIKE_"))


def as_value(node, dialect: str):
    """A TRUE/FALSE calculated column as a value: T-SQL cannot SELECT a bare comparison, so use 1/0."""
    if dialect == "tsql" and is_boolean(node):
        return Case(((node, Lit(1)), (Un("NOT", node), Lit(0))), None)
    return node


def and_(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return Bin("AND", a, b)


def conjuncts(pred) -> list:
    if pred is None:
        return []
    if isinstance(pred, Bin) and pred.op == "AND":
        return conjuncts(pred.left) + conjuncts(pred.right)
    return [pred]


def override(existing, new, keep=()):
    """CALCULATE semantics: a new filter replaces existing filters on the same columns. Conjuncts in `keep`
    (from FILTER(T, ...), a filter on every column of T) are never replaced by a filter on some columns."""
    if new is None:
        return existing
    new_cols = set(cols_in(new))
    kept = [c for c in conjuncts(existing) if c in keep or not set(cols_in(c)) <= new_cols]
    out = None
    for c in kept:
        out = and_(out, c)
    return and_(out, new)
