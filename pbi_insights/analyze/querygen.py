"""Build the reference SQL for one insight (visual) from its dimensions, measures, filters and sort.

Grain rule (this is what keeps the SQL faithful to Power BI):
  * every aggregate is computed on its own table (`Agg.table`), joined only to tables that table can
    reach through many-to-one relationships (the tables that can filter it in Power BI);
  * if all aggregates live on one table and that table reaches every dimension, a single GROUP BY
    query is enough;
  * otherwise each table gets its own grouped CTE and the CTEs are joined on the shared dimensions
    (e.g. sales from the fact, selling area from the store dimension), so nothing is double counted;
  * filters a table cannot reach are not applied to it, which is how one-way filtering behaves.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, fields, replace

import sqlglot
from sqlglot import exp

from .graph import RelGraph
from .ir import (Agg, BlankArith, Bin, Case, Col, Fn, Lit, Null, OverRows, OverValues, Review, SafeDiv, Scalar, Un,
                 aggs_in, cols_in, is_boolean, map_aggs, reviews_in, walk)
from .sqlrender import REAGG, Renderer, column, ident, literal, not_null, rows_window, snake, table_ref

DEFAULT_VIEW_PREFIX = "vw_"
# dialects with a native null-safe equality (IS NOT DISTINCT FROM / IS / <=>)
NULL_SAFE_EQ = {"sqlite", "spark", "databricks", "postgres", "snowflake", "bigquery", "mysql", "duckdb"}


@dataclass
class Dim:
    table: str
    column: str
    display: str
    out: str = ""
    sort_by: str | None = None
    sort_out: str | None = None


@dataclass
class MeasureSpec:
    name: str
    out: str
    ir: object


@dataclass
class FilterSpec:
    table: str
    column: str
    ir: object
    text: str


@dataclass
class SortSpec:
    kind: str                 # "dim" | "measure"
    target: object            # Dim or MeasureSpec
    desc: bool = False


@dataclass
class QueryPlan:
    sql: str = ""
    form: str = "none"        # single | multi-grain | distinct | constant | none
    agg_tables: list = field(default_factory=list)
    tables: list = field(default_factory=list)
    joins: list = field(default_factory=list)
    notes: list = field(default_factory=list)
    reviews: list = field(default_factory=list)
    totals: bool = False      # has values that remove filters (ALL / REMOVEFILTERS / ALLSELECTED)
    over: bool = False        # has rolling / period-to-date values (an iterator over a column's values)
    ranked: bool = False      # has windows over the rows (RANKX, running totals)


class Naming:
    def __init__(self, view_prefix: str = DEFAULT_VIEW_PREFIX):
        self.view_prefix = view_prefix

    def view(self, table: str) -> str:
        return f"{self.view_prefix}{snake(table)}"


class _Aliases:
    def __init__(self):
        self.by_table: dict[str, str] = {}

    def __call__(self, table: str) -> str:
        if table in self.by_table:
            return self.by_table[table]
        words = re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", table) or [table]
        initials = "".join(w[0] for w in words).lower()
        base = re.sub(r"[^a-z0-9]", "", table.lower()) or "t"
        candidates = [initials] if len(words) > 1 else []
        candidates += [base[:n] for n in range(1, len(base) + 1)]
        used = set(self.by_table.values())
        alias = next((c for c in candidates if c and c not in used and not c[0].isdigit()), None)
        n = 2
        while alias is None or alias in used:
            alias = f"{(initials or base)[:3]}{n}"
            n += 1
        self.by_table[table] = alias
        return alias


class QueryBuilder:
    def __init__(self, graph: RelGraph, dialect: str = "tsql", naming: Naming | None = None):
        self.graph = graph
        self.dialect = dialect
        self.naming = naming or Naming()

    # ------------------------------------------------------------------------------------- helpers
    def _reach(self, table: str) -> set:
        return {table} | set(self.graph.reachable(table))

    def _from(self, sel: exp.Select, base: str, needed: set, al: _Aliases, plan: QueryPlan) -> exp.Select:
        sel = sel.from_(table_ref(self.naming.view(base), al(base)))
        for child, ccol, parent, pcol in self.graph.join_edges(base, needed):
            on = exp.EQ(this=column(ccol, al(child)), expression=column(pcol, al(parent)))
            sel = sel.join(table_ref(self.naming.view(parent), al(parent)), on=on, join_type="left")
            j = f"{child}[{ccol}] -> {parent}[{pcol}]"
            if j not in plan.joins:
                plan.joins.append(j)
        for t in [base] + [e[2] for e in self.graph.join_edges(base, needed)]:
            if t not in plan.tables:
                plan.tables.append(t)
        return sel

    def _renderer(self, al: _Aliases, agg_fn=None) -> Renderer:
        return Renderer(self.dialect, col_fn=lambda c: column(c.column, al(c.table)), agg_fn=agg_fn,
                        scalar_fn=lambda s: self._scalar(s, al))

    def _scalar(self, s: Scalar, al: _Aliases) -> exp.Expression:
        """Filter-independent value: its own subquery over the table, with no dashboard filters."""
        expr = s.expr
        hoist = None
        if isinstance(expr, Agg) and expr.pred is not None:
            hoist, expr = expr.pred, replace(expr, pred=None)
        needed = {c.table for c in cols_in(s.expr)} - {s.table}
        sub_plan = QueryPlan()
        sub = exp.select(self._renderer(al).r(expr))
        sub = self._from(sub, s.table, needed, al, sub_plan)
        if hoist is not None:
            sub = sub.where(self._renderer(al).r(hoist))
        return exp.Subquery(this=sub)

    def _members(self, table: str, dims: list, filters: list, plan: QueryPlan) -> exp.Select:
        """Distinct values of one table's columns, with the filters that reach that table.

        Power BI groups columns of different tables as a cross join (keeping only combinations that exist
        within one table), then drops rows where every measure is blank. One of these per table, CROSS
        JOINed, reproduces that for columns no measure table can reach.
        """
        al = _Aliases()
        al(table)
        reach = self._reach(table)
        flt = [f for f in filters if {c.table for c in cols_in(f.ir)} <= reach]
        cols = []
        for d in dims:
            cols.append(exp.alias_(column(d.column, al(d.table)), d.out) if d.out != d.column
                        else column(d.column, al(d.table)))
            if d.sort_by:
                cols.append(exp.alias_(column(d.sort_by, al(d.table)), d.sort_out) if d.sort_out != d.sort_by
                            else column(d.sort_by, al(d.table)))
        needed = {c.table for f in flt for c in cols_in(f.ir)} & reach
        sel = self._from(exp.select(*cols).distinct(), table, needed, al, plan)
        where = self._and([self._renderer(al).r(f.ir) for f in flt])
        return sel.where(where) if where is not None else sel

    def _key_eq(self, a: exp.Expression, b: exp.Expression) -> exp.Expression:
        """Join two grouped CTEs on a dimension, blank member included. The native null-safe equality (IS NOT
        DISTINCT FROM, SQLite IS, MySQL <=>) keeps hash / index joins; an OR condition forces a nested loop, which
        made a 5-column join take seconds. SQL Server before 2022, Redshift and Oracle lack it: there the
        (a = b OR (a IS NULL AND b IS NULL)) form, which SQL Server recognises in joins."""
        if self.dialect in NULL_SAFE_EQ:
            return exp.NullSafeEQ(this=a, expression=b)
        both_null = exp.And(this=exp.Is(this=a.copy(), expression=exp.Null()),
                            expression=exp.Is(this=b.copy(), expression=exp.Null()))
        return exp.Paren(this=exp.Or(this=exp.EQ(this=a, expression=b), expression=exp.Paren(this=both_null)))

    @staticmethod
    def _and(conds: list) -> exp.Expression | None:
        out = None
        for c in conds:
            out = c if out is None else exp.And(this=out, expression=c)
        return out

    def ordered(self, e: exp.Expression, desc: bool = False) -> exp.Ordered:
        """ORDER BY term using the dialect's own NULL ordering, so no NULLS FIRST/LAST emulation is printed."""
        try:
            null_ordering = sqlglot.Dialect.get_or_raise(self.dialect).NULL_ORDERING
        except Exception:  # noqa: BLE001
            null_ordering = "nulls_are_small"
        if null_ordering == "nulls_are_small":
            nulls_first = not desc
        elif null_ordering == "nulls_are_large":
            nulls_first = desc
        else:
            nulls_first = False
        return exp.Ordered(this=e, desc=desc, nulls_first=nulls_first)

    def _order(self, sorts: list[SortSpec], dim_expr, meas_expr) -> list:
        out = []
        for s in sorts:
            if s.kind == "dim":
                e = dim_expr(s.target, sort_key=True)
            else:
                e = meas_expr(s.target)
            if e is not None:
                out.append(self.ordered(e, s.desc))
        return out

    # ------------------------------------------------------------------------------------- main
    @staticmethod
    def _effective(ir, dims: list[Dim], filters: list[FilterSpec], filterable=()):
        """Drop an aggregate's `ignore` when it covers nothing this visual groups or filters by, or could be
        filtered by (`filterable`: slicer and filter-pane fields with no selection saved): the value is then the
        same as without ALL / REMOVEFILTERS, so it can share the plain GROUP BY."""
        used = [(d.table, d.column) for d in dims] + [(d.table, d.sort_by) for d in dims if d.sort_by]
        used += [(c.table, c.column) for f in filters for c in cols_in(f.ir)] + list(filterable)

        def fix(a: Agg):
            if a.ignore is not None and not any(a.ignore.covers(t, c) for t, c in used):
                return replace(a, ignore=None)
            return a
        return map_aggs(ir, fix)

    def build(self, dims: list[Dim], measures: list[MeasureSpec], filters: list[FilterSpec],
              sorts: list[SortSpec], filterable=()) -> QueryPlan:
        plan = QueryPlan()
        self._filterable = list(filterable)
        self._name_outputs(dims, measures)
        for m in measures:
            plan.reviews += [r for r in reviews_in(m.ir) if r not in plan.reviews]
        if not measures:
            return self._distinct(dims, filters, sorts, plan)
        if any(isinstance(x, OverRows) for m in measures for x in walk(m.ir)):
            plan.ranked = True
            plan.notes.append("Ranks and running totals are windows over the visual's rows. Power BI also lists the "
                              "values with no data when a rank, a running total or a constant is shown; this query "
                              "lists the rows that have data.")
            if self._filterable:
                plan.notes.append("The ranks are computed in the dataset: a filter added later in the BI tool (for "
                                  "example on " + ", ".join(f"{t}[{c}]" for t, c in self._filterable[:3]) + ") does "
                                  "not re-rank the rows. Use the tool's table calculation (rank, running total) if "
                                  "users filter the visual.")
        # copies keep `out`, which is all a measure sort refers to
        measures = [replace(m, ir=self._effective(m.ir, dims, filters, filterable)) for m in measures]
        groups: dict[tuple, list[Agg]] = {}
        for m in measures:
            for a in aggs_in(m.ir):
                key = (a.table, a.ignore)
                groups.setdefault(key, [])
                if a not in groups[key]:
                    groups[key].append(a)
        plan.agg_tables = list(dict.fromkeys(t for t, _ in groups))
        has_over = any(isinstance(x, OverValues) for m in measures for x in walk(m.ir))
        if not groups and not has_over:
            return self._constant(dims, measures, filters, sorts, plan)
        info = {}
        for key, aggs in groups.items():
            t, ig = key
            reach = self._reach(t)
            keys = [d for d in dims if d.table in reach and not (ig and ig.covers(d.table, d.column))]
            flt = [f for f in filters if {c.table for c in cols_in(f.ir)} <= reach]
            for f in filters:
                if f not in flt:
                    plan.notes.append(f"Filter {f.text} does not reach {t} (one-way relationship), so Power BI does "
                                      f"not apply it to the {t} figures; neither does the SQL.")
            for d in dims:
                if d.table not in reach:
                    plan.notes.append(f"{d.table}[{d.column}] is not related to {t}: Power BI repeats the same {t} "
                                      f"value on every {d.column} row.")
            dropped = []
            if ig is not None:
                for d in dims:
                    if d.table in reach and d not in keys and d.sort_by and not ig.covers(d.table, d.sort_by):
                        plan.reviews.append(f"{d.table}[{d.column}] is sorted by {d.sort_by}: Power BI also groups by "
                                            f"{d.sort_by}, so removing filters on {d.column} alone does not give the "
                                            f"total on each row. Add {d.table}[{d.sort_by}] to ALL / REMOVEFILTERS "
                                            f"or check the value by hand")
                if not ig.selected:
                    dropped = [f for f in flt if any(ig.covers(c.table, c.column) for c in cols_in(f.ir))]
                    for f in dropped:
                        if not all(ig.covers(c.table, c.column) for c in cols_in(f.ir)):
                            plan.reviews.append(f"filter {f.text} is only partly removed by ALL / REMOVEFILTERS: "
                                                f"check by hand")
                        same_table = [g for g in flt if g not in dropped and g.table == f.table]
                        if same_table:
                            # Power BI first narrows filters on one table to the combinations that exist there
                            # (auto-exist), then removes the column: the kept filter is already narrowed
                            plan.reviews.append(f"filter {f.text} is removed by ALL / REMOVEFILTERS while "
                                                f"{same_table[0].text} on the same table stays: Power BI narrows "
                                                f"both to existing combinations first, check the total by hand")
                        plan.notes.append(f"Filter {f.text} does not apply to the values that ignore {ig.text()} "
                                          f"(ALL / REMOVEFILTERS), as in Power BI.")
                    flt = [f for f in flt if f not in dropped]
            needed = {d.table for d in keys} | {c.table for f in flt for c in cols_in(f.ir)}
            for a in aggs:
                needed |= {c.table for c in cols_in(a)}
                pred_cols = {(c.table, c.column) for c in cols_in(a.pred)} if a.pred is not None else set()
                for f in flt:
                    if any((c.table, c.column) in pred_cols for c in cols_in(f.ir)):
                        plan.notes.append(f"A measure's CALCULATE filter overrides the visual filter {f.text} in "
                                          f"Power BI; the SQL applies both. Check if results differ.")
            missing = needed - reach
            if missing:
                plan.reviews.append(f"aggregate over {t} uses columns of {', '.join(sorted(missing))}, "
                                    f"which {t} cannot reach through relationships")
            info[key] = {"aggs": aggs, "keys": keys, "filters": flt, "needed": needed & reach, "table": t,
                         "ignore": ig, "dropped": dropped}
        if any(isinstance(x, OverValues) for m in measures for x in walk(m.ir)):
            # each rolling / to-date value needs its own CTEs joined to the rows: always the CTE form
            plan.over = True
            return self._multi(info, dims, measures, filters, sorts, plan)
        if any(k[1] is not None for k in info):
            plan.totals = True
            if dims and any(_total_without_data(m.ir) for m in measures) \
                    and not all(d.table == plan.agg_tables[0] for d in dims):
                plan.notes.append("Power BI also lists rows that have no data of their own when a value that removes "
                                  "filters is not blank there (for example every member of a dimension); this query "
                                  "lists the rows that have data.")
            single = None if plan.ranked else self._window_info(info, dims)
            if single is not None:
                return self._single(single["table"], single, dims, measures, sorts, plan)
        elif len(groups) == 1 and not _exact_running(measures):
            key = next(iter(groups))
            if len(info[key]["keys"]) == len(dims):
                return self._single(key[0], info[key], dims, measures, sorts, plan)
        return self._multi(info, dims, measures, filters, sorts, plan)

    def _name_outputs(self, dims: list[Dim], measures: list[MeasureSpec]):
        used = set()
        for d in dims:
            name = d.column if d.column not in used else snake(f"{d.table}_{d.column}")
            d.out = name
            used.add(name.lower())
            if d.sort_by:
                sname = d.sort_by if d.sort_by.lower() not in used else snake(f"{d.column}_sort")
                d.sort_out = sname
                used.add(sname.lower())
        for m in measures:
            base, n = m.out or snake(m.name), 2
            name = base
            while name.lower() in used:
                name = f"{base}_{n}"
                n += 1
            m.out = name
            used.add(name.lower())

    def _window_info(self, info, dims) -> dict | None:
        """One GROUP BY with window totals is enough when every aggregate is on one table that reaches all the
        visual's columns, no filter has to be dropped (the WHERE is shared), and each total can be re-added
        from the groups (SUM, COUNT, MIN, MAX; not a distinct count or an average)."""
        tables = {inf["table"] for inf in info.values()}
        if len(tables) != 1:
            return None
        t = tables.pop()
        reach = self._reach(t)
        if not all(d.table in reach for d in dims):
            return None
        filters = None
        for inf in info.values():
            if inf["dropped"]:
                return None
            if filters is not None and inf["filters"] != filters:
                return None
            filters = inf["filters"]
            if inf["ignore"] is not None and any(a.distinct or a.func not in REAGG for a in inf["aggs"]):
                return None
        windows = {repr(a): inf["keys"] for inf in info.values() if inf["ignore"] is not None for a in inf["aggs"]}
        return {"table": t, "aggs": [a for inf in info.values() for a in inf["aggs"]], "keys": list(dims),
                # the GROUP BY keeps every visual column, including the ones a total removes
                "filters": filters, "needed": set().union({d.table for d in dims},
                                                          *(inf["needed"] for inf in info.values())),
                "windows": windows}

    def _rows_fn(self, dims, dim_expr, filters, plan: QueryPlan, rnd_box: list):
        """Renderer hook for OverRows: the window partitioned by the visual's other columns (`dim_expr(d)`
        places a column in this query)."""
        def fn(n: OverRows):
            target = next((d for d in dims if (d.table, d.column) == (n.col.table, n.col.column)), None)
            reason = None
            if target is None:
                reason = (f"a rank / running total over {n.col.table}[{n.col.column}] on a visual that is not grouped "
                          f"by it: check by hand")
            elif target.sort_by:
                reason = (f"{n.col.table}[{n.col.column}] is sorted by {target.sort_by}: Power BI also groups by it and "
                          f"ALL / ALLSELECTED({n.col.column}) keeps that filter, so every rank is 1; check by hand")
            elif any(a.pred is not None and any((c.table, c.column) in {(d.table, d.column) for d in dims}
                                                 for c in cols_in(a.pred))
                     for x in (n.order, n.summed) if x is not None for a in aggs_in(x)):
                # CALCULATE([M], T[c] <> 1) inside RANKX replaces the row's own filter: not a per-row value
                reason = (f"a rank / running total of a measure with a CALCULATE filter on the visual's columns: "
                          f"the window over the rows does not follow that, check by hand")
            elif not n.selected and ((n.col.table, n.col.column) in self._filterable or any(
                    (c.table, c.column) == (n.col.table, n.col.column) for f in filters for c in cols_in(f.ir))):
                reason = (f"ALL({n.col.table}[{n.col.column}]) also ranks the values a filter or slicer on it removes; "
                          f"the rows only have the selected ones: check by hand")
            if reason:
                if reason not in plan.reviews:
                    plan.reviews.append(reason)
                e = exp.Null()
                e.add_comments([" REVIEW: rank / running total that the rows cannot reproduce "])
                return e
            return rows_window(n, rnd_box[0], [dim_expr(d) for d in dims if d is not target])
        return fn

    def _window(self, a: Agg, keys: list, al: _Aliases) -> exp.Expression:
        """SUM(SUM(x)) OVER (PARTITION BY kept columns): the total of the groups that share the kept columns."""
        inner = self._renderer(al).agg(a)
        return exp.Window(this=REAGG[a.func](this=inner),
                          partition_by=[column(d.column, al(d.table)) for d in keys])

    # ---- single table: one GROUP BY -------------------------------------------------------------
    def _single(self, t, inf, dims, measures, sorts, plan: QueryPlan) -> QueryPlan:
        al = _Aliases()
        al(t)
        windows = inf.get("windows") or {}
        has_rows = any(isinstance(x, OverRows) for m in measures for x in walk(m.ir))
        box = []
        rnd = Renderer(self.dialect, col_fn=lambda c: column(c.column, al(c.table)),
                       agg_fn=lambda a: self._window(a, windows[repr(a)], al) if repr(a) in windows else None,
                       scalar_fn=lambda s: self._scalar(s, al),
                       rows_fn=self._rows_fn(dims, lambda d: column(d.column, al(d.table)), inf["filters"], plan, box))
        box.append(rnd)
        cols = []
        group = []
        for d in dims:
            c = column(d.column, al(d.table))
            cols.append(c if d.out == d.column else exp.alias_(c, d.out, quoted=None))
            group.append(column(d.column, al(d.table)))
            if d.sort_by:
                s = column(d.sort_by, al(d.table))
                cols.append(s if d.sort_out == d.sort_by else exp.alias_(s, d.sort_out))
                group.append(column(d.sort_by, al(d.table)))
        meas_exprs = {m.out: rnd.r(m.ir) for m in measures}
        cols += [exp.alias_(e, m.out) for m, e in zip(measures, meas_exprs.values())]
        sel = self._from(exp.select(*cols), t, inf["needed"], al, plan)
        where = self._and([rnd.r(f.ir) for f in inf["filters"]])
        if where is not None:
            sel = sel.where(where)
        if group:
            sel = sel.group_by(*group)
        order = self._order(sorts,
                            lambda d, sort_key=False: column(d.sort_by if sort_key and d.sort_by else d.column,
                                                             al(d.table)),
                            lambda m: column(m.out))
        if dims and measures and all(can_be_null(m.ir) for m in measures):
            if len(measures) == 1 and not windows and not has_rows:      # HAVING cannot hold a window function
                sel = sel.having(not_null(rnd.r(measures[0].ir)))
            else:
                inner = sel
                sel = exp.select(*[column(c.alias_or_name, "q") for c in inner.selects]).from_(inner.subquery("q"))
                sel = sel.where(_or([not_null(column(m.out, "q")) for m in measures]))
                order = self._order(sorts,
                                    lambda d, sort_key=False: column(d.sort_out if sort_key and d.sort_out else d.out, "q"),
                                    lambda m: column(m.out, "q"))
        if order:
            sel = sel.order_by(*order)
        plan.form = "single"
        if windows:
            plan.notes.append("Values that remove filters (ALL / REMOVEFILTERS / ALLSELECTED) are window totals "
                              "over the grouped rows: OVER (PARTITION BY the columns they keep).")
        plan.sql = sel.sql(dialect=self.dialect, pretty=True)
        return plan

    # ---- several grains: one CTE per aggregated table ---------------------------------------------
    def _group_ctes(self, info, al: _Aliases, plan: QueryPlan):
        """One grouped CTE per (table, removed filters): [(name, table, info, select)], {repr(agg): (cte, col)}."""
        ctes, agg_cols = [], {}
        for i, inf in enumerate(info.values(), start=1):
            t = inf["table"]
            rnd = self._renderer(al)
            name = f"g{i}_{snake(t)}" + ("_total" if inf["ignore"] is not None else "")
            cols, group = [], []
            for d in inf["keys"]:
                cols.append(exp.alias_(column(d.column, al(d.table)), d.out) if d.out != d.column
                            else column(d.column, al(d.table)))
                group.append(column(d.column, al(d.table)))
                if d.sort_by:
                    cols.append(exp.alias_(column(d.sort_by, al(d.table)), d.sort_out) if d.sort_out != d.sort_by
                                else column(d.sort_by, al(d.table)))
                    group.append(column(d.sort_by, al(d.table)))
            for k, a in enumerate(inf["aggs"], start=1):
                cname = f"agg_{i}_{k}"
                cols.append(exp.alias_(rnd.agg(a), cname))
                agg_cols[repr(a)] = (name, cname)
            sel = self._from(exp.select(*cols), t, inf["needed"], al, plan)
            where = self._and([rnd.r(f.ir) for f in inf["filters"]])
            if where is not None:
                sel = sel.where(where)
            if group:
                sel = sel.group_by(*group)
            ctes.append((name, t, inf, sel))
        return ctes, agg_cols

    def _multi(self, info, dims, measures, filters, sorts, plan: QueryPlan) -> QueryPlan:
        al = _Aliases()
        for inf in info.values():
            al(inf["table"])
        ctes, agg_cols = self._group_ctes(info, al, plan)
        over_ctes, over_joins, over_cols = self._over_ctes(measures, dims, filters, ctes, agg_cols, al, plan)
        # base CTE: covers the most dimensions; prefer a plain aggregate (not a total), then a fact table
        base = max(ctes, key=lambda c: (len(c[2]["keys"]), c[2]["ignore"] is None, not self.graph.is_dimension(c[1]),
                                        -ctes.index(c))) if ctes else None
        full = [c[0] for c in ctes if dims and len(c[2]["keys"]) == len(dims)]
        full += [name for name, keys in over_joins if dims and len(keys) == len(dims) and all(d in keys for d in dims)]
        rows_sel = None
        if base is None and not dims and over_joins:
            # a card whose only values are per-value CTEs: one row, from the first of them
            base = (over_joins[0][0], None, {"keys": [], "ignore": None, "table": None}, None)
        elif base is None and not full:
            plan.reviews.append("the visual's columns do not reach the per-value measures: check by hand")
            return plan
        if (plan.over or plan.ranked) and (len(full) > 1 or base is None):
            # a rolling / to-date value can have a value on rows no other aggregate has (a month with no sales):
            # take the rows from every CTE grouped by all the visual's columns
            out_cols = [d.out for d in dims] + [d.sort_out for d in dims if d.sort_by]
            for name in full:
                part = exp.select(*[column(x, name) for x in out_cols]).from_(exp.to_table(name))
                rows_sel = part if rows_sel is None else exp.union(rows_sel, part, distinct=True)
            base = ("r0_rows", None, {"keys": list(dims), "ignore": None, "table": None}, rows_sel)
            ctes.append(base)
        # columns no measure table reaches: Power BI repeats each measure value for every member, which is
        # a CROSS JOIN with that table's distinct values
        unrelated: dict[str, list] = {}
        for d in dims:
            if not any(d in c[2]["keys"] for c in ctes):
                unrelated.setdefault(d.table, []).append(d)
        # a column a total removes can share its table with columns the base keeps (ALLEXCEPT(Store,
        # Store[Region]) by Region and Size): its values then come with those columns (the combinations that
        # exist in that table) and join on them, instead of a cross join
        with_base = {t: [d for d in dims if d.table == t and d in base[2]["keys"]] for t in unrelated}
        members = [(f"u{i}_{snake(t)}", t, self._members(t, [d for d in dims if d in ds or d in with_base[t]],
                                                          filters, plan))
                   for i, (t, ds) in enumerate(unrelated.items(), start=1)]
        member_of = {d.table: name for name, t, _ in members for d in unrelated[t]}
        missing = [d for d in dims if d not in base[2]["keys"] and d.table not in member_of]
        if missing:
            plan.reviews.append("dimensions " + ", ".join(f"{d.table}[{d.column}]" for d in missing)
                                + " are not related to the measure tables: add a dimension scaffold")
        over_src, unjoinable = {}, set()
        for name, keys in over_joins:
            srcs = [base[0] if d in base[2]["keys"] else member_of.get(d.table) for d in keys]
            if any(s is None for s in srcs):
                unjoinable.add(name)
                plan.reviews.append("a rolling / to-date value is grouped by a column the visual's rows do not "
                                    "have: check the joins by hand")
            over_src[name] = list(zip(keys, srcs))

        def over_fn(n):
            if repr(n) not in over_cols:
                return None
            name, col = over_cols[repr(n)]
            if name in unjoinable:
                e = exp.Null()
                e.add_comments([" REVIEW: rolling / to-date value that cannot be joined to the rows "])
                return e
            return column(col, name)

        box, src_of = [], {}
        rnd = Renderer(self.dialect, col_fn=lambda c: column(c.column, al(c.table)),
                       agg_fn=lambda a: column(agg_cols[repr(a)][1], agg_cols[repr(a)][0]) if repr(a) in agg_cols else None,
                       scalar_fn=lambda s: self._scalar(s, al), over_fn=over_fn,
                       rows_fn=self._rows_fn(dims, lambda d: column(d.out, src_of.get(id(d), base[0])), filters, plan, box))
        box.append(rnd)
        cols = []
        for d in dims:
            src = base[0] if d in base[2]["keys"] else next((c[0] for c in ctes if d in c[2]["keys"]),
                                                            member_of.get(d.table))
            src_of[id(d)] = src
            cols.append(column(d.out, src))
            if d.sort_by:
                cols.append(column(d.sort_out, src))
        exact = {}
        for n in _exact_running(measures):
            if not isinstance(self._rows_fn(dims, lambda d: column(d.out, src_of.get(id(d), base[0])), filters, plan,
                                            box)(n), exp.Null):
                exact.setdefault(repr(n), (len(exact) + 1, n))
        if exact:
            hidden, outer = [], []
            for m in measures:
                outer.append(_lift(m.ir, {k: j for k, (j, _) in exact.items()}, hidden))
            cols += [exp.alias_(rnd.r(ir), name) for name, ir in hidden]
            for j, n in exact.values():
                cols += [exp.alias_(rnd.r(n.order), f"_ord{j}"), exp.alias_(rnd.r(n.summed), f"_sum{j}")]
            meas = []
        else:
            meas = [(m, rnd.r(m.ir)) for m in measures]
            cols += [exp.alias_(e, m.out) for m, e in meas]
        sel = exp.select(*cols).from_(exp.to_table(base[0]))
        for name, t, inf, _ in ctes:
            if name == base[0]:
                continue
            shared = [d for d in inf["keys"] if d in base[2]["keys"]]
            if shared:
                on = self._and([self._key_eq(column(d.out, base[0]), column(d.out, name)) for d in shared])
                sel = sel.join(exp.to_table(name), on=on, join_type="left")
            else:
                sel = sel.join(exp.to_table(name), join_type="cross")
        for name, t, _ in members:
            if with_base[t]:
                on = self._and([self._key_eq(column(d.out, base[0]), column(d.out, name)) for d in with_base[t]])
                sel = sel.join(exp.to_table(name), on=on)
            else:
                sel = sel.join(exp.to_table(name), join_type="cross")
        for name, _ in over_joins:
            if name in unjoinable or name == base[0]:
                continue
            if over_src[name]:
                on = self._and([self._key_eq(column(d.out, src), column(d.out, name)) for d, src in over_src[name]])
                sel = sel.join(exp.to_table(name), on=on, join_type="left")
            else:
                sel = sel.join(exp.to_table(name), join_type="cross")
        order = self._order(sorts,
                            lambda d, sort_key=False: column(d.sort_out if sort_key and d.sort_out else d.out,
                                                             src_of.get(id(d), base[0])),
                            lambda m: column(m.out))
        ranked_ctes = []
        if exact:
            sel, ranked_ctes, order = self._exact_layers(sel, exact, hidden, outer, dims, measures, sorts)
        elif dims and all(can_be_null(m.ir) for m in measures):
            if any(isinstance(x, OverRows) for m in measures for x in walk(m.ir)):
                # a window cannot sit in WHERE: rank over every row, then drop the blank ones outside
                inner = sel
                sel = exp.select(*[column(c.alias_or_name, "q") for c in inner.selects]).from_(inner.subquery("q"))
                sel = sel.where(_or([not_null(column(m.out, "q")) for m in measures]))
                order = self._order(sorts, lambda d, sort_key=False: column(
                    d.sort_out if sort_key and d.sort_out else d.out, "q"), lambda m: column(m.out, "q"))
            else:
                sel = sel.where(_or([not_null(e.copy()) for _, e in meas]))
        if order:
            sel = sel.order_by(*order)
        for name, _, _, cte_sel in ctes:
            if cte_sel is not rows_sel:
                sel = sel.with_(name, as_=cte_sel)
        for name, o_sel in over_ctes:
            sel = sel.with_(name, as_=o_sel)
        if rows_sel is not None:
            sel = sel.with_("r0_rows", as_=rows_sel)
        for name, _, m_sel in members:
            sel = sel.with_(name, as_=m_sel)
        for name, r_sel in ranked_ctes:
            sel = sel.with_(name, as_=r_sel)
        plan.form = "multi-grain"
        tables = list(dict.fromkeys(inf["table"] for inf in info.values()))
        if len(tables) > 1:
            plan.notes.append("Aggregates come from different tables (" + ", ".join(tables) + "): each is computed at "
                              "its own grain in a CTE and joined on the shared dimensions, so nothing is double counted.")
        if any(inf["ignore"] is not None for inf in info.values()):
            plan.notes.append("Values that remove filters (ALL / REMOVEFILTERS) are computed in their own CTE.")
        plan.sql = sel.sql(dialect=self.dialect, pretty=True)
        return plan

    def _exact_layers(self, rows_sel, exact, hidden, outer, dims, measures, sorts):
        """SUMX(TOPN(k, ..., [X], DESC, T[c], ASC), [X]) exactly: TOPN keeps the first k rows by (measure, T[c]).
          rk0: the visual's rows, with the parts of each measure that do not need it (_p<i>), and per running total
               the measure it orders by (_ord<j>) and the value it adds up (_sum<j>);
          rk1: in that order, ROW_NUMBER (_rn), the running total (_cs, ROWS frame) and the row's rank (_k);
          final: each row joined to the row of its partition whose number is its rank: the total there."""
        dim_names = [x for d in dims for x in ([d.out, d.sort_out] if d.sort_by else [d.out])]
        names = dim_names + [n for n, _ in hidden]
        names += [x for j, _ in exact.values() for x in (f"_ord{j}", f"_sum{j}")]
        win_cols = [column(x, "rk0") for x in names]
        for j, n in exact.values():
            part = [column(d.out, "rk0") for d in dims if (d.table, d.column) != (n.col.table, n.col.column)]
            tie = next(d for d in dims if (d.table, d.column) == (n.col.table, n.col.column))
            key = exp.Coalesce(this=column(f"_ord{j}", "rk0"), expressions=[literal(0)])
            by_value = [self.ordered(key.copy(), n.desc)]
            by_row = by_value + [self.ordered(column(tie.out, "rk0"), n.tie_desc)]
            win_cols += [
                exp.alias_(exp.Window(this=exp.RowNumber(), partition_by=[p.copy() for p in part],
                                      order=exp.Order(expressions=[o.copy() for o in by_row])), f"_rn{j}"),
                exp.alias_(exp.Window(this=exp.Sum(this=column(f"_sum{j}", "rk0")), partition_by=[p.copy() for p in part],
                                      order=exp.Order(expressions=[o.copy() for o in by_row]),
                                      spec=exp.WindowSpec(kind="ROWS", start="UNBOUNDED", start_side="PRECEDING",
                                                          end="CURRENT ROW")), f"_cs{j}"),
                exp.alias_(exp.Window(this=exp.DenseRank() if n.k_dense else exp.Rank(),
                                      partition_by=[p.copy() for p in part],
                                      order=exp.Order(expressions=[o.copy() for o in by_value])), f"_k{j}")]
        rk1 = exp.select(*win_cols).from_(exp.to_table("rk0"))
        out_rnd = Renderer(self.dialect, col_fn=lambda c: column(c.column, "a") if c.table == "__lift"
                           else column(f"_cs{c.column}", f"b{c.column}"))
        cols = [column(x, "a") for x in dim_names]
        exprs = [(m, out_rnd.r(ir)) for m, ir in zip(measures, outer)]
        cols += [exp.alias_(e, m.out) for m, e in exprs]
        sel = exp.select(*cols).from_(exp.alias_(exp.to_table("rk1"), "a", table=True))
        for j, n in exact.values():
            part = [d for d in dims if (d.table, d.column) != (n.col.table, n.col.column)]
            on = self._and([self._key_eq(column(d.out, "a"), column(d.out, f"b{j}")) for d in part]
                           + [exp.EQ(this=column(f"_rn{j}", f"b{j}"), expression=column(f"_k{j}", "a"))])
            sel = sel.join(exp.alias_(exp.to_table("rk1"), f"b{j}", table=True), on=on, join_type="left")
        if dims and all(can_be_null(m.ir) for m in measures):
            sel = sel.where(_or([not_null(e.copy()) for _, e in exprs]))
        order = self._order(sorts, lambda d, sort_key=False: column(
            d.sort_out if sort_key and d.sort_out else d.out, "a"), lambda m: column(m.out))
        return sel, [("rk0", rows_sel), ("rk1", rk1)], order

    def _over_ctes(self, measures, dims, filters, ctes, agg_cols, al: _Aliases, plan: QueryPlan):
        """Two CTEs per rolling / to-date value (OverValues):
          v<j>: the measure grouped by the visual's columns it keeps and by the iterated column (`ov_value`),
                without the filters each per-value evaluation replaces;
          o<j>: each visual cell (the CTE that holds the cell's own MAX(col) ...) joined to the values in range,
                combined with the iterator's function (AVG for AVERAGEX ...).
        Returns ([(name, select)], [(o name, keys)], {repr(node): (o name, column)})."""
        overs = {}
        for m in measures:
            for x in walk(m.ir):
                if isinstance(x, OverValues):
                    overs.setdefault(repr(x), x)
        keys_of = {name: inf["keys"] for name, _, inf, _ in ctes}
        out, joins, cols = [], [], {}
        for j, ov in enumerate(overs.values(), start=1):
            anchors = aggs_in(ov.cond) if ov.cond is not None else []
            homes = {agg_cols[repr(a)][0] for a in anchors if repr(a) in agg_cols}
            if anchors and (len(homes) != 1 or any(repr(a) not in agg_cols for a in anchors)):
                plan.reviews.append(f"the range of a rolling / to-date value over {ov.col.table}[{ov.col.column}] "
                                    f"mixes tables: check by hand")
                continue
            a_name = homes.pop() if homes else None
            cond_cols = _row_level_cols(ov.cond)
            grouped = {(d.table, d.column) for d in dims}
            if any(a.pred is not None and {(c.table, c.column) for c in cols_in(a.pred)} & grouped for a in anchors):
                # CALCULATE([LM], D[Year] = 2026) by Year: the filter replaces the row's Year, the CTE does not
                plan.reviews.append(f"a CALCULATE filter around a rolling / to-date value is on a column the visual "
                                    f"groups by: every row should show the filtered value, check by hand")
            t, reach = ov.table, self._reach(ov.table)
            kept = [d for d in dims if d.table in reach and not ov.drop.covers(d.table, d.column)]
            flt = []
            for f in filters:
                fcols = cols_in(f.ir)
                if not {c.table for c in fcols} <= reach:
                    continue
                covered = [c for c in fcols if ov.drop.covers(c.table, c.column)]
                if not covered:
                    flt.append(f)
                elif len(covered) < len(fcols):
                    plan.reviews.append(f"filter {f.text} is only partly replaced by the values of "
                                        f"{ov.col.table}[{ov.col.column}]: check by hand")
            needed = ({d.table for d in kept} | {c.table for f in flt for c in cols_in(f.ir)}
                      | {c.table for c in cols_in(ov.inner)} | {ov.col.table} | {c.table for c in ov.extra}
                      | {c.table for c in cond_cols}) & reach
            for d in dims:
                if ov.drop.covers(d.table, d.column) and d.sort_by and not ov.drop.covers(d.table, d.sort_by):
                    plan.reviews.append(f"{d.table}[{d.column}] is sorted by {d.sort_by}: Power BI also groups by "
                                        f"{d.sort_by}, so each value of a rolling / to-date measure keeps that filter; "
                                        f"check the value by hand")
            used = [(d.table, d.column) for d in dims] + [(d.table, d.sort_by) for d in dims if d.sort_by] \
                + [(c.table, c.column) for f in filters for c in cols_in(f.ir)]
            unsure = sorted({f"{t2}[{c2}]" for t2, c2 in used if t2 in ov.unsure and (t2, c2) != (ov.col.table, ov.col.column)
                             and (t2, c2) not in ov.safe})
            if unsure:
                plan.reviews.append(f"{', '.join(unsure)} filters the date table of a rolling / to-date value: Power "
                                    f"BI may keep or remove that filter for each date (it depends on the date table "
                                    f"settings), check the value in Power BI")
            # a count over no matching rows is 0 in SQL but BLANK in DAX, which AVERAGEX & co skip
            rnd = Renderer(self.dialect, col_fn=lambda c: column(c.column, al(c.table)),
                           agg_fn=lambda a: exp.Nullif(this=self._renderer(al).agg(a), expression=literal(0))
                           if a.func == "COUNT" else None)
            vname, oname = f"v{j}_{snake(t)}", f"o{j}_{snake(t)}"
            vcols = [exp.alias_(column(d.column, al(d.table)), d.out) if d.out != d.column
                     else column(d.column, al(d.table)) for d in kept]
            vcols += [exp.alias_(column(d.sort_by, al(d.table)), ident(d.sort_out)) for d in kept if d.sort_by]
            group = [column(d.column, al(d.table)) for d in kept] + [column(ov.col.column, al(ov.col.table))]
            group += [column(d.sort_by, al(d.table)) for d in kept if d.sort_by]
            vcols.append(exp.alias_(column(ov.col.column, al(ov.col.table)), "ov_value"))
            extra_of = {(c.table, c.column): f"ov_e{i}" for i, c in enumerate(ov.extra, start=1)}
            vcols += [exp.alias_(column(c.column, al(c.table)), extra_of[(c.table, c.column)]) for c in ov.extra]
            group += [column(c.column, al(c.table)) for c in ov.extra]
            row_cols = {}
            if ov.func == "SET":
                # the rows themselves (with the columns the measure and the condition read), so any measure
                # (distinct counts, ratios) is computed over exactly the rows that match the cell
                for c in list(cols_in(ov.inner)) + [c for c in cond_cols if c != ov.col]:
                    row_cols.setdefault((c.table, c.column), f"c{len(row_cols) + 1}")
                vcols += [exp.alias_(column(c, al(tb)), name) for (tb, c), name in row_cols.items()]
            else:
                if any(c != ov.col and (c.table, c.column) not in extra_of for c in cond_cols):
                    plan.reviews.append(f"the condition of a per-value measure over {ov.col.table}[{ov.col.column}] "
                                        f"reads other columns: check by hand")
                vcols.append(exp.alias_(rnd.r(ov.inner), "ov_x"))
            vsel = self._from(exp.select(*vcols), t, needed, al, plan)
            where = self._and([rnd.r(f.ir) for f in flt])
            if where is not None:
                vsel = vsel.where(where)
            if ov.func != "SET":
                vsel = vsel.group_by(*group)
            a_keys = keys_of[a_name] if a_name else []
            shared = [d for d in kept if d in a_keys]
            v_only = [d for d in kept if d not in a_keys]

            def v_col(c, ov=ov, vname=vname, extra_of=extra_of, row_cols=row_cols):
                if c == ov.col:
                    return column("ov_value", vname)
                key = (c.table, c.column)
                if key in extra_of:
                    return column(extra_of[key], vname)
                if key in row_cols:
                    return column(row_cols[key], vname)
                return column(c.column, al(c.table))
            crnd = Renderer(self.dialect, col_fn=v_col,
                            agg_fn=lambda a, a_name=a_name: column(agg_cols[repr(a)][1], a_name)
                            if repr(a) in agg_cols else None)
            on = self._and([self._key_eq(column(d.out, a_name), column(d.out, vname)) for d in shared]
                           + ([crnd.r(ov.cond)] if ov.cond is not None else []))
            if ov.func == "SET":
                combined = Renderer(self.dialect, col_fn=lambda c, rc=row_cols, vname=vname:
                                    column(rc[(c.table, c.column)], vname)).r(ov.inner)
            else:
                x = column("ov_x", vname)
                combined = exp.Count(this=x) if ov.func == "COUNT" else {
                    "SUM": exp.Sum, "AVG": exp.Avg, "MIN": exp.Min, "MAX": exp.Max, "MEDIAN": exp.Median}[ov.func](this=x)
            def okeys_of(src):
                return ([column(d.out, src) for d in a_keys] + [column(d.sort_out, src) for d in a_keys if d.sort_by]
                        + [column(d.out, vname) for d in v_only] + [column(d.sort_out, vname) for d in v_only if d.sort_by])
            if a_name is None:
                # no value of the cell picks the values: each row combines its own groups (SUMMARIZE / VALUES)
                okeys = okeys_of(vname)
                osel = exp.select(*okeys, exp.alias_(combined, "ov_result")).from_(exp.to_table(vname))
                if ov.cond is not None:
                    osel = osel.where(crnd.r(ov.cond))
                if okeys:
                    osel = osel.group_by(*[x.copy() for x in okeys])
                out += [(vname, vsel), (oname, osel)]
            elif ov.func == "SET" and ov.shift is not None:
                # DATEADD moves EACH date of the cell (not the range from the first to the last date):
                #   d<j>: the cell's dates;  s<j>: each moved k months (a month end: to the end of the target
                #   month), DISTINCT so two dates landing on the same day count once;  o<j>: the rows on them
                dt, dc, k = ov.col.table, ov.col.column, ov.shift
                dname, sname = f"d{j}_{snake(dt)}", f"s{j}_{snake(dt)}"
                a_inf = next(inf for name, _, inf, _ in ctes if name == a_name)
                cell_pred = anchors[0].pred
                key_cols = [(d.column, d.out, d.table) for d in a_keys] + \
                    [(d.sort_by, d.sort_out, d.table) for d in a_keys if d.sort_by]
                dneeded = ({tb for _, _, tb in key_cols} | {c.table for f in a_inf["filters"] for c in cols_in(f.ir)}
                           | {c.table for c in cols_in(cell_pred)}) & self._reach(dt)
                dsel = self._from(exp.select(*[exp.alias_(column(c, al(tb)), ident(o)) for c, o, tb in key_cols],
                                             exp.alias_(column(dc, al(dt)), "cell_date")).distinct(),
                                  dt, dneeded, al, plan)
                dwhere = self._and([rnd.r(f.ir) for f in a_inf["filters"]]
                                   + ([rnd.r(cell_pred)] if cell_pred is not None else []))
                if dwhere is not None:
                    dsel = dsel.where(dwhere)
                drnd = Renderer(self.dialect, col_fn=lambda c, dname=dname: column(c.column, dname))
                cell = Col(dname, "cell_date")
                outs = [o for _, o, _ in key_cols]
                moved = exp.select(*[column(o, dname) for o in outs],
                                   exp.alias_(drnd.r(Fn("EDATE", (cell, Lit(k)))), "shifted")).from_(exp.to_table(dname))
                rest = exp.And(this=exp.And(this=exp.EQ(this=column("cell_date", dname),
                                                        expression=drnd.r(Fn("EOMONTH", (cell, Lit(0))))),
                                            expression=exp.GT(this=column(dc, "dt_all"),
                                                              expression=drnd.r(Fn("EDATE", (cell, Lit(k)))))),
                               expression=exp.LTE(this=column(dc, "dt_all"),
                                                  expression=drnd.r(Fn("EOMONTH", (cell, Lit(k))))))
                month_end = exp.select(*[column(o, dname) for o in outs],
                                       exp.alias_(column(dc, "dt_all"), "shifted")).from_(exp.to_table(dname)) \
                    .join(table_ref(self.naming.view(dt), "dt_all"), on=rest)
                ssel = exp.union(moved, month_end, distinct=True)
                on = self._and([exp.EQ(this=column("ov_value", vname), expression=column("shifted", sname))]
                               + [self._key_eq(column(d.out, sname), column(d.out, vname)) for d in shared])
                okeys = okeys_of(sname)
                osel = exp.select(*okeys, exp.alias_(combined, "ov_result")).from_(exp.to_table(sname)) \
                    .join(exp.to_table(vname), on=on)
                if okeys:
                    osel = osel.group_by(*[x.copy() for x in okeys])
                out += [(dname, dsel), (sname, ssel), (vname, vsel), (oname, osel)]
            else:
                okeys = okeys_of(a_name)
                osel = exp.select(*okeys, exp.alias_(combined, "ov_result")).from_(exp.to_table(a_name)) \
                    .join(exp.to_table(vname), on=on)
                if okeys:
                    osel = osel.group_by(*[x.copy() for x in okeys])
                out += [(vname, vsel), (oname, osel)]
            joins.append((oname, list(a_keys) + v_only))
            cols[repr(ov)] = (oname, "ov_result")
            if ov.func == "SET":
                plan.notes.append(f"{oname}: for each row, the measure over the {t} rows of {vname} whose "
                                  f"{ov.col.table}[{ov.col.column}] is in the row's shifted date range (without "
                                  f"filters on {ov.drop.fields()}).")
            else:
                plan.notes.append(f"{oname}: for each row, the values of {ov.col.table}[{ov.col.column}] in range "
                                  f"(from {vname}, grouped by {ov.col.column} without filters on "
                                  f"{ov.drop.fields()}), combined with {ov.func}.")
        return out, joins, cols

    # ---- no measures: distinct list (slicers) -------------------------------------------------------------
    def _distinct(self, dims, filters, sorts, plan: QueryPlan) -> QueryPlan:
        if not dims:
            return plan
        tables = {d.table for d in dims}
        base = next((t for t in [d.table for d in dims] if tables <= self._reach(t)), dims[0].table)
        reach = self._reach(base)
        al = _Aliases()
        al(base)
        rnd = self._renderer(al)
        flt = [f for f in filters if {c.table for c in cols_in(f.ir)} <= reach]
        cols, keys = [], []
        for d in dims:
            cols.append(column(d.column, al(d.table)))
            if d.sort_by:
                cols.append(column(d.sort_by, al(d.table)))
        needed = (tables | {c.table for f in flt for c in cols_in(f.ir)}) & reach
        sel = self._from(exp.select(*cols).distinct(), base, needed, al, plan)
        where = self._and([rnd.r(f.ir) for f in flt])
        if where is not None:
            sel = sel.where(where)
        order = self._order(sorts, lambda d, sort_key=False: column(d.sort_by if sort_key and d.sort_by else d.column,
                                                                     al(d.table)), lambda m: None)
        if not order:
            order = [self.ordered(column(d.sort_by or d.column, al(d.table))) for d in dims]
        sel = sel.order_by(*order)
        plan.form = "distinct"
        plan.sql = sel.sql(dialect=self.dialect, pretty=True)
        return plan

    # ---- measures without aggregates (constants, filter-independent values) -------------------------------
    def _constant(self, dims, measures, filters, sorts, plan: QueryPlan) -> QueryPlan:
        al = _Aliases()
        rnd = self._renderer(al)
        cols = [exp.alias_(rnd.r(m.ir), m.out) for m in measures]
        sel = exp.select(*cols)
        if dims:
            # No measure is ever blank here, so Power BI shows every combination: the cross join of each
            # table's own distinct values (filtered by what reaches that table).
            by_table: dict[str, list] = {}
            for d in dims:
                by_table.setdefault(d.table, []).append(d)
            members = [(f"m{i}_{snake(t)}", t, self._members(t, ds, filters, plan))
                       for i, (t, ds) in enumerate(by_table.items(), start=1)]
            src = {t: name for name, t, _ in members}
            dim_cols = []
            for d in dims:
                dim_cols.append(column(d.out, src[d.table]))
                if d.sort_by:
                    dim_cols.append(column(d.sort_out, src[d.table]))
            sel = exp.select(*dim_cols, *cols).from_(exp.to_table(members[0][0]))
            for name, _, _ in members[1:]:
                sel = sel.join(exp.to_table(name), join_type="cross")
            if all(can_be_null(m.ir) for m in measures):
                # Power BI drops rows where every measure is blank; the values are constant here, so the
                # database can decide this once instead of building the whole cross join
                sel = sel.where(_or([not_null(c.this.copy()) for c in cols]))
            order = self._order(sorts, lambda d, sort_key=False: column(
                d.sort_out if sort_key and d.sort_out else d.out, src[d.table]), lambda m: column(m.out))
            if order:
                sel = sel.order_by(*order)
            for name, _, m_sel in members:
                sel = sel.with_(name, as_=m_sel)
        plan.form = "constant"
        plan.sql = sel.sql(dialect=self.dialect, pretty=True)
        return plan


def can_be_null(n) -> bool:
    """Can this measure be NULL for a group that has rows? (COUNT and COALESCE-based results cannot.)"""
    if isinstance(n, Lit):
        return n.value is None
    if isinstance(n, (Null, Review, SafeDiv)):
        return True
    if isinstance(n, Agg):
        return n.func != "COUNT"
    if isinstance(n, BlankArith):
        return False
    if isinstance(n, Fn):
        if n.name == "COALESCE":
            return all(can_be_null(a) for a in n.args)
        return any(can_be_null(a) for a in n.args)
    if isinstance(n, Bin):
        return can_be_null(n.left) or can_be_null(n.right)
    if isinstance(n, Un):
        return can_be_null(n.x)
    if isinstance(n, Case):
        return n.default is None or isinstance(n.default, Null) or any(can_be_null(v) for _, v in n.whens) \
            or can_be_null(n.default)
    if isinstance(n, Scalar):
        return can_be_null(n.expr)
    return True


def _exact_running(measures) -> list:
    """Running totals of SUMX(TOPN(rank, ..., tie-break)) in these measures (they need the ranked layers)."""
    out = []
    for m in measures:
        for x in walk(m.ir):
            if isinstance(x, OverRows) and x.tie is not None and x not in out:
                out.append(x)
    return out


def _lift(node, targets: dict, hidden: list):
    """The measure with each exact running total replaced by Col("__rs", j) and every part that does not contain
    one replaced by Col("__lift", name) (its expression goes to `hidden` as (name, ir), computed on the rows)."""
    from .ir import IR_TYPES
    if isinstance(node, OverRows) and repr(node) in targets:
        return Col("__rs", str(targets[repr(node)]))
    if not any(isinstance(x, OverRows) and repr(x) in targets for x in walk(node)) and not is_boolean(node):
        if isinstance(node, (Lit, Null)):
            return node
        name = f"_p{len(hidden) + 1}"
        hidden.append((name, node))
        return Col("__lift", name)
    changes = {}
    for f in fields(node):
        v = getattr(node, f.name)
        if isinstance(v, IR_TYPES):
            changes[f.name] = _lift(v, targets, hidden)
        elif isinstance(v, tuple):
            changes[f.name] = tuple(tuple(_lift(x, targets, hidden) if isinstance(x, IR_TYPES) else x for x in item)
                                    if isinstance(item, tuple) else
                                    (_lift(item, targets, hidden) if isinstance(item, IR_TYPES) else item)
                                    for item in v)
    return replace(node, **changes)


def _row_level_cols(ir) -> list:
    """Columns read row by row (outside aggregates and separate values)."""
    if ir is None or isinstance(ir, (Agg, Scalar, OverValues, OverRows)):
        return []
    if isinstance(ir, Col):
        return [ir]
    from .ir import children
    out = []
    for c in children(ir):
        out += [x for x in _row_level_cols(c) if x not in out]
    return out


def _total_without_data(n) -> bool:
    """Can this measure have a value on a row that has no data of its own, because of a total that removes
    filters? DIVIDE([Total], [All Total]) cannot (blank numerator), [All Total] alone can."""
    from .ir import children
    if isinstance(n, Agg):
        return n.ignore is not None
    if isinstance(n, SafeDiv):
        return _total_without_data(n.num) or (n.alt is not None and _total_without_data(n.alt))
    if isinstance(n, Bin) and n.op in ("*", "/"):
        return _total_without_data(n.left) and _total_without_data(n.right)
    return any(_total_without_data(c) for c in children(n))


def _or(conds: list):
    out = None
    for c in conds:
        out = c if out is None else exp.Or(this=out, expression=c)
    return out
