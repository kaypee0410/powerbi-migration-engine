"""DAX -> IR translator (rule-based).

Covers the patterns most report measures use: aggregations, CALCULATE with boolean / FILTER filters,
DIVIDE and arithmetic with DAX BLANK rules, IF / SWITCH, iterators over a table (SUMX ...),
SELECTEDVALUE / HASONEVALUE, FILTER(ALL(T), ...) as a filter-independent value, and the common scalar
text / date / math functions. Anything else becomes a `Review` node with a reason, so the workbook
can flag it instead of guessing.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace

from .dax_parser import DaxSyntaxError, functions_used, parse_dax
from .ir import (Agg, BlankArith, Bin, Case, Col, Fn, Ignore, InList, IsNull, Lit, Null, OverRows, OverValues, Review,
                 SafeDiv, Scalar, Star, Un, aggs_in, and_, cols_in, conjuncts, has_agg, is_boolean, map_aggs, override,
                 reviews_in, walk)

AGG = {"SUM": "SUM", "AVERAGE": "AVG", "MIN": "MIN", "MAX": "MAX", "COUNT": "COUNT", "COUNTA": "COUNT",
       "MEDIAN": "MEDIAN"}
ITER = {"SUMX": "SUM", "AVERAGEX": "AVG", "MINX": "MIN", "MAXX": "MAX", "COUNTX": "COUNT", "COUNTAX": "COUNT",
        "MEDIANX": "MEDIAN"}
TIME_INTEL = {"DATEADD", "SAMEPERIODLASTYEAR", "PARALLELPERIOD", "DATESYTD", "DATESQTD", "DATESMTD",
              "DATESBETWEEN", "DATESINPERIOD", "TOTALYTD", "TOTALQTD", "TOTALMTD", "PREVIOUSDAY", "PREVIOUSMONTH",
              "PREVIOUSQUARTER", "PREVIOUSYEAR", "NEXTDAY", "NEXTMONTH", "NEXTQUARTER", "NEXTYEAR", "STARTOFMONTH",
              "STARTOFQUARTER", "STARTOFYEAR", "ENDOFMONTH", "ENDOFQUARTER", "ENDOFYEAR", "FIRSTDATE", "LASTDATE",
              "OPENINGBALANCEMONTH", "OPENINGBALANCEQUARTER", "OPENINGBALANCEYEAR", "CLOSINGBALANCEMONTH",
              "CLOSINGBALANCEQUARTER", "CLOSINGBALANCEYEAR"}
FILTER_MODIFIERS = {"ALL", "ALLEXCEPT", "ALLSELECTED", "ALLNOBLANKROW", "REMOVEFILTERS", "ALLCROSSFILTERED"}
RELATIONSHIP_FNS = {"USERELATIONSHIP", "CROSSFILTER", "TREATAS"}
SIMPLE_SCALAR = {"ABS": "ABS", "SQRT": "SQRT", "EXP": "EXP", "LN": "LN", "LOG10": "LOG10", "SIGN": "SIGN",
                 "INT": "FLOOR", "YEAR": "YEAR", "MONTH": "MONTH", "DAY": "DAY", "QUARTER": "QUARTER",
                 "HOUR": "HOUR", "MINUTE": "MINUTE", "SECOND": "SECOND", "UPPER": "UPPER", "LOWER": "LOWER",
                 "TRIM": "TRIM", "LEN": "LENGTH", "VALUE": "TONUMBER", "WEEKDAY": "WEEKDAY", "WEEKNUM": "WEEKNUM",
                 "EOMONTH": "EOMONTH", "EDATE": "EDATE"}
CMP_OPS = {"=", "==", "<>", "<", ">", "<=", ">="}
# functions that return a table: a VAR holding one keeps its DAX, expanded where a table is expected
TABLE_FNS = {"FILTER", "ALL", "ALLSELECTED", "ALLEXCEPT", "ALLNOBLANKROW", "VALUES", "DISTINCT", "CALCULATETABLE",
             "SUMMARIZE", "SUMMARIZECOLUMNS", "ADDCOLUMNS", "SELECTCOLUMNS", "TOPN", "DATATABLE", "UNION", "EXCEPT",
             "INTERSECT", "CROSSJOIN", "GENERATE", "GENERATESERIES", "CALENDAR", "CALENDARAUTO", "TREATAS",
             "DATESYTD", "DATESQTD", "DATESMTD", "DATESBETWEEN", "DATESINPERIOD", "DATEADD", "SAMEPERIODLASTYEAR",
             "PARALLELPERIOD", "PREVIOUSDAY", "PREVIOUSMONTH", "PREVIOUSQUARTER", "PREVIOUSYEAR", "NEXTDAY",
             "NEXTMONTH", "NEXTQUARTER", "NEXTYEAR"}
PERIOD_TO_DATE = {"DATESYTD": "year", "DATESQTD": "quarter", "DATESMTD": "month"}


@dataclass(frozen=True)
class TableVar:
    """VAR t = <table expression>: kept as DAX (expanded where a table is expected), with the row depth at
    which it was defined."""
    ast: tuple
    depth: int
    filters: str = ""            # repr of (pred, table_preds) where it was defined
DATE_TOKENS = [("yyyy", "%Y"), ("yy", "%y"), ("mmmm", "%B"), ("MMMM", "%B"), ("mmm", "%b"), ("MMM", "%b"),
               ("dddd", "%A"), ("ddd", "%a"), ("mm", "%m"), ("MM", "%m"), ("dd", "%d"), ("hh", "%H"),
               ("HH", "%H"), ("nn", "%M"), ("ss", "%S"), ("m", "%m"), ("M", "%m"), ("d", "%d")]


# ----------------------------------------------------------------------------------------- model index
class ModelIndex:
    """Case-insensitive lookups over a normalized model (DAX names are case-insensitive)."""

    def __init__(self, model: dict):
        self.model = model
        self.tables = {t["name"]: t for t in model.get("tables", [])}
        self._tables_ci = {n.lower(): n for n in self.tables}
        self.columns = {(c["table"], c["column"]): c for c in model.get("columns", [])}
        self._cols_ci = {(t.lower(), c.lower()): (t, c) for (t, c) in self.columns}
        self.measures = {m["name"]: m for m in model.get("measures", [])}
        self._meas_ci = {n.lower(): n for n in self.measures}

    def table(self, name: str | None) -> str | None:
        return self._tables_ci.get((name or "").lower())

    def column(self, table: str | None, column: str | None) -> tuple[str, str] | None:
        return self._cols_ci.get(((table or "").lower(), (column or "").lower()))

    def measure(self, name: str | None) -> str | None:
        return self._meas_ci.get((name or "").lower())

    def measure_in(self, node) -> str | None:
        """The measure a reference node names: [M], or 'T'[M] when T has no column M and M lives in T
        (DAX allows qualifying a measure with its home table, which looks like a column reference)."""
        if not isinstance(node, tuple) or not node:
            return None
        if node[0] == "ref":
            return self.measure(node[1])
        if node[0] == "col" and not self.column(node[1], node[2]):
            name = self.measure(node[2])
            if name and (self.table(node[1]) or "").lower() == (self.measures[name].get("table") or "").lower():
                return name
        return None

    def is_calculated(self, table: str, column: str) -> bool:
        c = self.columns.get((table, column))
        return bool(c and c.get("dax"))


@dataclass
class Translation:
    ir: object = None
    status: str = "Translated"
    notes: list = field(default_factory=list)
    reviews: list = field(default_factory=list)
    patterns: list = field(default_factory=list)
    measure_refs: list = field(default_factory=list)
    column_refs: list = field(default_factory=list)
    functions: list = field(default_factory=list)
    error: str | None = None
    explanation: str = ""
    is_alias: bool = False


@dataclass
class _Ctx:
    host: str
    mode: str = "measure"            # "measure" or "row"
    pred: object = None
    row_tables: tuple = ()
    vars: tuple = ()                 # ((name, ir, row depth where it was defined), ...)
    any_table: bool = False          # predicate context: any column may be referenced row by row
    inline_calc: bool = False        # views: expand calculated columns into their SQL
    calc_col: bool = False           # inside a calculated column: row context, no filter context
    table_preds: tuple = ()          # ((conjunct of pred, T), ...) from FILTER(T, ...): a filter on every column
                                     # of T, so removing or replacing one column of T does not drop it

    def var(self, name: str):
        """(ir, row depth at definition) of a variable, or None."""
        for n, v, depth in reversed(self.vars):
            if n.lower() == name.lower():
                return v, depth
        return None


class _Acc:
    def __init__(self):
        self.notes, self.reviews, self.patterns = [], [], []
        self.measure_refs, self.column_refs = [], []

    def add(self, bucket: list, item):
        if item not in bucket:
            bucket.append(item)


# ----------------------------------------------------------------------------------------- translator
class Translator:
    def __init__(self, idx: ModelIndex, graph=None):
        self.idx = idx
        self.graph = graph
        self._ast_cache: dict = {}
        self._measure_cache: dict = {}
        self._ir_cache: dict = {}
        self._stack: list = []
        self.acc = _Acc()

    # ---- public ---------------------------------------------------------------------------------
    def measure(self, name: str) -> Translation:
        canon = self.idx.measure(name) or name
        if canon in self._measure_cache:
            return self._measure_cache[canon]
        m = self.idx.measures.get(canon)
        if not m:
            return Translation(status="Not found", error=f"Measure {name} not found")
        res = self._run(m["dax"], _Ctx(host=m["table"]), self_name=canon)
        self._measure_cache[canon] = res
        return res

    def calc_column(self, table: str, column: str, inline_calc: bool = False) -> Translation:
        c = self.idx.columns.get((table, column))
        if not c or not c.get("dax"):
            return Translation(status="Not calculated")
        return self._run(c["dax"], _Ctx(host=table, mode="row", row_tables=(table,), inline_calc=inline_calc,
                                        calc_col=True),
                         self_name=f"{table}[{column}]")

    def expression(self, dax: str, host: str, mode: str = "measure") -> Translation:
        return self._run(dax, _Ctx(host=host, mode=mode, row_tables=(host,) if mode == "row" else ()))

    # ---- machinery ---------------------------------------------------------------------------------
    def _parse(self, dax: str):
        if dax not in self._ast_cache:
            self._ast_cache[dax] = parse_dax(dax)
        return self._ast_cache[dax]

    def _run(self, dax: str, ctx: _Ctx, self_name: str | None = None) -> Translation:
        res = Translation()
        try:
            ast = self._parse(dax)
        except DaxSyntaxError as ex:
            res.status, res.error = "Parse error", str(ex)
            res.reviews.append(f"DAX could not be parsed: {ex}")
            return res
        outer_acc, self.acc = self.acc, _Acc()
        if self_name:
            self._stack.append(self_name)
        try:
            res.ir = self.tr(ast, ctx)
            if ctx.calc_col:
                res.ir = map_aggs(res.ir, self.whole_table)
        except RecursionError:
            res.ir = Review("expression too deeply nested")
        finally:
            if self_name:
                self._stack.pop()
            acc, self.acc = self.acc, outer_acc
        res.notes, res.patterns = acc.notes, acc.patterns
        res.reviews = acc.reviews + [r for r in reviews_in(res.ir) if r not in acc.reviews]
        res.measure_refs, res.column_refs = acc.measure_refs, acc.column_refs
        res.functions = sorted(functions_used(ast))
        res.explanation = explain(ast)
        if self.idx.measure_in(ast):
            res.is_alias = True
            res.patterns.insert(0, "Alias")
        res.status = "Needs review" if res.reviews else ("Translated with notes" if res.notes else "Translated")
        return res

    def note(self, text: str):
        self.acc.add(self.acc.notes, text)

    def pattern(self, text: str):
        self.acc.add(self.acc.patterns, text)

    def review(self, reason: str) -> Review:
        self.acc.add(self.acc.reviews, reason)
        return Review(reason)

    def whole_table(self, a: Agg):
        """An aggregate in a calculated column: DAX computes it at refresh with no filters, so it is the
        same whole-table value on every row: a subquery over the table, never an aggregate in the view."""
        others = sorted({c.table for c in cols_in(a)} - {a.table})
        if others:
            return self.review(f"aggregation over {a.table} in a calculated column uses columns of "
                               f"{', '.join(others)} (the current row, or RELATED): needs a correlated subquery "
                               f"or a join")
        if (self.idx.tables.get(a.table) or {}).get("calculated"):
            return self.review(f"aggregation over the DAX calculated table {a.table}, which has no generated view")
        self.pattern("Whole-table aggregate (calculated column)")
        note = (f"In a calculated column, an aggregation over {a.table} is computed once over the whole table "
                f"(no filters), so every row gets the same value; the SQL uses a subquery over {a.table}.")
        self.note(note)
        if a.func == "COUNT":
            # DAX counts over no rows are BLANK, SQL COUNT is 0
            return Scalar(Case(((Bin("=", a, Lit(0)), Null()),), a), a.table, note)
        return Scalar(a, a.table, note)

    def row_pred(self, pred):
        """A row-level filter must not contain an aggregate: SUM(CASE WHEN x >= MAX(y) ...) is invalid SQL.

        In DAX, an aggregate inside a FILTER/CALCULATE condition (SELECTEDVALUE(T[c]), MAX(T[c]) ...) ignores
        the row context and is evaluated once over the visual cell's filters. That needs a per-cell subquery
        the generator does not build, so flag it. Values computed on their own (Scalar) are fine.
        """
        if pred is not None and not isinstance(pred, Review) and aggs_in(pred):
            return self.review("aggregation inside a filter condition (SELECTEDVALUE, MAX, a variable holding one, "
                               "CALCULATE ...): DAX does not evaluate it row by row; needs a per-cell subquery or "
                               "a parameter")
        return pred

    # ---- node dispatch -----------------------------------------------------------------------------
    def tr(self, n, ctx: _Ctx):
        k = n[0]
        if k == "num":
            return Lit(n[1])
        if k in ("str", "bool"):
            return Lit(n[1])
        if k == "empty":
            return Null()
        if k == "col":
            m = self.idx.measure_in(n)
            if m:
                return self.measure_ref(m, ctx)
            return self.column_ref(n[1], n[2], ctx)
        if k == "ref":
            m = self.idx.measure(n[1])
            if m:
                return self.measure_ref(m, ctx)
            return self.column_ref(ctx.host, n[1], ctx)
        if k == "name":
            entry = ctx.var(n[1])
            if entry is not None:
                v, depth = entry
                if isinstance(v, TableVar):
                    return self.review(f"variable {n[1]} holds a table and is used where a value is expected")
                if len(ctx.row_tables) > depth and _row_values(v):
                    # VAR x = T[c] RETURN ... FILTER(T, T[c] <= x): x is the OUTER row's value (the EARLIER
                    # pattern). In SQL it would look like the iterated column and the filter would become
                    # T.c <= T.c, so flag it instead.
                    return self.review(f"variable {n[1]} holds a value of the outer row and is used inside an "
                                       f"iteration (EARLIER pattern: running total, rank ...): needs a "
                                       f"correlated subquery or a window function")
                return v
            if self.idx.table(n[1]):
                return self.review(f"table {n[1]} used where a value is expected")
            return self.review(f"unknown name {n[1]}")
        if k == "table":
            return self.review(f"table '{n[1]}' used where a value is expected")
        if k == "var":
            c = ctx
            for name, e in n[1]:
                value = (TableVar(e, len(c.row_tables), repr((c.pred, c.table_preds))) if _is_table_expr(e)
                         else self.tr(e, c))
                c = replace(c, vars=c.vars + ((name, value, len(c.row_tables)),))
            return self.tr(n[2], c)
        if k == "neg":
            x = self.tr(n[1], ctx)
            return Lit(-x.value) if isinstance(x, Lit) and isinstance(x.value, (int, float)) else Un("NEG", x)
        if k == "not":
            return self.negate(self.cond(n[1], ctx))
        if k == "in":
            return self.in_list(n[1], n[2], ctx)
        if k == "bin":
            return self.binary(n[1], n[2], n[3], ctx)
        if k == "func":
            return self.func(n[1], n[2], ctx)
        return self.review(f"unsupported construct {k}")

    # ---- references ----------------------------------------------------------------------------------
    def column_ref(self, table, column, ctx: _Ctx):
        res = self.idx.column(table, column)
        if not res:
            return self.review(f"unknown column {table}[{column}]")
        t, c = res
        self.acc.add(self.acc.column_refs, f"{t}[{c}]")
        if ctx.mode == "row" or ctx.any_table or t in ctx.row_tables:
            if ctx.inline_calc and self.idx.is_calculated(t, c):
                key = f"{t}[{c}]"
                if key in self._stack:
                    return self.review(f"circular calculated column {key}")
                self._stack.append(key)
                try:
                    return self.tr(self._parse(self.idx.columns[(t, c)]["dax"]), replace(ctx, host=t))
                finally:
                    self._stack.pop()
            return Col(t, c)
        return self.review(f"column {t}[{c}] used outside an aggregation (needs row context)")

    def measure_ref(self, name: str, ctx: _Ctx):
        self.acc.add(self.acc.measure_refs, name)
        if ctx.mode == "row":
            return self.review(f"measure [{name}] evaluated per row (context transition): needs a grouped subquery")
        if name in self._stack:
            return self.review(f"circular reference to [{name}]")
        key = (name, repr(ctx.pred), repr(ctx.table_preds))
        if key in self._ir_cache:
            ir, notes, patterns = self._ir_cache[key]
            for x in notes:
                self.note(x)
            for x in patterns:
                self.pattern(x)
            return ir
        m = self.idx.measures[name]
        n0, p0 = len(self.acc.notes), len(self.acc.patterns)
        self._stack.append(name)
        try:
            ir = self.tr(self._parse(m["dax"]), _Ctx(host=m["table"], pred=ctx.pred, table_preds=ctx.table_preds))
        except DaxSyntaxError as ex:
            ir = self.review(f"measure [{name}] could not be parsed: {ex}")
        finally:
            self._stack.pop()
        self._ir_cache[key] = (ir, self.acc.notes[n0:], self.acc.patterns[p0:])
        return ir

    def column_arg(self, n, ctx: _Ctx):
        """Argument that must be a column (SUM(T[c]), DISTINCTCOUNT([c]))."""
        if n[0] == "col":
            res = self.idx.column(n[1], n[2])
        elif n[0] == "ref" and not self.idx.measure(n[1]):
            res = self.idx.column(ctx.host, n[1])
        else:
            return None
        if res:
            self.acc.add(self.acc.column_refs, f"{res[0]}[{res[1]}]")
        return res

    def table_arg(self, n) -> str | None:
        if n[0] in ("table", "name"):
            return self.idx.table(n[1])
        return None

    # ---- operators ---------------------------------------------------------------------------------
    def cond(self, n, ctx: _Ctx):
        ir = self.tr(n, ctx)
        if is_boolean(ir) or isinstance(ir, Review):
            return ir
        return Bin("<>", Fn("COALESCE", (ir, Lit(0))), Lit(0))

    def binary(self, op, l, r, ctx: _Ctx):
        if op in ("&&", "||"):
            return Bin("AND" if op == "&&" else "OR", self.cond(l, ctx), self.cond(r, ctx))
        L, R = self.tr(l, ctx), self.tr(r, ctx)
        if op in ("+", "-"):
            return self.arith(op, L, R)
        if op == "*":
            return Bin("*", L, R)
        if op == "/":
            self.note("'/' in DAX returns Infinity/NaN on division by zero; the SQL returns NULL (NULLIF).")
            return SafeDiv(L, R)
        if op == "^":
            return Fn("POWER", (L, R))
        if op == "&":
            return self.concat(L, R)
        if op in CMP_OPS:
            return self.compare(op, L, R)
        return self.review(f"operator {op}")

    @staticmethod
    def concat(L, R):
        parts = []
        for x in (L, R):
            parts.extend(x.args if isinstance(x, Fn) and x.name == "CONCAT" else (x,))
        return Fn("CONCAT", tuple(parts))

    def arith(self, op, L, R):
        if isinstance(L, Agg) and isinstance(R, Agg) and L.func == R.func == "SUM" and L.table == R.table \
                and L.pred == R.pred and L.ignore == R.ignore and not L.distinct and not R.distinct:
            # rows where both are blank add nothing (DAX: BLANK + BLANK = BLANK, so a group of such rows is blank)
            both_blank = Bin("AND", IsNull(L.arg), IsNull(R.arg)) if not isinstance(L.arg, Lit) \
                and not isinstance(R.arg, Lit) else None
            arg = Bin(op, _coalesce0(L.arg), _coalesce0(R.arg))
            if both_blank is not None:
                arg = Case(((both_blank, Null()),), arg)
            return Agg("SUM", arg, L.table, False, L.pred, L.ignore)
        if isinstance(L, Lit) and isinstance(R, Lit) and all(isinstance(x.value, (int, float)) for x in (L, R)):
            return Lit(L.value + R.value if op == "+" else L.value - R.value)
        if has_agg(L) or has_agg(R):
            self.note("Blank + / - blank gives 0 in the SQL where DAX gives BLANK (only matters when a row has no data on either side).")
        return BlankArith(op, L, R)

    def blank_as(self, x):
        """What a BLANK means when compared with x: Lit(0) for numbers, Lit("") for text, "date", or None."""
        if isinstance(x, Agg):
            if x.func in ("SUM", "AVG", "COUNT"):
                return Lit(0)
            x = x.arg
        if isinstance(x, Col):
            dt = (self.idx.columns.get((x.table, x.column)) or {}).get("data_type")
            if dt in ("Whole number", "Decimal number", "Fixed decimal"):
                return Lit(0)
            if dt == "Text":
                return Lit("")
            if dt == "Date/time":
                return "date"
        return None

    def compare_blank(self, op, x):
        """x op BLANK(): DAX treats BLANK as 0 / "" in comparisons (only == is strict)."""
        if isinstance(x, Null):
            return Lit(op in ("=", "==", "<=", ">="))
        if op == "==":
            return IsNull(x)
        sub = self.blank_as(x)
        if isinstance(sub, Lit):
            return self.compare(op, x, sub)
        if sub == "date" and op in ("=", "<>"):
            self.note("A blank date equals 1899-12-30 in DAX; the SQL only treats NULL as blank.")
            return IsNull(x) if op == "=" else Un("NOT", IsNull(x))
        return self.review(f"comparison with BLANK() ({op}) on a value of unknown type: "
                           f"DAX treats BLANK as 0 or an empty text")

    def negate(self, c):
        """NOT that keeps DAX's BLANK rules: NOT(Amount > 6) is TRUE for a blank Amount (BLANK > 6 is FALSE),
        while SQL's NOT (NULL > 6) is NULL and drops the row."""
        if isinstance(c, Bin) and c.op in ("AND", "OR"):
            return Bin("OR" if c.op == "AND" else "AND", self.negate(c.left), self.negate(c.right))
        if isinstance(c, IsNull):
            return Un("NOT", c)
        col = None
        if isinstance(c, Bin) and c.op in _CMP:
            col = next((x for x in (c.left, c.right) if isinstance(x, Col)), None)
            other = c.right if col is c.left else c.left
            if not (isinstance(other, Lit) or _is_date_value(other)):
                col = None
        elif isinstance(c, InList) and isinstance(c.x, Col):
            col = c.x
        return Bin("OR", Un("NOT", c), IsNull(col)) if col is not None else Un("NOT", c)

    def compare(self, op, L, R):
        if isinstance(L, Null) or isinstance(R, Null):
            flipped = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}
            return self.compare_blank(op, L) if isinstance(R, Null) else self.compare_blank(flipped.get(op, op), R)
        sql_op = "=" if op in ("=", "==") else op
        if op != "==":
            if has_agg(L) and isinstance(R, Lit) and not isinstance(L, Lit):
                L = Fn("COALESCE", (L, Lit(0 if isinstance(R.value, (int, float)) else "")))
            elif has_agg(R) and isinstance(L, Lit):
                R = Fn("COALESCE", (R, Lit(0 if isinstance(L.value, (int, float)) else "")))
            else:
                blank = _blank_matches(sql_op, L, R)
                if blank is not None:
                    # DAX compares BLANK as 0 / "": Discount = 0, Qty < 5 and Region <> "East" all keep blank rows
                    return Bin("OR", Bin(sql_op, L, R), IsNull(blank))
        return Bin(sql_op, L, R)

    def in_list(self, x, values, ctx: _Ctx):
        X = self.tr(x, ctx)
        if values[0] != "tablector":
            return self.review("IN against a table expression")
        items = []
        for v in values[1]:
            if v[0] == "tuple":
                return self.review("multi-column IN")
            items.append(self.tr(v, ctx))
        return InList(X, tuple(items))

    # ---- functions ---------------------------------------------------------------------------------
    def func(self, name: str, args: list, ctx: _Ctx):
        a = args
        if name in AGG:
            if name in ("MIN", "MAX") and len(a) == 2:
                return Fn("LEAST" if name == "MIN" else "GREATEST", (self.tr(a[0], ctx), self.tr(a[1], ctx)))
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review(f"{name} over an expression (use {name}X)")
            return Agg(AGG[name], Col(*col), col[0], False, ctx.pred)
        if name in ("DISTINCTCOUNT", "DISTINCTCOUNTNOBLANK", "APPROXIMATEDISTINCTCOUNT"):
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review(f"{name} over an expression")
            self.pattern("Distinct count")
            if name == "DISTINCTCOUNT":
                self.note("DISTINCTCOUNT counts BLANK as a value; COUNT(DISTINCT) ignores NULL.")
            return Agg("COUNT", Col(*col), col[0], True, ctx.pred)
        if name == "COUNTBLANK":
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review("COUNTBLANK over an expression")
            return Agg("SUM", Case(((IsNull(Col(*col)), Lit(1)),), Lit(0)), col[0], False, ctx.pred)
        if name == "COUNTROWS":
            return self.countrows(a[0] if a else ("empty",), ctx)
        if name == "RANKX":
            return self.rankx(a, ctx)
        if name in ITER:
            return self.iterator(name, a, ctx)
        if name == "CALCULATE":
            return self.calculate(a, ctx)
        if name == "DIVIDE":
            num, den = self.tr(a[0], ctx), self.tr(a[1], ctx)
            alt = self.tr(a[2], ctx) if len(a) > 2 and a[2][0] != "empty" else None
            self.pattern("Ratio")
            return SafeDiv(num, den, alt)
        if name == "IF":
            c = self.cond(a[0], ctx)
            then = self.tr(a[1], ctx) if len(a) > 1 else Null()
            other = self.tr(a[2], ctx) if len(a) > 2 else Null()
            simple = _guarded_division(c, then, other)
            if simple is not None:
                self.pattern("Ratio")
                return simple
            self.pattern("Conditional")
            return Case(((c, then),), other)
        if name == "SWITCH":
            return self.switch(a, ctx)
        if name in ("AND", "OR"):
            return Bin(name, self.cond(a[0], ctx), self.cond(a[1], ctx))
        if name == "NOT":
            return self.negate(self.cond(a[0], ctx))
        if name == "ISBLANK":
            return IsNull(self.tr(a[0], ctx))
        if name == "BLANK":
            return Null()
        if name in ("TRUE", "FALSE"):
            return Lit(name == "TRUE")
        if name == "COALESCE":
            return Fn("COALESCE", tuple(self.tr(x, ctx) for x in a))
        if name == "IFERROR":
            self.note("IFERROR dropped: SQL has no error trap; divisions are already NULL-safe.")
            return self.tr(a[0], ctx)
        if name == "SELECTEDVALUE":
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review("SELECTEDVALUE over an expression")
            alt = self.tr(a[1], ctx) if len(a) > 1 else Null()
            self.note("SELECTEDVALUE becomes 'the single value in each row of the visual' (COUNT DISTINCT = 1).")
            self.note("SELECTEDVALUE / HASONEVALUE count BLANK as a value; COUNT(DISTINCT) ignores NULL.")
            return Case(((Bin("=", Agg("COUNT", Col(*col), col[0], True, ctx.pred), Lit(1)),
                          Agg("MAX", Col(*col), col[0], False, ctx.pred)),), alt)
        if name == "HASONEVALUE":
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review("HASONEVALUE over an expression")
            self.note("SELECTEDVALUE / HASONEVALUE count BLANK as a value; COUNT(DISTINCT) ignores NULL.")
            return Bin("=", Agg("COUNT", Col(*col), col[0], True, ctx.pred), Lit(1))
        if name == "RELATED":
            col = self.column_arg(a[0], ctx) if a else None
            if not col:
                return self.review("RELATED over an expression")
            self.pattern("Uses RELATED (join)")
            if len(ctx.row_tables) > 1 and col[0] == ctx.row_tables[-1]:
                # FILTER(Store, Store[Region] = RELATED(Store[Region])): RELATED cannot start from the row of
                # the table being iterated, so it reads the OUTER row (EARLIER pattern)
                return self.review(f"RELATED({col[0]}[{col[1]}]) inside an iteration over {col[0]} reads the outer "
                                   f"row (EARLIER pattern): needs a correlated subquery")
            return Col(*col) if ctx.mode == "row" or ctx.row_tables else self.review("RELATED outside row context")
        if name == "FORMAT":
            return self.format_(a, ctx)
        if name in ("CONCATENATE",):
            return self.concat(self.tr(a[0], ctx), self.tr(a[1], ctx))
        if name == "LEFT" or name == "RIGHT":
            n = self.tr(a[1], ctx) if len(a) > 1 else Lit(1)
            return Fn(name, (self.tr(a[0], ctx), n))
        if name == "MID":
            return Fn("SUBSTRING", tuple(self.tr(x, ctx) for x in a[:3]))
        if name == "SUBSTITUTE":
            return Fn("REPLACE", tuple(self.tr(x, ctx) for x in a[:3]))
        if name in ("ROUND", "ROUNDUP", "ROUNDDOWN", "MROUND"):
            digits = self.tr(a[1], ctx) if len(a) > 1 else Lit(0)
            if name != "ROUND":
                self.note(f"{name} approximated with ROUND.")
            return Fn("ROUND", (self.tr(a[0], ctx), digits))
        if name in ("CEILING", "FLOOR", "ISO.CEILING"):
            if len(a) > 1:
                self.note(f"{name} significance argument ignored (rounds to whole numbers).")
            return Fn("CEIL" if "CEILING" in name else "FLOOR", (self.tr(a[0], ctx),))
        if name in ("MOD", "POWER"):
            return Fn(name, (self.tr(a[0], ctx), self.tr(a[1], ctx)))
        if name == "TRUNC":
            return Fn("FLOOR", (self.tr(a[0], ctx),))
        if name == "DATE":
            return Fn("DATE", tuple(self.tr(x, ctx) for x in a[:3]))
        if name == "TODAY":
            return Fn("CURRENT_DATE", ())
        if name in ("NOW", "UTCNOW"):
            return Fn("CURRENT_TIMESTAMP", ())
        if name == "DATEDIFF":
            unit = a[2][1] if len(a) > 2 and a[2][0] in ("name", "str") else "DAY"
            return Fn("DATEDIFF", (Lit(str(unit).upper()), self.tr(a[0], ctx), self.tr(a[1], ctx)))
        if name in SIMPLE_SCALAR:
            if name in ("WEEKDAY", "WEEKNUM"):
                self.note(f"{name} has dialect-specific SQL: check the generated function.")
            return Fn(SIMPLE_SCALAR[name], tuple(self.tr(x, ctx) for x in a))
        if name == "CONTAINSSTRING" and len(a) == 2:
            return Fn("LIKE_CONTAINS", (self.tr(a[0], ctx), self.tr(a[1], ctx)))
        if name in ("TOTALYTD", "TOTALQTD", "TOTALMTD"):
            if len(a) != 2:
                return self.review(f"{name} with a filter or year-end argument: check by hand")
            return self.calculate([a[0], ("func", "DATES" + name[5:], [a[1]])], ctx)
        if name in TIME_INTEL:
            self.pattern("Time intelligence")
            return self.review(f"time intelligence ({name}) used as a value: check by hand")
        if name in FILTER_MODIFIERS:
            return self.review(f"{name} used as a value")
        return self.review(f"{name} is not translated automatically")

    def switch(self, a, ctx: _Ctx):
        self.pattern("Conditional")
        if not a:
            return Null()
        first, rest = a[0], a[1:]
        default = self.tr(rest[-1], ctx) if len(rest) % 2 == 1 else Null()
        pairs = rest[:-1] if len(rest) % 2 == 1 else rest
        whens = []
        if first[0] == "bool" and first[1] is True or (first[0] == "func" and first[1] == "TRUE"):
            for i in range(0, len(pairs), 2):
                whens.append((self.cond(pairs[i], ctx), self.tr(pairs[i + 1], ctx)))
        else:
            subject = self.tr(first, ctx)
            for i in range(0, len(pairs), 2):
                whens.append((self.compare("=", subject, self.tr(pairs[i], ctx)), self.tr(pairs[i + 1], ctx)))
        return Case(tuple(whens), default)

    def format_(self, a, ctx: _Ctx):
        x = self.tr(a[0], ctx)
        fmt = a[1][1] if len(a) > 1 and a[1][0] == "str" else None
        if fmt and fmt.strip() and all(ch.isalpha() or ch in " -/.,:" for ch in fmt) \
                and any(t in fmt for t in ("y", "m", "M", "d", "h", "H")):
            return Fn("TIMEFMT", (x, Lit(dax_date_format_to_strftime(fmt))))
        self.note(f"FORMAT(..., \"{fmt}\") is display formatting: set the number format in the BI tool instead.")
        return Fn("TOSTRING", (x,))

    # ---- aggregation over tables -------------------------------------------------------------------
    def countrows(self, n, ctx: _Ctx):
        n = self.table_node(n, ctx)
        if isinstance(n, Review):
            return n
        t = self.table_arg(n)
        if t:
            return Agg("COUNT", Star(), t, False, ctx.pred)
        if n[0] == "func" and n[1] == "FILTER" and len(n[2]) == 2:
            t = self.table_arg(n[2][0])
            if t:
                cond = self.row_pred(self.cond(n[2][1], replace(ctx, mode="row", row_tables=ctx.row_tables + (t,))))
                if isinstance(cond, Review):
                    return cond
                return Agg("COUNT", Star(), t, False, and_(ctx.pred, cond))
        if n[0] == "func" and n[1] in ("VALUES", "DISTINCT") and n[2]:
            col = self.column_arg(n[2][0], ctx)
            if col:
                return Agg("COUNT", Col(*col), col[0], True, ctx.pred)
        return self.review("COUNTROWS over a computed table")

    def iterator(self, name: str, a, ctx: _Ctx):
        self.pattern("Iterator (row by row)")
        if len(a) < 2:
            return self.review(f"{name} needs a table and an expression")
        tbl, expr = self.table_node(a[0], ctx), a[1]
        if isinstance(tbl, Review):
            return tbl
        rows = self.over_rows_iter(name, tbl, expr, ctx)
        if rows is not None:
            return rows
        groups = self.over_groups(name, tbl, expr, ctx)
        if groups is not None:
            return groups
        over = self.over_values(name, tbl, expr, ctx)
        if over is not None:
            return over
        t, extra = self.table_arg(tbl), None
        if not t and tbl[0] == "func" and tbl[1] == "FILTER" and len(tbl[2]) == 2:
            t = self.table_arg(tbl[2][0])
            if t:
                extra = self.row_pred(self.cond(tbl[2][1], replace(ctx, mode="row", row_tables=ctx.row_tables + (t,))))
                if isinstance(extra, Review):
                    return extra
        if not t:
            return self.review(f"{name} over a grouped or computed table: needs a GROUP BY subquery")
        row = self.tr(expr, replace(ctx, mode="row", row_tables=ctx.row_tables + (t,), any_table=False))
        if has_agg(row):
            return self.review(f"{name} with a nested aggregation: needs a grouped subquery")
        return Agg(ITER[name], row, t, False, and_(ctx.pred, extra))

    def calculate(self, a, ctx: _Ctx):
        if not a:
            return Null()
        if ctx.calc_col:
            return self.review("CALCULATE in a calculated column turns the current row into filters (context "
                               "transition): needs a correlated subquery")
        expr, filters = a[0], a[1:]
        independent = None
        # Filters of THIS CALCULATE intersect with each other. Boolean filters ("pred") replace outer filters
        # (visual or an outer CALCULATE) on the same columns; KEEPFILTERS and FILTER(T, ...) ("keep", "table")
        # never replace anything: FILTER(T, ...) is evaluated inside the outer filters, so it intersects.
        new, kept, table_filter, ignore, tables, period, params = None, None, False, None, [], None, []
        pctx = replace(ctx, mode="row", any_table=True)
        for f in filters:
            f = self.table_node(f, ctx)
            if isinstance(f, Review):
                return f
            kind, payload = self.filter_arg(f, pctx)
            if kind == "remove":
                ig = self.modifier(*payload)
                if isinstance(ig, Review):
                    return ig
                ignore = ig if ignore is None else ignore.union(ig)
                if ignore is None:
                    return self.review("ALLSELECTED next to ALL / REMOVEFILTERS in one CALCULATE: check by hand")
            elif kind == "pred" and payload is not None and not isinstance(payload, Review) and aggs_in(payload):
                # T[c] = SELECTEDVALUE(...), T[c] <= MAX(...): a filter whose value comes from the visual cell
                for c in conjuncts(payload):
                    if not aggs_in(c):
                        new = and_(new, c)
                    elif _cell_comparison(c):
                        params.append(c)
                    else:
                        return self.row_pred(c)
            elif kind in ("pred", "keep", "table"):
                if kind == "table":
                    payload, t = payload
                payload = self.row_pred(payload)
                if isinstance(payload, Review):
                    return payload
                if kind == "table":
                    tables += [(c, t) for c in conjuncts(payload)]
                if kind == "pred":
                    new = and_(new, payload)
                else:
                    kept = and_(kept, payload)
                    table_filter = table_filter or kind == "table"
            elif kind == "period":
                if period is not None:
                    return self.review("two time-intelligence filters in one CALCULATE: check by hand")
                period = payload
            elif kind == "all":
                checked = self.row_pred(payload[1])
                if isinstance(checked, Review):
                    return checked
                if independent and independent[0] != payload[0]:
                    return self.review(f"FILTER(ALL(...)) on two tables ({independent[0]}, {payload[0]}) in one "
                                       f"CALCULATE: needs a separate dataset")
                independent = (payload[0], and_(independent[1] if independent else None, payload[1]))
            else:
                return self.review(payload)
        if table_filter and new is not None and set(cols_in(new)) & set(cols_in(ctx.pred)):
            # FILTER(T, ...) carries the outer filter on a column that a sibling boolean filter replaces
            return self.review("FILTER(table, ...) next to a filter that replaces an outer filter on the same "
                               "column: the FILTER keeps the outer filter, check the result by hand")
        if params:
            if period is not None or independent or table_filter or (ignore is not None and ignore.selected):
                return self.review("a filter with a value from the visual cell next to time intelligence, "
                                   "ALLSELECTED or FILTER(table): check by hand")
            return self.cell_filter(expr, ctx, params, ignore, new, kept, tables)
        if period is not None:
            if ignore is not None or independent or table_filter:
                return self.review("a time-intelligence filter next to ALL / FILTER(table) in one CALCULATE: "
                                   "check by hand")
            return self.period_filter(expr, ctx, period, new, kept, tables)
        if ignore is not None:
            return self.removed_filters(expr, ctx, ignore, new, kept, independent, table_filter, tables)
        pred = and_(override(ctx.pred, new, keep=[c for c, _ in ctx.table_preds]), kept)
        tctx = replace(ctx, table_preds=ctx.table_preds + tuple(tables))
        if independent:
            table, cond = independent
            inner = self.tr(expr, replace(tctx, pred=and_(and_(cond, new), kept), table_preds=tuple(tables)))
            if _selected_inside(inner) or any(isinstance(x, (OverValues, OverRows)) for x in walk(inner)):
                return self.review("ALLSELECTED or a rolling / to-date iterator inside FILTER(ALL(...)): "
                                   "check by hand")
            agg_tables = {x.table for x in aggs_in(inner)}
            lookup = set(self.graph.reachable(table)) if self.graph else set()
            if agg_tables and agg_tables <= ({table} | lookup):
                self.pattern("Filter-independent (ALL)")
                note = (f"ALL({table}) removes every filter on {table} and the tables it looks up, "
                        f"so this value ignores slicers and filters on them.")
                self.note(note)
                return Scalar(inner, table, note)
            return self.review(f"FILTER(ALL({table}), ...) around an aggregation of another table: "
                               f"needs a separate dataset or a window function")
        if pred is not ctx.pred:
            self.pattern("Filtered aggregate (CALCULATE)")
        return self.tr(expr, replace(tctx, pred=pred))

    def table_node(self, n, ctx: _Ctx):
        """Expand a VAR that holds a table into its DAX (DAX evaluates it where it is defined, so only when the
        row context is still the same)."""
        if n[0] == "name":
            entry = ctx.var(n[1])
            if entry is not None and isinstance(entry[0], TableVar):
                if len(ctx.row_tables) != entry[0].depth:
                    return self.review(f"table variable {n[1]} used inside another iteration: check by hand")
                if repr((ctx.pred, ctx.table_preds)) != entry[0].filters:
                    # DAX evaluated the table once, under the filters where it was defined
                    return self.review(f"table variable {n[1]} used under different filters (inside a CALCULATE) "
                                       f"than where it is defined: check by hand")
                return entry[0].ast
        return n

    def strip_filters(self, ctx: _Ctx, ignore: Ignore):
        """ctx.pred without the conjuncts `ignore` removes: (pred, table_preds), or a Review when a conjunct is
        only partly covered. FILTER(T, ...) conjuncts go only when all of T is covered."""
        outer, outer_tables = None, []
        table_of = {repr(c): t for c, t in ctx.table_preds}
        for c in conjuncts(ctx.pred):
            if repr(c) in table_of:
                t = table_of[repr(c)]
                if not (ignore.everything or t in ignore.tables):
                    outer = and_(outer, c)
                    outer_tables.append((c, t))
                continue
            cs = cols_in(c)
            covered = [x for x in cs if ignore.covers(x.table, x.column)]
            if not covered:
                outer = and_(outer, c)
            elif len(covered) < len(cs):
                return self.review(f"an outer filter on several columns is only partly removed by "
                                   f"{ignore.text()}: check by hand")
        return outer, tuple(outer_tables)

    def over_values(self, name: str, tbl, expr, ctx: _Ctx):
        """AVERAGEX & co over the values of ONE column, with a measure evaluated on each value:
          * AVERAGEX(DATESYTD(Date[Date]), [M])                               (period to date: YTD / QTD / MTD)
          * AVERAGEX(FILTER(ALL(T[c]), T[c] >= MAX(T[c]) - 2 && ...), [M])    (a rolling window over T[c])
        Returns an OverValues, a Review, or None when the table is not one of these shapes."""
        if tbl[0] != "func":
            return None
        fname, args = tbl[1], tbl[2]
        if fname in PERIOD_TO_DATE:
            col = self.column_arg(args[0], ctx) if args else None
            if not col or len(args) > 1:
                return self.review(f"{fname} with a year-end date or over an expression: check by hand")
            dt, dc = col
            if not self.graph or not any(p == dt and pc == dc for edges in self.graph.parents.values()
                                         for p, _, pc in edges):
                return self.review(f"{fname}({dt}[{dc}]): no relationship uses that date column, so Power BI keeps "
                                   f"the other filters on {dt}; check by hand")
            self.pattern("Time intelligence")
            # the cell's last date: only the filters that can reach the date table
            reach = set(self.expanded(dt))
            anchor_pred = None
            for c in conjuncts(ctx.pred):
                if {x.table for x in cols_in(c)} <= reach:
                    anchor_pred = and_(anchor_pred, c)
            anchor = Agg("MAX", Col(dt, dc), dt, False, anchor_pred)
            year = Fn("YEAR", (anchor,))
            start = {"year": Fn("DATE", (year, Lit(1), Lit(1))),
                     "month": Fn("DATE", (year, Fn("MONTH", (anchor,)), Lit(1))),
                     "quarter": Fn("DATE", (year, Bin("+", Bin("*", Bin("-", Fn("QUARTER", (anchor,)), Lit(1)),
                                                               Lit(3)), Lit(1)), Lit(1)))}[PERIOD_TO_DATE[fname]]
            cond = Bin("AND", Bin(">=", Col(dt, dc), start), Bin("<=", Col(dt, dc), anchor))
            # filtering the date column of a relationship removes every filter on the date table (whether that
            # also holds for the per-date filters of an iterator is not certain: `unsure`, see _over_ctes)
            drop = Ignore(tables=tuple(sorted(self.expanded(dt))))
            unsure = (dt,)
            coarser = {"year": {"year"}, "quarter": {"year", "quarter"},
                       "month": {"year", "quarter", "month"}}[PERIOD_TO_DATE[fname]]
            safe = tuple((dt, x) for (t2, x) in self.idx.columns if t2 == dt and self.date_part(dt, x, dc) in coarser)
            what = (f"the dates of {dt}[{dc}] from the start of the {PERIOD_TO_DATE[fname]} to the last date of "
                    f"each visual cell")
        elif fname == "FILTER" and len(args) == 2 and args[0][0] == "func" \
                and args[0][1] in ("ALL", "REMOVEFILTERS") and len(args[0][2]) == 1 and args[0][2][0][0] == "col":
            col = self.column_arg(args[0][2][0], ctx)
            if not col:
                return None
            t, c = col
            if _has_transition(args[1], self.idx):
                # CALCULATE or a measure in the condition is evaluated per value, not once per cell
                return self.review(f"{name} over ALL({t}[{c}]) with CALCULATE or a measure in the FILTER condition: "
                                   f"check by hand")
            cond = self.cond(args[1], replace(ctx, mode="row", row_tables=ctx.row_tables + (t,)))
            if isinstance(cond, Review):
                return cond
            row_cols = {x for x in _row_cols(cond)}
            if row_cols != {Col(t, c)}:
                return self.review(f"{name} over ALL({t}[{c}]) with a condition on other columns: check by hand")
            dtype = (self.idx.columns.get((t, c)) or {}).get("data_type")
            if dtype == "Date/time" and any(isinstance(x, BlankArith) or isinstance(x, Bin) and x.op in ("+", "-")
                                            for x in walk(cond)):
                return self.review(f"date arithmetic in the window over {t}[{c}] (for example MAX(date) - 40): "
                                   f"write the date offset by hand")
            drop = Ignore(cols=((t, c),))
            in_relationship = self.graph and any(p == t and pc == c for edges in self.graph.parents.values()
                                                 for p, _, pc in edges)
            unsure = (t,) if dtype == "Date/time" and in_relationship else ()
            safe = ()
            what = f"the values of {t}[{c}] picked by the FILTER condition, relative to each visual cell"
        else:
            return None
        if ctx.mode == "row" or ctx.row_tables:
            return self.review(f"{name} over the values of a column inside another iteration: check by hand")
        if not (expr[0] in ("ref", "col") and self.idx.measure_in(expr) or expr[0] == "func" and expr[1] == "CALCULATE"):
            return self.review(f"{name} over the values of a column without a measure or CALCULATE (no context "
                               f"transition): check by hand")
        stripped = self.strip_filters(ctx, drop)
        if isinstance(stripped, Review):
            return stripped
        if any(col[0] in self.expanded(t2) for _, t2 in stripped[1]):
            # FILTER(T, ...) outside was evaluated in the cell's context: it still pins the cell's own rows
            return self.review(f"{name} over {col[0]}[{col[1]}] under a FILTER(table, ...) on that table: "
                               f"check by hand")
        inner = self.tr(expr, replace(ctx, pred=stripped[0], table_preds=stripped[1]))
        if reviews_in(inner):
            return inner
        if not _blank_when_empty(inner):
            # DAX iterates every value (with no data too); the SQL only sees values with data, which is the
            # same only when the measure is blank there (AVERAGEX & co skip blanks, SUMX adds nothing)
            return self.review(f"{name} over {col[0]}[{col[1]}] of a measure that is not blank where there is no "
                               f"data (+ 0, COALESCE, DIVIDE with an alternate result ...): check by hand")
        aggs = aggs_in(inner, into_scalar=True)
        tables = {x.table for x in aggs}
        if not aggs or len(tables) != 1 or any(isinstance(x, (Scalar, OverValues, OverRows))
                                               for x in walk(inner)) \
                or any(x.ignore is not None for x in aggs):
            return self.review(f"{name} over the values of {col[0]}[{col[1]}] of a measure that mixes tables or "
                               f"totals: check by hand")
        table = tables.pop()
        if col[0] not in self.expanded(table):
            return self.review(f"{name} over {col[0]}[{col[1]}], which does not filter {table}: check by hand")
        self.pattern("Iterator over a column's values (rolling / to date)")
        note = (f"{name} over {what}: each insight's SQL groups the measure by {col[0]}[{col[1]}] (without filters on "
                f"{drop.fields()}) and combines the values in range for each row. Values with no data are skipped, "
                f"as {name} skips blanks; a blank {col[1]} (which DAX compares as 0) is skipped too.")
        self.note(note)
        return OverValues(ITER[name], inner, Col(*col), cond, drop, table, note, unsure, safe)

    # ---- windows over the visual's rows: RANKX and the Pareto patterns ------------------------------------
    def values_of(self, n):
        """ALL(T[c]) / ALLSELECTED(T[c]) -> ((T, c), selected), else None."""
        if isinstance(n, tuple) and n[0] == "func" and n[1] in ("ALL", "ALLSELECTED") and len(n[2]) == 1 \
                and n[2][0][0] in ("col", "ref"):
            col = self.column_arg(n[2][0], _Ctx(host=""))
            if col:
                return col, n[1] == "ALLSELECTED"
        return None

    @staticmethod
    def _desc(n, default: bool = True) -> bool | None:
        """DESC / ASC / 0 / 1 (or nothing) -> True for descending; None when it is something else."""
        if n is None or n[0] == "empty":
            return default
        if n[0] == "name" and n[1].upper() in ("DESC", "ASC"):
            return n[1].upper() == "DESC"
        if n[0] == "num" and n[1] in (0, 1):
            return n[1] == 0
        if n[0] == "bool":
            return not n[1]
        return None

    def window_value(self, what: str, value, ctx: _Ctx):
        """Checks for a measure used inside a window over the rows (None when fine, else a Review)."""
        if ctx.pred is not None or ctx.table_preds:
            # the window partitions by the visual's columns: filters around it would change which rows it sees
            return self.review(f"{what} inside CALCULATE filters: the window over the visual's rows does not follow "
                               f"them, check by hand")
        if any(isinstance(x, OverRows) for x in walk(value)):
            return self.review(f"{what} of a measure that is itself a rank or running total: check by hand")
        if not _blank_when_empty(value):
            # DAX iterates every value of the column (with no data too); the rows only have the ones with data
            return self.review(f"{what} of a measure that is not blank where there is no data (+ 0, COALESCE, "
                               f"DIVIDE with an alternate result ...): check by hand")
        return None

    def rankx(self, a, ctx: _Ctx):
        """RANKX(ALL|ALLSELECTED(T[c]), [M], , DESC|ASC, SKIP|DENSE) on a visual grouped by T[c]: a RANK /
        DENSE_RANK window over the visual's rows ordered by [M]."""
        if ctx.mode == "row" or ctx.row_tables or ctx.calc_col:
            return self.review("RANKX inside an iteration or a calculated column: check by hand")
        if len(a) < 2:
            return self.review("RANKX needs a table and an expression")
        tbl = self.table_node(a[0], ctx)
        if isinstance(tbl, Review):
            return tbl
        vals = self.values_of(tbl)
        if not vals:
            return self.review("RANKX over a table other than ALL / ALLSELECTED of one column: check by hand")
        (t, c), selected = vals
        expr = a[1]
        if not (expr[0] in ("ref", "col") and self.idx.measure_in(expr) or expr[0] == "func" and expr[1] == "CALCULATE"):
            return self.review("RANKX of an expression without a measure or CALCULATE (no context transition): "
                               "check by hand")
        if len(a) > 2 and a[2][0] != "empty":
            return self.review("RANKX with a value argument: check by hand")
        desc = self._desc(a[3] if len(a) > 3 else None)
        ties = a[4] if len(a) > 4 else None
        if desc is None or ties is not None and not (ties[0] == "name" and ties[1].upper() in ("DENSE", "SKIP")):
            return self.review("RANKX with an order or ties argument that is not a constant: check by hand")
        dense = ties is not None and ties[1].upper() == "DENSE"
        if not desc:
            # values with no data are BLANK (ranked as 0): ascending, they come first and push every rank down
            return self.review("RANKX ascending: Power BI ranks the values with no data (as 0) first, which the "
                               "rows cannot show; check by hand")
        value = self.tr(expr, ctx)
        if reviews_in(value):
            return value
        bad = self.window_value("RANKX", value, ctx)
        if bad is not None:
            return bad
        self.pattern("Ranking / running total (window over the rows)")
        self.note(f"RANKX over {'ALLSELECTED' if selected else 'ALL'}({t}[{c}]) becomes {'DENSE_RANK' if dense else 'RANK'}"
                  f"() OVER (PARTITION BY the visual's other columns ORDER BY the measure "
                  f"{'DESC' if desc else 'ASC'}) in each insight, which must be grouped by {t}[{c}]. Power BI also "
                  f"ranks {c} values that have no data (blank, ranked as 0): with negative values they rank above them.")
        return OverRows("DENSE_RANK" if dense else "RANK", Col(t, c), value, desc, selected=selected)

    def added_table(self, n, ctx: _Ctx):
        """ADDCOLUMNS(ALL|ALLSELECTED(T[c]), "X", expr, ...) -> ((T, c), selected, {x lower: (X, expr)})."""
        if not (n[0] == "func" and n[1] == "ADDCOLUMNS" and n[2]):
            return None
        vals = self.values_of(self.table_node(n[2][0], ctx))
        pairs = n[2][1:]
        if not vals or len(pairs) % 2 or any(p[0] != "str" for p in pairs[::2]):
            return None
        return vals[0], vals[1], {pairs[i][1].lower(): (pairs[i][1], pairs[i + 1]) for i in range(0, len(pairs), 2)}

    def added_value(self, ref, added: dict, ctx: _Ctx):
        """[X] in a row of the ADDCOLUMNS table: the IR of its expression (a measure per value), or a Review."""
        if ref[0] != "ref" or ref[1].lower() not in added:
            return self.review("SUMX / TOPN over ADDCOLUMNS with an expression other than an added column: "
                               "check by hand")
        name, e = added[ref[1].lower()]
        if not (e[0] in ("ref", "col") and self.idx.measure_in(e)):
            return self.review(f"added column [{name}] is not a measure: check by hand")
        ir = self.tr(e, ctx)
        same = self.idx.measure(name)
        if same and self.tr(("ref", same), ctx) != ir:
            # [X] could mean the added column or the measure of that name: which one Power BI picks decides it
            return self.review(f"added column [{name}] has the same name as the measure [{same}], which is a "
                               f"different calculation: rename the column (for example @{name}) or check by hand")
        return ir

    def over_rows_iter(self, name: str, tbl, expr, ctx: _Ctx):
        """SUMX(ADDCOLUMNS(ALLSELECTED(T[c]), "X", [M]), [X])                 -> SUM over the rows
        SUMX(TOPN(rank, ADDCOLUMNS(...), [X], DESC, T[c], ASC), [X])          -> running SUM over the rows
        where `rank` is RANKX over the same values by the same measure (the Pareto pattern). None otherwise."""
        if name != "SUMX" or tbl[0] != "func" or tbl[1] not in ("ADDCOLUMNS", "TOPN"):
            return None
        topn = None
        if tbl[1] == "TOPN":
            if len(tbl[2]) < 3:
                return None
            topn, tbl = tbl[2], self.table_node(tbl[2][1], ctx)
            if isinstance(tbl, Review):
                return tbl
        added = self.added_table(tbl, ctx)
        if added is None:
            return None
        if ctx.mode == "row" or ctx.row_tables or ctx.calc_col:
            return self.review(f"{name} over ADDCOLUMNS inside an iteration: check by hand")
        (t, c), selected, cols = added
        summed = self.added_value(expr, cols, ctx)
        if isinstance(summed, Review) or reviews_in(summed):
            return summed
        bad = self.window_value(f"{name} over ADDCOLUMNS", summed, ctx)
        if bad is not None:
            return bad
        self.pattern("Ranking / running total (window over the rows)")
        if topn is None:
            self.note(f"SUMX over the {c} values becomes SUM(...) OVER (PARTITION BY the visual's other columns) in "
                      f"each insight, which must be grouped by {t}[{c}].")
            return OverRows("SUM", Col(t, c), None, True, summed, selected)
        k = self.tr(topn[0], ctx)
        order = self.added_value(topn[2], cols, ctx)
        desc = self._desc(topn[3] if len(topn) > 3 else None)
        if isinstance(order, Review):
            return order
        if not (isinstance(k, OverRows) and k.kind in ("RANK", "DENSE_RANK") and k.col == Col(t, c)
                and k.order == order and k.desc == desc and k.selected == selected):
            return self.review("SUMX(TOPN(n, ...)) where n is not the RANKX of the same values by the same measure: "
                               "check by hand")
        tie = None
        if len(topn) > 4:
            tie = self.column_arg(topn[4], ctx)
            tie_desc = self._desc(topn[5] if len(topn) > 5 else None)
            if tie != (t, c) or tie_desc is None or len(topn) > 6:
                return self.review("SUMX(TOPN(...)) with a tie-break other than the ranked column: check by hand")
            # the tie-break makes the order unique: TOPN keeps exactly k rows, the first k by (measure, column).
            # In SQL: ROW_NUMBER and a running total in that order, and the total at position k (a self-join)
            self.note(f"SUMX(TOPN(rank, ..., {c})) keeps exactly as many rows as the rank, ordered by the measure then "
                      f"{c}: each insight's SQL numbers the rows in that order and takes the running total at the "
                      f"row's rank (exact with ties). If the measure can be negative, Power BI sorts the {c} values "
                      f"with no data below the negative ones; the SQL only has the values with data.")
            if summed != order and (self.idx.columns.get((t, c)) or {}).get("data_type") == "Text":
                self.note(f"Ties on the measure are broken by {c} (text): the target database's collation may order "
                          f"{c} differently from Power BI (case), which changes the total when the added value is not "
                          f"the ordering measure.")
            return OverRows("RUNNING_SUM", Col(t, c), order, desc, summed, selected, tie=Col(t, c),
                            tie_desc=tie_desc, k_dense=k.kind == "DENSE_RANK")
        if k.kind == "DENSE_RANK":
            # without a tie-break TOPN keeps every row tied at the k-th position: with a dense rank that is not the
            # set of rows ranked at or above the row
            return self.review("SUMX(TOPN(dense rank, ...)) without a tie-break column: check by hand")
        self.note(f"SUMX(TOPN(rank, ...)) becomes a running SUM(...) OVER (... ORDER BY the measure RANGE BETWEEN "
                  f"UNBOUNDED PRECEDING AND CURRENT ROW): all {c} values ranked at or above the row (TOPN keeps "
                  f"the rows tied at the rank).")
        return OverRows("RUNNING_SUM", Col(t, c), order, desc, summed, selected)

    def date_part(self, table: str, column: str, date_col: str) -> str | None:
        """'year' / 'quarter' / 'month' when T[column] is YEAR / QUARTER / MONTH of T[date_col] (a calculated
        column, or a column of an ADDCOLUMNS calculated table), else None."""
        dax = (self.idx.columns.get((table, column)) or {}).get("dax")
        expr = None
        try:
            if dax:
                expr = self._parse(dax)
            else:
                calc = (self.idx.tables.get(table) or {}).get("calc_dax")
                ast = self._parse(calc) if calc else None
                if ast and ast[0] == "func" and ast[1] == "ADDCOLUMNS":
                    pairs = ast[2][1:]
                    for i in range(0, len(pairs) - 1, 2):
                        if pairs[i][0] == "str" and pairs[i][1].lower() == column.lower():
                            expr = pairs[i + 1]
        except DaxSyntaxError:
            return None
        if expr and expr[0] == "func" and expr[1] in ("YEAR", "QUARTER", "MONTH") and len(expr[2]) == 1:
            a = expr[2][0]
            name = a[1] if a[0] == "ref" else a[2] if a[0] == "col" else None
            if name and name.lower() == date_col.lower():
                return expr[1].lower()
        return None

    def over_groups(self, name: str, tbl, expr, ctx: _Ctx):
        """AVERAGEX(SUMMARIZE(T, T[c1], T[c2]), [M]) / AVERAGEX(VALUES(T[c]), [M]): [M] for each combination of the
        columns that exists in the cell (context transition), then combined: group by the columns first, then
        AVG over the groups of each row. Each group's own filter on c1, c2 only narrows the cell's, so the
        other filters of the cell stay."""
        if tbl[0] != "func":
            return None
        if tbl[1] == "SUMMARIZE" and len(tbl[2]) >= 2 and all(x[0] in ("col", "ref") for x in tbl[2][1:]):
            t = self.table_arg(tbl[2][0])
            cols = [self.column_arg(x, replace(ctx, host=t or ctx.host)) for x in tbl[2][1:]]
            if not t or not all(cols) or any(c[0] != t for c in cols):
                return self.review(f"{name} over SUMMARIZE with columns of other tables: check by hand")
        elif tbl[1] in ("VALUES", "DISTINCT") and len(tbl[2]) == 1 and tbl[2][0][0] in ("col", "ref"):
            col = self.column_arg(tbl[2][0], ctx)
            if not col:
                return None
            if tbl[1] == "DISTINCT" and self.graph and self.graph.is_dimension(col[0]):
                # VALUES adds the blank row (facts with no match), DISTINCT does not; the SQL cannot tell it apart
                return self.review(f"{name} over DISTINCT({col[0]}[{col[1]}]) leaves out the blank row of facts "
                                   f"with no {col[0]} match: use VALUES or check by hand")
            cols = [col]
        else:
            return None
        if ctx.mode == "row" or ctx.row_tables or ctx.calc_col:
            return self.review(f"{name} over {tbl[1]} inside another iteration: check by hand")
        if not (expr[0] in ("ref", "col") and self.idx.measure_in(expr) or expr[0] == "func" and expr[1] == "CALCULATE"):
            return self.review(f"{name} over {tbl[1]} without a measure or CALCULATE (no context transition): "
                               f"check by hand")
        inner = self.tr(expr, ctx)
        if reviews_in(inner):
            return inner
        aggs = aggs_in(inner, into_scalar=True)
        agg_tables = {x.table for x in aggs}
        if not aggs or len(agg_tables) != 1 or any(isinstance(x, (Scalar, OverValues, OverRows)) for x in walk(inner)) \
                or any(x.ignore is not None for x in aggs):
            return self.review(f"{name} over {tbl[1]} of a measure that mixes tables or totals: check by hand")
        table = agg_tables.pop()
        if cols[0][0] not in self.expanded(table):
            return self.review(f"{name} over {cols[0][0]} columns, which do not filter {table}: check by hand")
        if not _blank_when_empty(inner):
            return self.review(f"{name} over {tbl[1]} of a measure that is not blank where there is no data: "
                               f"check by hand")
        grouped = {tuple(c) for c in cols}
        if any(a.pred is not None and {(c.table, c.column) for c in cols_in(a.pred)} & grouped for a in aggs):
            # CALCULATE([M], T[c] = 1) inside replaces each group's own value: every group gets the same number
            return self.review(f"{name} over {tbl[1]} of a measure that filters the iterated column itself: "
                               f"check by hand")
        self.pattern("Iterator over a grouped table")
        names = ", ".join(f"{t}[{c}]" for t, c in cols)
        note = (f"{name} over the combinations of {names} in each cell: each insight's SQL groups the measure by "
                f"{names} and combines the groups with {ITER[name]} (groups with no data are skipped, as {name} "
                f"skips blanks).")
        self.note(note)
        return OverValues(ITER[name], inner, Col(*cols[0]), None, Ignore(), table, note,
                          extra=tuple(Col(*c) for c in cols[1:]))

    def cell_filter(self, expr, ctx: _Ctx, params, ignore, new, kept, tables):
        """CALCULATE(expr, T[c] = SELECTEDVALUE(P[x]), ...): a boolean filter whose value is the visual cell's own
        (an aggregate). Like any boolean filter it replaces the filters on T[c]; in SQL, the cell's values join
        the rows (OverValues SET with `cond` = the comparisons), or narrow the groups of a SUMMARIZE iteration."""
        pcols = sorted({(c.table, c.column) for p in params for c in _row_cols(p)})
        drop = Ignore(cols=tuple(pcols))
        for t, c in pcols:
            dtype = (self.idx.columns.get((t, c)) or {}).get("data_type")
            if dtype == "Date/time" and self.graph and any(p == t and pc == c for edges in self.graph.parents.values()
                                                            for p, _, pc in edges):
                # a filter on the date column of a relationship removes every filter on the date table
                drop = drop.union(Ignore(tables=tuple(sorted(self.expanded(t)))))
        if ignore is not None:
            drop = drop.union(ignore)
        params = [self.blank_safe_comparison(p) for p in params]
        bad = next((p for p in params if isinstance(p, Review)), None)
        if bad is not None:
            return bad
        stripped = self.strip_filters(ctx, drop)
        if isinstance(stripped, Review):
            return stripped
        pred = and_(override(stripped[0], new, keep=[c for c, _ in stripped[1]]), kept)
        inner = self.tr(expr, replace(ctx, pred=pred, table_preds=stripped[1] + tuple(tables)))
        if reviews_in(inner):
            return inner
        cond = None
        for p in params:
            cond = and_(cond, p)
        what = " and ".join(f"{t}[{c}]" for t, c in pcols)
        if isinstance(inner, OverValues) and inner.cond is None and inner.func != "SET":
            grouped = {(inner.col.table, inner.col.column)} | {(c.table, c.column) for c in inner.extra}
            if not set(pcols) <= grouped:
                return self.review(f"a filter with a value from the visual cell on {what}, around an iteration over "
                                   f"other columns: check by hand")
            self.note(f"The filter on {what} takes its value from each visual cell: it picks the groups of that cell.")
            both = inner.drop.union(drop)
            if both is None:
                return self.review("ALLSELECTED around a filter with a value from the visual cell: check by hand")
            return replace(inner, cond=cond, drop=both)
        aggs = aggs_in(inner, into_scalar=True)
        agg_tables = {x.table for x in aggs}
        if not aggs or len(agg_tables) != 1 or any(isinstance(x, (Scalar, OverValues, OverRows)) for x in walk(inner)) \
                or any(x.ignore is not None for x in aggs):
            return self.review(f"a filter with a value from the visual cell around a measure that mixes tables, "
                               f"totals or iterations: check by hand")
        table = agg_tables.pop()
        if any(t not in self.expanded(table) for t, _ in pcols):
            return self.review(f"a filter with a value from the visual cell on {what}, which does not filter {table}: "
                               f"check by hand")
        if not _blank_when_empty(inner):
            return self.review("a filter with a value from the visual cell around a measure that is not blank where "
                               "there is no data: check by hand")
        self.pattern("Filter with a value from the visual cell")
        note = (f"The filter on {what} takes its value from each visual cell (SELECTEDVALUE ...): each insight's SQL "
                f"computes the measure over the {table} rows that match the cell's values, without the other "
                f"filters on {what}.")
        self.note(note)
        return OverValues("SET", inner, Col(*pcols[0]), cond, drop, table, note)

    def blank_safe_comparison(self, p):
        """A comparison of a row column with a cell value, with DAX's BLANK rule: BLANK compares as 0 (numbers) or
        "" (text), on either side (a cell with no single selected value, or a blank row value)."""
        if not isinstance(p, Bin):
            return p                       # IN: strict equality per value, NULL never matches in either
        row = p.left if _row_cols(p.left) else p.right
        col = _row_cols(row)[0]
        dtype = (self.idx.columns.get((col.table, col.column)) or {}).get("data_type")
        if dtype in ("Whole number", "Decimal number", "Fixed decimal"):
            zero = Lit(0)
        elif dtype == "Text":
            zero = Lit("")
        elif dtype == "Date/time":
            zero = Fn("DATE", (Lit(1899), Lit(12), Lit(30)))     # DAX's blank date: before every real date
        elif p.op == "=":
            return p                       # a blank value equals nothing that SQL would miss
        else:
            return self.review(f"a filter comparing {col.table}[{col.column}] ({dtype or 'unknown type'}) with a "
                               f"value of the visual cell that may be blank: check by hand")
        return Bin(p.op, Fn("COALESCE", (p.left, zero)), Fn("COALESCE", (p.right, zero)))

    def period_filter(self, expr, ctx: _Ctx, period, new, kept, tables):
        """CALCULATE(expr, DATEADD / SAMEPERIODLASTYEAR / DATESxTD / PREVIOUSx / NEXTx / PARALLELPERIOD(D[Date] ...)).

        DAX shifts the dates of the visual cell, which must be contiguous: [lo, hi] = [MIN(D[Date]), MAX(D[Date])]
        with the cell's filters. The new dates are a range computed from lo and hi; filtering the date column of a
        relationship removes every other filter on the date table. In SQL: the measure over the rows whose date is
        in that range (OverValues with func SET), one range per visual cell."""
        fname, args = period
        if expr[0] == "name":
            entry = ctx.var(expr[1])
            if entry is not None and not isinstance(entry[0], TableVar):
                return entry[0]             # a VAR is evaluated where it is defined: the filter does not change it
        col = self.column_arg(args[0], ctx) if args else None
        if not col:
            return self.review(f"{fname} over an expression: check by hand")
        dt, dc = col
        if not self.graph or not any(p == dt and pc == dc for edges in self.graph.parents.values() for p, _, pc in edges):
            return self.review(f"{fname}({dt}[{dc}]): no relationship uses that date column, so Power BI keeps the other "
                               f"filters on {dt}; check by hand")
        if any(dt in (r.get("from_table"), r.get("to_table")) for r in self.graph.both_direction):
            # a fact slicer then narrows the cell's dates too, which the SQL's cell dates do not follow
            return self.review(f"{fname}: {dt} has a two-way relationship, so other filters narrow its dates; "
                               f"check by hand")
        reach = set(self.expanded(dt))
        anchor_pred = None
        for c in conjuncts(ctx.pred):
            if {x.table for x in cols_in(c)} <= reach:
                anchor_pred = and_(anchor_pred, c)
        lo = Agg("MIN", Col(dt, dc), dt, False, anchor_pred)
        hi = Agg("MAX", Col(dt, dc), dt, False, anchor_pred)

        def date(y, m, d):
            return Fn("DATE", (y, m, d))

        def year(x):
            return Fn("YEAR", (x,))

        def month(x):
            return Fn("MONTH", (x,))

        def edate(x, n):
            return Fn("EDATE", (x, Lit(n)))

        def eom(x, n=0):
            return Fn("EOMONTH", (x, Lit(n)))

        def quarter_start(x):
            return date(year(x), Bin("+", Bin("*", Bin("-", Fn("QUARTER", (x,)), Lit(1)), Lit(3)), Lit(1)), Lit(1))

        def period_start(x, unit):
            return {"MONTH": date(year(x), month(x), Lit(1)), "QUARTER": quarter_start(x),
                    "YEAR": date(year(x), Lit(1), Lit(1))}[unit]

        def period_end(x, unit):
            return {"MONTH": eom(x), "QUARTER": eom(quarter_start(x), 2), "YEAR": date(year(x), Lit(12), Lit(31))}[unit]

        def months(n, unit):
            return n * {"MONTH": 1, "QUARTER": 3, "YEAR": 12}[unit]

        def unit_arg(n):
            return n[1].upper() if n[0] == "name" and n[1].upper() in ("MONTH", "QUARTER", "YEAR") else None

        def int_arg(n):
            if n[0] == "num" and float(n[1]).is_integer():
                return int(n[1])
            if n[0] == "neg" and n[1][0] == "num" and float(n[1][1]).is_integer():
                return -int(n[1][1])
            return None

        if fname in ("DATEADD", "SAMEPERIODLASTYEAR"):
            if fname == "DATEADD":
                n, unit = (int_arg(args[1]), unit_arg(args[2])) if len(args) == 3 else (None, None)
            else:
                n, unit = (-1, "YEAR") if len(args) == 1 else (None, None)
            if n is None or unit is None:
                return self.review(f"{fname} with a DAY interval or a computed shift: check by hand")
            k = months(n, unit)
            # DATEADD moves EACH date k months (clamped to a shorter month), a month end to the whole rest of the
            # target month. The range below only gives the cell's dates (rows); the SQL shifts date by date
            start = edate(lo, k)
            end = Case(((Bin("=", hi, eom(hi)), eom(hi, k)),), edate(hi, k))
            shift = k
            what = f"each of the cell's dates moved {n} {unit.lower()}{'s' if abs(n) != 1 else ''}"
        elif fname in PERIOD_TO_DATE:
            shift = None
            if len(args) != 1:
                return self.review(f"{fname} with a year-end date: check by hand")
            unit = PERIOD_TO_DATE[fname].upper()
            start, end = period_start(hi, unit), hi
            what = f"the {unit.lower()} to date of the cell's last date"
        elif fname in ("PREVIOUSMONTH", "PREVIOUSQUARTER", "PREVIOUSYEAR", "NEXTMONTH", "NEXTQUARTER", "NEXTYEAR"):
            if len(args) != 1:
                return self.review(f"{fname} with a year-end date: check by hand")
            shift = None
            unit = fname.replace("PREVIOUS", "").replace("NEXT", "")
            prev = fname.startswith("PREVIOUS")
            # Microsoft's docs: PREVIOUSYEAR works from the last date of the cell, the others from the first
            from_last = fname == "PREVIOUSYEAR"
            base = hi if from_last else lo
            x = edate(base, -months(1, unit) if prev else months(1, unit))
            start, end = period_start(x, unit), period_end(x, unit)
            what = (f"the {'previous' if prev else 'next'} {unit.lower()} of the cell's "
                    f"{'last' if from_last else 'first'} date")
        elif fname == "PARALLELPERIOD":
            n, unit = (int_arg(args[1]), unit_arg(args[2])) if len(args) == 3 else (None, None)
            if n is None or unit is None:
                return self.review("PARALLELPERIOD with a computed shift: check by hand")
            shift = None
            k = months(n, unit)
            start, end = period_start(edate(lo, k), unit), period_end(edate(hi, k), unit)
            what = f"the whole {unit.lower()}s {n} {unit.lower()}{'s' if abs(n) != 1 else ''} away from the cell's"
        else:
            return self.review(f"time intelligence ({fname}): check by hand")
        cond = Bin("AND", Bin(">=", Col(dt, dc), start), Bin("<=", Col(dt, dc), end))
        # the date table goes; the boolean filters of this CALCULATE replace the visual's filters on their columns
        drop = Ignore(cols=tuple(sorted({(c.table, c.column) for c in cols_in(new)})), tables=tuple(sorted(reach)))
        stripped = self.strip_filters(ctx, drop)
        if isinstance(stripped, Review):
            return stripped
        if any(dt in self.expanded(t2) for _, t2 in stripped[1]):
            return self.review(f"{fname} under a FILTER(table, ...) on a table that filters {dt}: check by hand")
        pred = and_(override(stripped[0], new, keep=[c for c, _ in stripped[1]]), kept)
        inner = self.tr(expr, replace(ctx, pred=pred, table_preds=stripped[1] + tuple(tables)))
        if reviews_in(inner):
            return inner
        aggs = aggs_in(inner, into_scalar=True)
        agg_tables = {x.table for x in aggs}
        if not aggs or len(agg_tables) != 1 or any(isinstance(x, (Scalar, OverValues, OverRows)) for x in walk(inner)) \
                or any(x.ignore is not None for x in aggs):
            return self.review(f"{fname} around a measure that mixes tables, totals or other time intelligence: "
                               f"check by hand")
        table = agg_tables.pop()
        if dt not in self.expanded(table):
            return self.review(f"{fname} over {dt}[{dc}], which does not filter {table}: check by hand")
        if not _blank_when_empty(inner):
            # cells with no rows in range would show a value (0) in DAX; the SQL has no row for them
            return self.review(f"{fname} around a measure that is not blank where there is no data (+ 0, COALESCE "
                               f"...): check by hand")
        self.pattern("Time intelligence")
        note = (f"{fname} becomes a set of dates per visual cell ({what}): each insight's SQL computes the measure "
                f"over the {table} rows whose {dt}[{dc}] is in that set, without the other filters on {dt}.")
        self.note(note)
        return OverValues("SET", inner, Col(dt, dc), cond, drop, table, note, shift=shift)

    def expanded(self, table: str) -> list[str]:
        """A table and every table it looks up (many -> one): the columns whose filters reach its rows."""
        return [table] + (list(self.graph.reachable(table)) if self.graph else [])

    def modifier(self, name: str, args: list, ctx: _Ctx):
        """ALL / REMOVEFILTERS / ALLEXCEPT / ALLSELECTED used as a CALCULATE filter -> Ignore (or a Review)."""
        if name not in ("ALL", "REMOVEFILTERS", "ALLEXCEPT", "ALLSELECTED"):
            return self.review(f"{name}(...) removes filters in a way the SQL does not reproduce: check by hand")
        selected = name == "ALLSELECTED"
        if not args:
            return Ignore(everything=True, selected=selected)
        if name == "ALLEXCEPT":
            t = self.table_arg(args[0])
            keep = [self.column_arg(x, ctx) for x in args[1:]]
            if not t or not all(keep):
                return self.review("ALLEXCEPT over an expression: check by hand")
            return Ignore(tables=tuple(sorted(self.expanded(t))), keep=tuple(sorted(keep)))
        cols, tables = set(), set()
        for x in args:
            t = self.table_arg(x)
            if t:
                tables |= set(self.expanded(t))
                continue
            col = self.column_arg(x, ctx)
            if not col:
                return self.review(f"{name} over an expression: check by hand")
            cols.add(col)
        return Ignore(tuple(sorted(cols)), tuple(sorted(tables)), selected=selected)

    def removed_filters(self, expr, ctx: _Ctx, ignore: Ignore, new, kept, independent, table_filter, table_conjuncts):
        """CALCULATE(expr, ALL(...), filters...): the modifiers remove filters first, then the filters apply."""
        if independent:
            return self.review("FILTER(ALL(...)) next to ALL / REMOVEFILTERS in one CALCULATE: check by hand")
        if table_filter:
            return self.review("FILTER(table, ...) next to ALL / REMOVEFILTERS: the FILTER keeps the outer filters "
                               "the modifier removes, check by hand")
        if ignore.selected and ctx.pred is not None:
            return self.review("ALLSELECTED under another CALCULATE's filters: check by hand")
        # FILTER(T, ...) filters every column of T: removing some columns of T leaves the others, which still
        # pick the same rows, so only a modifier that clears all of T drops it
        stripped = self.strip_filters(ctx, ignore)
        if isinstance(stripped, Review):
            return stripped
        outer, outer_tables = stripped
        inner = self.tr(expr, replace(ctx, pred=and_(override(outer, new, keep=[c for c, _ in outer_tables]), kept),
                                      table_preds=tuple(outer_tables) + tuple(table_conjuncts)))
        if isinstance(inner, OverValues) and inner.cond is None and inner.func != "SET" and not ignore.selected:
            # an iteration over the groups (SUMMARIZE / VALUES) of the cell, with some filters removed: the
            # groups simply come without those filters
            return replace(inner, drop=inner.drop.union(ignore))
        if any(isinstance(x, (OverValues, OverRows)) for x in walk(inner)):
            return self.review("a rolling / to-date iterator, rank or running total inside ALL / REMOVEFILTERS: "
                               "check by hand")
        aggs = aggs_in(inner)
        if not aggs:
            return inner
        tables = {a.table for a in aggs}
        if not ignore.selected and not ignore.keep and len(tables) == 1 and \
                (ignore.everything or set(self.expanded(next(iter(tables)))) <= set(ignore.tables)):
            # every filter that could reach the aggregated table is gone: a grand total on its own
            if _selected_inside(inner):
                return self.review("ALLSELECTED inside ALL / REMOVEFILTERS that removes every filter: "
                                   "check by hand")
            table = tables.pop()
            self.pattern("Filter-independent (ALL)")
            note = (f"Removes {ignore.text()}, which is every filter that reaches {table}: the value ignores "
                    f"slicers and the visual's rows (a grand total).")
            self.note(note)
            return Scalar(map_aggs(inner, lambda a: replace(a, ignore=None)), table, note)

        def add(a: Agg):
            both = ignore if a.ignore is None else a.ignore.union(ignore)
            if both is None:
                return self.review("ALLSELECTED nested with ALL / REMOVEFILTERS: check by hand")
            return replace(a, ignore=both)

        self.pattern("Total at a coarser grain (ALL)")
        if ignore.selected:
            self.note(f"ALLSELECTED removes {ignore.text()} but keeps slicers and page, report and visual filters: "
                      f"each insight's SQL computes this value in its own CTE, grouped by the visual's other columns.")
        else:
            self.note(f"Removes {ignore.text()}: each insight's SQL computes this value in its own CTE, grouped by "
                      f"the visual's other columns and without filters on those columns.")
        return map_aggs(inner, add)

    def filter_arg(self, f, pctx: _Ctx):
        if f[0] == "func":
            name, a = f[1], f[2]
            if name == "FILTER" and len(a) == 2:
                tbl, cond = a
                t = self.table_arg(tbl)
                if t:
                    return "table", (self.cond(cond, replace(pctx, row_tables=(t,))), t)
                if tbl[0] == "func" and tbl[1] in ("ALL", "ALLNOBLANKROW", "REMOVEFILTERS") and tbl[2]:
                    ts = [self.table_arg(x) for x in tbl[2]]
                    if len(ts) == 1 and ts[0]:
                        return "all", (ts[0], self.cond(cond, replace(pctx, row_tables=(ts[0],))))
                    if all(x[0] in ("col", "ref") for x in tbl[2]):
                        return "pred", self.cond(cond, pctx)          # FILTER(ALL(col), cond) == boolean filter
                return "review", "FILTER over a computed table (VALUES, ALLSELECTED ...)"
            if name == "KEEPFILTERS" and a:
                kind, payload = self.filter_arg(a[0], pctx)
                if kind == "table":     # FILTER(T, ...) never replaces anything: KEEPFILTERS changes nothing
                    return kind, payload
                if kind == "pred":
                    return "keep", payload
                if kind == "all":       # KEEPFILTERS(FILTER(ALL(T), cond)): intersects with the visual's filters
                    return "keep", payload[1]
                if kind == "remove":
                    return "review", f"KEEPFILTERS({payload[0]}(...)): check by hand"
                if kind == "period":
                    # the shifted dates would intersect with the cell's own dates: check by hand
                    return "review", f"KEEPFILTERS({payload[0]}(...)): check by hand"
                return kind, payload
            if name in FILTER_MODIFIERS:
                return "remove", (name, a, pctx)
            if name in RELATIONSHIP_FNS:
                return "review", f"{name} changes how tables relate: build the join explicitly"
            if name in TIME_INTEL:
                self.pattern("Time intelligence")
                return "period", (name, a)
            if name in ("VALUES", "DISTINCT", "SUMMARIZE", "CALCULATETABLE", "TOPN", "DATATABLE"):
                return "review", f"{name}(...) as a filter table"
        if f[0] in ("table", "name") and self.table_arg(f):
            return "review", "a whole table used as a filter"
        return "pred", self.cond(f, pctx)


_CMP = {"=": lambda a, b: a == b, "<>": lambda a, b: a != b, "<": lambda a, b: a < b,
        ">": lambda a, b: a > b, "<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b}


def _blank_when_empty(ir) -> bool:
    """Is this measure BLANK when its table has no rows in the cell? (SUM / MAX ... are; + 0, COALESCE(..., 0)
    and DIVIDE(..., ..., 0) are not.) COUNT is BLANK in DAX too; the SQL makes it NULL (see _over_ctes)."""
    if isinstance(ir, Agg) or isinstance(ir, Null):
        return True
    if isinstance(ir, OverValues):          # combines only the values with data: none -> blank
        return _blank_when_empty(ir.inner) if ir.func == "SET" else ir.func != "COUNT"
    if isinstance(ir, SafeDiv):
        return _blank_when_empty(ir.num) and (ir.alt is None or _blank_when_empty(ir.alt))
    if isinstance(ir, BlankArith):
        return _blank_when_empty(ir.left) and _blank_when_empty(ir.right)
    if isinstance(ir, Bin) and ir.op in ("*", "/"):
        return _blank_when_empty(ir.left) or _blank_when_empty(ir.right)
    if isinstance(ir, Un) and ir.op == "NEG":
        return _blank_when_empty(ir.x)
    if isinstance(ir, Fn) and ir.name in ("ROUND", "ABS", "CEIL", "FLOOR"):
        return _blank_when_empty(ir.args[0])
    if isinstance(ir, Case):
        return all(_blank_when_empty(v) for _, v in ir.whens) and \
            (ir.default is None or _blank_when_empty(ir.default))
    return False


def _has_transition(n, idx) -> bool:
    """Does this DAX AST call CALCULATE or a measure (evaluated with context transition in a row context)?"""
    if isinstance(n, list):
        return any(_has_transition(x, idx) for x in n)
    if not isinstance(n, tuple) or not n:
        return False
    if n[0] == "func" and n[1] in ("CALCULATE", "CALCULATETABLE"):
        return True
    if n[0] in ("ref", "col") and idx.measure_in(n):
        return True
    return any(_has_transition(x, idx) for x in n[1:])


def _cell_comparison(c) -> bool:
    """T[c] op <a value of the visual cell>: a comparison (or IN) of row columns with aggregates, nothing else."""
    if isinstance(c, Bin) and c.op in _CMP:
        sides = (c.left, c.right)
    elif isinstance(c, InList):
        sides = (c.x,) + tuple(c.values)
    else:
        return False
    row = [s for s in sides if _row_cols(s)]
    cell = [s for s in sides if aggs_in(s)]
    return len(row) == 1 and not aggs_in(row[0]) and all(not _row_cols(s) for s in cell) and bool(cell)


def _is_table_expr(n) -> bool:
    return n[0] == "table" or (n[0] == "func" and n[1] in TABLE_FNS)


def _row_cols(ir) -> list:
    """Columns read row by row (not inside an aggregate or a separate value)."""
    if isinstance(ir, Col):
        return [ir]
    if isinstance(ir, (Agg, Scalar, OverValues)):
        return []
    from .ir import children
    return [c for ch in children(ir) for c in _row_cols(ch)]


def _selected_inside(ir) -> bool:
    """Does an aggregate in here use ALLSELECTED (which restores the visual's outer filters)?"""
    return any(a.ignore is not None and a.ignore.selected for a in aggs_in(ir))


def _is_date_value(x) -> bool:
    return isinstance(x, Fn) and x.name in ("DATE", "CURRENT_DATE", "CURRENT_TIMESTAMP", "TIMESTAMP_LIT")


def _blank_matches(op: str, L, R):
    """The column of `column op literal` when DAX would count a BLANK in that column as a match, else None."""
    if isinstance(L, Col):
        col, lit, flipped = L, R, False
    elif isinstance(R, Col):
        col, lit, flipped = R, L, True
    else:
        return None
    if _is_date_value(lit):
        # a blank date is 1899-12-30 in DAX: earlier than any real date
        before = {"<": ">", ">": "<", "<=": ">=", ">=": "<="}.get(op, op) if flipped else op
        return col if before in ("<", "<=", "<>") else None
    if not isinstance(lit, Lit) or isinstance(lit.value, bool) or not isinstance(lit.value, (int, float, str)):
        return None
    blank = "" if isinstance(lit.value, str) else 0
    a, b = (lit.value, blank) if flipped else (blank, lit.value)
    if isinstance(a, str):          # DAX text comparison ignores case
        a, b = a.lower(), b.lower()
    return col if _CMP[op](a, b) else None


def _row_values(ir) -> bool:
    """Does this value read columns of a row directly (not inside an aggregation or a separate value)?"""
    if isinstance(ir, Col):
        return True
    if isinstance(ir, (Agg, Scalar)):
        return False
    from .ir import children
    return any(_row_values(c) for c in children(ir))


def dax_date_format_to_strftime(fmt: str) -> str:
    """'MMM yyyy' -> '%b %Y' (longest token first, left to right)."""
    tokens = sorted(DATE_TOKENS, key=lambda t: -len(t[0]))
    out, i = [], 0
    while i < len(fmt):
        for tok, rep in tokens:
            if fmt.startswith(tok, i):
                out.append(rep)
                i += len(tok)
                break
        else:
            out.append(fmt[i])
            i += 1
    return "".join(out)


def _guarded_division(c, then, other):
    """IF(d <> 0, n / d, BLANK()) and IF(d = 0, BLANK(), n / d) are just a NULL-safe division."""
    def is_zero_test(node, op):
        return (isinstance(node, Bin) and node.op == op and node.right == Lit(0)
                and isinstance(node.left, Fn) and node.left.name == "COALESCE" and node.left.args[1] == Lit(0))
    if is_zero_test(c, "<>") and isinstance(then, SafeDiv) and then.alt is None and then.den == c.left.args[0] \
            and isinstance(other, Null):
        return then
    if is_zero_test(c, "=") and isinstance(other, SafeDiv) and other.alt is None and other.den == c.left.args[0] \
            and isinstance(then, Null):
        return other
    return None


def _coalesce0(x):
    return x if isinstance(x, (Lit, Null)) else Fn("COALESCE", (x, Lit(0)))


# ----------------------------------------------------------------------------------------- explanation
_WORD = {"SUM": "sum of", "AVERAGE": "average of", "MIN": "minimum of", "MAX": "maximum of", "COUNT": "count of",
         "COUNTA": "count of", "DISTINCTCOUNT": "distinct count of", "MEDIAN": "median of"}


def explain(n, depth: int = 0) -> str:
    """Plain-English template of a DAX expression (measure names kept, not expanded)."""
    if depth > 6:
        return "..."
    k = n[0]
    if k == "num":
        return str(n[1])
    if k == "str":
        return f"'{n[1]}'"
    if k == "bool":
        return str(n[1]).upper()
    if k == "col":
        return f"{n[1]}[{n[2]}]"
    if k == "ref":
        return f"[{n[1]}]"
    if k in ("table", "name"):
        return str(n[1])
    if k == "neg":
        return f"-{explain(n[1], depth + 1)}"
    if k == "not":
        return f"not ({explain(n[1], depth + 1)})"
    if k == "var":
        return explain(n[2], depth + 1) + " (using variables " + ", ".join(v for v, _ in n[1]) + ")"
    if k == "in":
        return f"{explain(n[1], depth + 1)} in {explain(n[2], depth + 1)}"
    if k == "tablector":
        return "{" + ", ".join(explain(x, depth + 1) for x in n[1]) + "}"
    if k == "bin":
        words = {"+": "+", "-": "-", "*": "x", "/": "÷", "&": "&", "&&": "and", "||": "or"}
        return f"{explain(n[2], depth + 1)} {words.get(n[1], n[1])} {explain(n[3], depth + 1)}"
    if k == "func":
        name, a = n[1], n[2]
        ex = [explain(x, depth + 1) for x in a]
        if name in _WORD and a:
            return f"{_WORD[name]} {ex[0]}"
        if name == "COUNTROWS" and a:
            return f"number of rows of {ex[0]}"
        if name == "CALCULATE" and a:
            return f"{ex[0]}" + (f" where {' and '.join(ex[1:])}" if len(ex) > 1 else "")
        if name == "FILTER" and len(a) == 2:
            inner = a[0]
            if inner[0] == "func" and inner[1] in ("ALL", "REMOVEFILTERS"):
                return f"all {explain(inner[2][0], depth + 1) if inner[2] else ''} rows with {ex[1]} (ignoring report filters)"
            return f"{ex[0]} rows with {ex[1]}"
        if name == "DIVIDE" and len(a) >= 2:
            return f"{ex[0]} ÷ {ex[1]}" + (" (blank when divided by zero)" if len(a) == 2 else f" ({ex[2]} when divided by zero)")
        if name == "IF" and len(a) >= 2:
            return f"if {ex[0]} then {ex[1]}" + (f", otherwise {ex[2]}" if len(a) > 2 else ", otherwise blank")
        if name == "BLANK":
            return "blank"
        if name.endswith("X") and name[:-1] in ("SUM", "AVERAGE", "MIN", "MAX", "COUNT") and len(a) == 2:
            return f"{_WORD.get(name[:-1], name[:-1].lower())} {ex[1]} for each row of {ex[0]}"
        return f"{name}(" + ", ".join(ex) + ")"
    return str(n)


# ----------------------------------------------------------------------------------------- classification
def classify_measure(tr: Translation, ast_is_alias: bool, graph=None) -> tuple[str, str]:
    """Primary pattern and complexity (Low / Medium / High) of a translated measure."""
    ir = tr.ir
    if tr.status in ("Parse error", "Not found"):
        return "Could not parse", "High"
    if ast_is_alias:
        return "Alias", "Low"
    if tr.reviews:
        if "Time intelligence" in tr.patterns:
            return "Time intelligence (needs review)", "High"
        return "Needs review", "High"
    if isinstance(ir, Lit):
        return "Constant", "Low"
    if any(isinstance(x, OverRows) for x in walk(ir)):
        return "Ranking / running total (window over the rows)", "Medium"
    if any(isinstance(x, OverValues) for x in walk(ir)):
        return "Rolling / period-to-date (iterator over a column's values)", "Medium"
    if any(a.ignore is not None for a in aggs_in(ir)):
        return "Total at a coarser grain (ALL)", "Medium"
    if isinstance(ir, Scalar) or any(isinstance(x, Scalar) for x in _walk_top(ir)):
        return "Filter-independent (ALL)", "Medium"
    aggs = aggs_in(ir)
    tables = {a.table for a in aggs}
    if graph and len(tables) > 1 and any(t2 in graph.reachable(t1) for t1 in tables for t2 in tables if t1 != t2):
        return "Mixed grain (fact + dimension)", "High"
    if graph and tables and all(graph.is_dimension(t) for t in tables):
        return "Dimension-grain aggregate", "Medium"
    if "Iterator (row by row)" in tr.patterns:
        return "Iterator (row by row)", "Medium"
    if isinstance(ir, Agg):
        if ir.pred is not None:
            return "Filtered aggregate (CALCULATE)", "Low"
        return ("Distinct count" if ir.distinct else "Simple aggregate"), "Low"
    if isinstance(ir, SafeDiv) or (isinstance(ir, Bin) and ir.op == "/"):
        return "Ratio of aggregates", "Low"
    if isinstance(ir, Case):
        return "Conditional", "Medium"
    if isinstance(ir, (BlankArith, Bin)):
        return "Composite (arithmetic)", "Low"
    return "Expression", "Medium"


def _walk_top(ir):
    from .ir import walk as _w
    return _w(ir, into_scalar=False)
