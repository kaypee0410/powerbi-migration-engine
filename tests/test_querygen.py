"""The generated insight SQL must return what Power BI would show (checked on a tiny SQLite dataset)."""
import pytest

from conftest import sqlite_with_data
from pbi_insights.analyze.planner import Planner


@pytest.fixture()
def plans(report, model):
    return {p["id"]: p for p in Planner(report, model, dialect="sqlite").plan_report()}


def rows(plan):
    con = sqlite_with_data()
    return [tuple(r) for r in con.execute(plan["sql"]).fetchall()]


def test_ids_and_approaches(plans):
    assert list(plans) == ["MA-01", "MA-02", "MA-03", "MA-04", "MA-05", "MA-06"]
    assert plans["MA-01"]["approach"] == "Simple measures"
    assert plans["MA-02"]["approach"] == "Dimension dataset (Store)"
    assert plans["MA-03"]["approach"] == "Custom SQL dataset (mixed grain)"
    assert plans["MA-04"]["approach"] == "Filter control"
    assert plans["MA-05"]["approach"] == "Fixed KPI (ignores filters)"
    assert plans["MA-06"]["approach"] == "Needs review"


def test_simple_measures_by_region(plans):
    got = {r[0]: r[1:] for r in rows(plans["MA-01"])}
    assert got == {"East": (60.0, 5.0), "West": (7.0, 9.0)}


def test_dimension_count_does_not_count_fact_rows(plans):
    assert rows(plans["MA-02"]) == [(4,)]


def test_mixed_grain_is_not_double_counted(plans):
    got = {r[0]: round(r[1], 6) for r in rows(plans["MA-03"])}
    # TY / SUM(Store[Area]) per region; the area sum includes store 4, which has no sales
    assert got == {"East": round(60 / 300, 6), "West": round(7 / 120, 6)}


def test_slicer_lists_distinct_values(plans):
    assert sorted(rows(plans["MA-04"])) == [("East",), ("West",)]


def test_filter_all_is_a_fixed_number(plans):
    assert rows(plans["MA-05"]) == [(1,)]


def _unrelated_setup(model):
    """Store (dimension) plus a Calendar table that has no relationship to anything."""
    from pbi_insights.analyze.graph import RelGraph
    con = sqlite_with_data()
    con.execute("CREATE TABLE vw_calendar (Month TEXT)")
    con.executemany("INSERT INTO vw_calendar VALUES (?)", [("Jan",), ("Feb",)])
    return RelGraph(model["relationships"]), con


def test_unrelated_dimension_without_aggregates_is_cross_joined(model):
    # Power BI shows every Month for every Region/Size row (columns of different tables are cross joined);
    # Region/Size keep only the combinations that exist in Store
    from pbi_insights.analyze.ir import Lit, Review
    from pbi_insights.analyze.querygen import Dim, MeasureSpec, QueryBuilder
    graph, con = _unrelated_setup(model)
    qb = QueryBuilder(graph, dialect="sqlite")
    dims = lambda: [Dim("Calendar", "Month", "Month"), Dim("Store", "Region", "Region"),  # noqa: E731
                    Dim("Store", "Size", "Size")]
    plan = qb.build(dims(), [MeasureSpec("One", "one", Lit(1))], [], [])
    got = con.execute(plan.sql).fetchall()          # used to fail: Calendar selected but never joined
    assert sorted(got) == sorted((mo, r, s, 1) for mo in ("Jan", "Feb")
                                 for r, s in (("East", "Big"), ("East", "Small"), ("West", "Small")))
    # a blank (untranslated) measure: Power BI drops rows where every measure is blank
    plan = qb.build(dims(), [MeasureSpec("M", "m", Review("not translated"))], [], [])
    assert con.execute(plan.sql).fetchall() == []


def test_constant_measure_shows_every_combination_and_respects_filters(model):
    from pbi_insights.analyze.ir import Bin, Col, Lit
    from pbi_insights.analyze.querygen import Dim, FilterSpec, MeasureSpec, QueryBuilder, SortSpec
    graph, con = _unrelated_setup(model)
    region, scenario = Dim("Store", "Region", "Region"), Dim("Sales", "Scenario", "Scenario")
    qb = QueryBuilder(graph, dialect="sqlite")
    plan = qb.build([region, scenario], [MeasureSpec("One", "one", Lit(1))], [], [SortSpec("dim", region)])
    got = con.execute(plan.sql).fetchall()
    assert [r[0] for r in got] == ["East", "East", "West", "West"]          # sorted by Region
    assert sorted(got) == [("East", 1, 1), ("East", 2, 1), ("West", 1, 1), ("West", 2, 1)]
    east = FilterSpec("Store", "Region", Bin("=", Col("Store", "Region"), Lit("East")), "Region = East")
    region, scenario = Dim("Store", "Region", "Region"), Dim("Sales", "Scenario", "Scenario")
    plan = qb.build([region, scenario], [MeasureSpec("One", "one", Lit(1))], [east], [])
    # the Region filter limits Store, and also Sales (Sales looks up Store), never the other way round
    assert sorted(con.execute(plan.sql).fetchall()) == [("East", 1, 1), ("East", 2, 1)]
    assert not plan.reviews


def test_unrelated_dimension_in_multi_grain_query_repeats_the_measure(model):
    from pbi_insights.analyze.ir import Agg, Col, SafeDiv
    from pbi_insights.analyze.querygen import Dim, MeasureSpec, QueryBuilder, SortSpec
    graph, con = _unrelated_setup(model)
    month, region = Dim("Calendar", "Month", "Month"), Dim("Store", "Region", "Region")
    per_area = SafeDiv(Agg("SUM", Col("Sales", "Amount"), "Sales"), Agg("SUM", Col("Store", "Area"), "Store"))
    plan = QueryBuilder(graph, dialect="sqlite").build(
        [region, month], [MeasureSpec("Per Area", "per_area", per_area)], [], [SortSpec("dim", month)])
    assert plan.form == "multi-grain"
    got = sorted((r[0], r[1], round(r[2], 6)) for r in con.execute(plan.sql).fetchall())
    assert got == sorted((r, mo, round(v, 6)) for r, v in (("East", 65 / 300), ("West", 16 / 120))
                         for mo in ("Jan", "Feb"))
    assert not any("Calendar" in r for r in plan.reviews)


# ---- ALL / REMOVEFILTERS / ALLSELECTED / ALLEXCEPT: totals at a coarser grain -------------------------------
TOTALS = {
    "All Scenarios": "CALCULATE([Total], ALL(Sales[Scenario]))",
    "Selected Scenarios": "CALCULATE([Total], ALLSELECTED(Sales[Scenario]))",
    "Region Share": "DIVIDE([Total], CALCULATE([Total], REMOVEFILTERS(Store[Region])))",
    "Share Of All": "DIVIDE([Total], CALCULATE([Total], ALL(Sales)))",
    "Stores All Scenarios": "CALCULATE(DISTINCTCOUNT(Sales[StoreID]), ALL(Sales[Scenario]))",
    "Region Total": "CALCULATE([Total], ALLEXCEPT(Store, Store[Region]))",
}


def _totals(model, dims, names, filters=(), extra=None, reviews_ok=False, sales_rows=()):
    """Run measures through the translator and the query builder on the SQLite sample."""
    from pbi_insights.analyze.dax_translate import ModelIndex, Translator
    from pbi_insights.analyze.graph import RelGraph
    from pbi_insights.analyze.querygen import Dim, MeasureSpec, QueryBuilder, SortSpec
    model["measures"] += [{"table": "Sales", "name": n, "dax": d} for n, d in {**TOTALS, **(extra or {})}.items()]
    graph = RelGraph(model["relationships"])
    tr = Translator(ModelIndex(model), graph)
    specs = []
    for n in names:
        t = tr.measure(n)
        assert not t.reviews, (n, t.reviews)
        specs.append(MeasureSpec(n, "", t.ir))
    ds = [Dim(t, c, c) for t, c in dims]
    plan = QueryBuilder(graph, dialect="sqlite").build(ds, specs, list(filters), [SortSpec("dim", d) for d in ds])
    if reviews_ok:
        return plan, None
    assert not plan.reviews, plan.reviews
    con = sqlite_with_data()
    con.executemany("INSERT INTO vw_sales VALUES (?, ?, ?, '2026-01-15 00:00:00')", sales_rows)
    return plan, [tuple(round(x, 6) if isinstance(x, float) else x for x in r) for r in con.execute(plan.sql).fetchall()]


def _scenario_is_1():
    from pbi_insights.analyze.ir import Bin, Col, Lit
    from pbi_insights.analyze.querygen import FilterSpec
    return FilterSpec("Sales", "Scenario", Bin("=", Col("Sales", "Scenario"), Lit(1)), "Scenario = 1")


def test_all_on_a_grouped_column_is_a_window_total(model):
    # CALCULATE([Total], ALL(Sales[Scenario])): per region, the total across every scenario
    plan, got = _totals(model, [("Store", "Region"), ("Sales", "Scenario")], ["Total", "All Scenarios"])
    assert plan.form == "single" and "OVER (PARTITION BY" in plan.sql
    assert got == [("East", 1, 60.0, 65.0), ("East", 2, 5.0, 65.0), ("West", 1, 7.0, 16.0), ("West", 2, 9.0, 16.0)]


def test_total_alone_still_lists_the_visual_rows(model):
    plan, got = _totals(model, [("Sales", "Scenario")], ["All Scenarios"])
    assert got == [(1, 81.0), (2, 81.0)]


def test_all_ignores_a_filter_on_the_removed_column(model):
    # the Scenario = 1 filter limits the rows, but ALL(Sales[Scenario]) ignores it in the total
    plan, got = _totals(model, [("Store", "Region"), ("Sales", "Scenario")], ["Total", "All Scenarios"],
                        [_scenario_is_1()])
    assert "_total" in plan.sql
    assert got == [("East", 1, 60.0, 65.0), ("West", 1, 7.0, 16.0)]


def test_allselected_keeps_the_filter(model):
    plan, got = _totals(model, [("Store", "Region"), ("Sales", "Scenario")], ["Total", "Selected Scenarios"],
                        [_scenario_is_1()])
    assert got == [("East", 1, 60.0, 60.0), ("West", 1, 7.0, 7.0)]


def test_removefilters_on_a_dimension_column_gives_the_share(model):
    plan, got = _totals(model, [("Store", "Region")], ["Region Share"])
    assert got == [("East", round(65 / 81, 6)), ("West", round(16 / 81, 6))]


def test_all_on_the_fact_table_is_a_fixed_total(model):
    plan, got = _totals(model, [("Store", "Region")], ["Share Of All"], [_scenario_is_1()])
    assert got == [("East", round(60 / 81, 6)), ("West", round(7 / 81, 6))]


def test_distinct_count_total_gets_its_own_cte(model):
    # COUNT(DISTINCT) does not add up across groups: no window, a separate total
    plan, got = _totals(model, [("Sales", "Scenario")], ["Stores All Scenarios"])
    assert plan.form == "multi-grain"
    assert got == [(1, 3), (2, 3)]


def test_allexcept_keeps_only_the_listed_column(model):
    # Store sizes: 1 Small, 2 Big, 3 Small: the total per region ignores Size
    plan, got = _totals(model, [("Store", "Region"), ("Store", "Size")], ["Total", "Region Total"])
    assert got == [("East", "Big", 30.0, 65.0), ("East", "Small", 35.0, 65.0), ("West", "Small", 16.0, 16.0)]


def test_removal_that_changes_nothing_in_the_visual_is_a_plain_aggregate(model):
    plan, got = _totals(model, [("Store", "Region")], ["All Scenarios"])
    assert "OVER" not in plan.sql and got == [("East", 65.0), ("West", 16.0)]


def test_all_on_a_dimension_table_keeps_the_other_dimensions(model):
    # ALL(Store) removes Region but not Scenario: per scenario, the total over every store
    TOTALS["All Stores"] = "CALCULATE([Total], ALL(Store))"
    try:
        plan, got = _totals(model, [("Store", "Region"), ("Sales", "Scenario")], ["All Stores"])
    finally:
        del TOTALS["All Stores"]
    assert got == [("East", 1, 67.0), ("East", 2, 14.0), ("West", 1, 67.0), ("West", 2, 14.0)]


def test_total_cte_rows_keep_only_existing_combinations_of_one_table(model):
    # a distinct count cannot be a window: it gets its own CTE by Region. Size comes from Store with Region,
    # so the rows are the (Region, Size) pairs that exist in Store, not every Region x every Size
    TOTALS["Stores In Region"] = "CALCULATE(DISTINCTCOUNT(Sales[StoreID]), ALLEXCEPT(Store, Store[Region]))"
    try:
        plan, got = _totals(model, [("Store", "Region"), ("Store", "Size")], ["Stores In Region"])
    finally:
        del TOTALS["Stores In Region"]
    assert plan.form == "multi-grain"
    assert got == [("East", "Big", 2), ("East", "Small", 2), ("West", "Small", 1)]


def _store_filter(column, *values):
    from pbi_insights.analyze.ir import Col, InList, Lit
    from pbi_insights.analyze.querygen import FilterSpec
    return FilterSpec("Store", column, InList(Col("Store", column), tuple(Lit(v) for v in values)),
                      f"{column} in {values}")


def test_filter_on_a_table_survives_all_on_one_of_its_columns(model):
    # FILTER(Store, Region = "East") filters every Store column: ALL(Store[Region]) inside removes only Region,
    # StoreID / Area / Size still pick the East stores (65, not 81)
    extra = {"All Regions": "CALCULATE([Total], ALL(Store[Region]))",
             "East Stores All Regions": 'CALCULATE([All Regions], FILTER(Store, Store[Region] = "East"))',
             "West": 'CALCULATE([Total], Store[Region] = "West")',
             "West In East Stores": 'CALCULATE([West], FILTER(Store, Store[Region] = "East"))'}
    assert _totals(model, [], ["East Stores All Regions"], extra=extra)[1] == [(65.0,)]
    # a boolean filter does not replace a FILTER(table) either: no store is both, so the value is blank
    assert _totals(model, [], ["West In East Stores"], extra=extra)[1] == [(None,)]


def test_grand_total_alone_on_a_visual_with_rows_is_valid_sql(model):
    plan, got = _totals(model, [("Store", "Region")], ["Grand"], extra={"Grand": "CALCULATE([Total], ALL(Sales))"})
    assert got == [("East", 81.0), ("West", 81.0)]


def test_allselected_inside_a_grand_total_needs_review(model):
    from pbi_insights.analyze.dax_translate import ModelIndex, Translator
    model["measures"] += [{"table": "Sales", "name": n, "dax": d} for n, d in {
        "Sel": "CALCULATE([Total], ALLSELECTED(Sales[Scenario]))", "Sel All": "CALCULATE([Sel], ALL(Sales))"}.items()]
    from pbi_insights.analyze.graph import RelGraph
    t = Translator(ModelIndex(model), RelGraph(model["relationships"])).measure("Sel All")
    assert any("ALLSELECTED" in r for r in t.reviews)


def test_totals_are_labelled_and_kept_for_slicers_without_a_selection(model):
    from pbi_insights.analyze.dax_translate import ModelIndex, Translator
    from pbi_insights.analyze.graph import RelGraph
    from pbi_insights.analyze.querygen import Dim, MeasureSpec, QueryBuilder
    plan, _ = _totals(model, [("Store", "Region"), ("Sales", "Scenario")], ["Total", "All Scenarios"])
    assert plan.totals
    # REMOVEFILTERS(Store[Region]) changes nothing as saved on a card, but a user can still pick a Region
    # in the slicer: keep the total's own SQL so the share stays right then
    graph = RelGraph(model["relationships"])
    ir = Translator(ModelIndex(model), graph).measure("Region Share").ir
    plan = QueryBuilder(graph, dialect="sqlite").build([], [MeasureSpec("Region Share", "", ir)], [], [],
                                                       filterable=[("Store", "Region")])
    assert plan.totals


def test_removing_one_of_two_filters_on_a_table_needs_review(model):
    # Power BI narrows Region = West and Size in (Small, Big) to existing pairs (West only has Small) before
    # ALL(Store[Region]) removes Region, so the total is over Small stores; the SQL cannot see that
    plan, _ = _totals(model, [], ["All Regions"], [_store_filter("Region", "West"), _store_filter("Size", "Small", "Big")],
                      extra={"All Regions": "CALCULATE([Total], ALL(Store[Region]))"}, reviews_ok=True)
    assert any("same table" in r for r in plan.reviews)


# ---- iterators over a column's values: rolling windows and period-to-date --------------------------------------
ROLLING = ("VAR cur = MAX(Sales[Scenario]) "
           "VAR prev = FILTER(ALL(Sales[Scenario]), Sales[Scenario] >= cur - 1 && Sales[Scenario] <= cur) "
           "RETURN AVERAGEX(prev, CALCULATE(SUM(Sales[Amount])))")


def test_rolling_average_over_a_column_by_its_own_values(model):
    # totals: scenario 1 = 67, scenario 2 = 14. The window for 2 is {1, 2}: (67 + 14) / 2
    plan, got = _totals(model, [("Sales", "Scenario")], ["Rolling"], extra={"Rolling": ROLLING})
    assert plan.over and got == [(1, 67.0), (2, 40.5)]


def test_rolling_average_keeps_the_other_columns(model):
    plan, got = _totals(model, [("Store", "Region"), ("Sales", "Scenario")], ["Total", "Rolling"],
                        extra={"Rolling": ROLLING})
    assert got == [("East", 1, 60.0, 60.0), ("East", 2, 5.0, 32.5), ("West", 1, 7.0, 7.0), ("West", 2, 9.0, 8.0)]


def test_rolling_average_ignores_a_filter_on_the_iterated_column(model):
    # Scenario = 2 sets the current value; the window still reads scenario 1 (FILTER(ALL(...)))
    from pbi_insights.analyze.ir import Bin, Col, Lit
    from pbi_insights.analyze.querygen import FilterSpec
    two = FilterSpec("Sales", "Scenario", Bin("=", Col("Sales", "Scenario"), Lit(2)), "Scenario = 2")
    assert _totals(model, [], ["Rolling"], [two], extra={"Rolling": ROLLING})[1] == [(40.5,)]
    assert _totals(model, [("Store", "Region")], ["Rolling"], [two], extra={"Rolling": ROLLING})[1] == \
        [("East", 32.5), ("West", 8.0)]


def _ytd(model, dims, dax="AVERAGEX(DATESYTD(Calendar[Date]), [Total])", sales_days=None, names=("YTD Avg",),
         cal_end=None, translated=True, cal_start=None, filters=(), cross="Single", month_sort=None):
    """Calendar (Dec 2025 - Mar 2026, Year = YEAR([Date]) as a calculated column, Month a plain column) related to
    Sales[Day]; returns (plan, rows) of the measure by `dims` on SQLite."""
    from datetime import date, timedelta
    from pbi_insights.analyze.dax_translate import ModelIndex, Translator
    from pbi_insights.analyze.graph import RelGraph
    from pbi_insights.analyze.querygen import Dim, MeasureSpec, QueryBuilder, SortSpec
    model["tables"].append({"name": "Calendar", "hidden": False, "calculated": False})
    model["columns"] += [{"table": "Calendar", "column": c, "data_type": t, "dax": x,
                          "sort_by": month_sort if c == "Month" else None}
                         for c, t, x in (("Date", "Date/time", None), ("Year", "Whole number", "YEAR([Date])"),
                                         ("Month", "Whole number", None), ("Order", "Whole number", None))]
    model["relationships"].append({"from_table": "Sales", "from_column": "Day", "to_table": "Calendar",
                                   "to_column": "Date", "from_cardinality": "many", "to_cardinality": "one",
                                   "cross_filter": cross, "active": True, "auto_date": False})
    model["measures"].append({"table": "Sales", "name": "YTD Avg", "dax": dax})
    graph = RelGraph(model["relationships"])
    tr = Translator(ModelIndex(model), graph)
    if not translated:
        return tr.measure("YTD Avg"), None, None
    specs = []
    for n in names:
        t = tr.measure(n)
        assert not t.reviews, t.reviews
        specs.append(MeasureSpec(n, "", t.ir))
    ds = [Dim(tb, c, c, sort_by=month_sort if (tb, c) == ("Calendar", "Month") else None) for tb, c in dims]
    plan = QueryBuilder(graph, dialect="sqlite").build(ds, specs, list(filters), [SortSpec("dim", d) for d in ds])
    con = sqlite_with_data()
    days = sales_days or ["2026-01-15", "2026-02-10", "2026-02-20", "2026-03-05", "2025-12-01", "2026-03-20"]
    con.execute("DELETE FROM vw_sales")
    con.executemany("INSERT INTO vw_sales VALUES (?, ?, ?, ?)",
                    [(s, sc, a, f"{d} 00:00:00") for (s, sc, a), d in zip(conftest_sales(), days)])
    con.execute('CREATE TABLE vw_calendar (Date TEXT, Year INTEGER, Month INTEGER, "Order" INTEGER)')
    d, rows = cal_start or date(2025, 12, 1), []
    while d <= (cal_end or date(2026, 3, 31)):
        rows.append((f"{d} 00:00:00", d.year, d.month, d.month))
        d += timedelta(days=1)
    con.executemany("INSERT INTO vw_calendar VALUES (?, ?, ?, ?)", rows)
    return plan, [tuple(round(x, 6) if isinstance(x, float) else x for x in r) for r in con.execute(plan.sql).fetchall()]


def test_year_to_date_average_by_year(model):
    # AVERAGEX(DATESYTD(Calendar[Date]), [Total]): the average daily total from 1 January to the year's last date.
    # A Year column that is YEAR([Date]) gives the same answer whether or not Power BI keeps its filter per date
    plan, got = _ytd(model, [("Calendar", "Year")])
    assert not plan.reviews, plan.reviews
    assert got == [(2025, 7.0), (2026, 14.8)]


def test_year_to_date_average_by_month_needs_review_but_runs(model):
    # by Month, the answer depends on whether Power BI keeps the Month filter for each date: flagged. The SQL
    # follows the "removes every filter on the date table" reading
    plan, got = _ytd(model, [("Calendar", "Year"), ("Calendar", "Month")])
    assert any("date table" in r for r in plan.reviews)
    assert got == [(2025, 12, 7.0), (2026, 1, 10.0), (2026, 2, round(35 / 3, 6)), (2026, 3, 14.8)]


def conftest_sales():
    from conftest import SALES_ROWS
    return SALES_ROWS


def _translate(model, **measures):
    from pbi_insights.analyze.dax_translate import ModelIndex, Translator
    from pbi_insights.analyze.graph import RelGraph
    model["measures"] += [{"table": "Sales", "name": n, "dax": d} for n, d in measures.items()]
    tr = Translator(ModelIndex(model), RelGraph(model["relationships"]))
    return {n: tr.measure(n) for n in measures}


def test_table_variable_under_another_calculate_needs_review(model):
    # DAX evaluates VAR t once, where it is defined; re-reading its DAX under CALCULATE(..., Scenario = 2) would
    # filter the table again
    t = _translate(model, X="VAR t = FILTER(Sales, Sales[Amount] > 8) RETURN CALCULATE(COUNTROWS(t), Sales[Scenario] = 2)")
    assert any("table variable" in r for r in t["X"].reviews)


def test_iterated_measure_that_is_not_blank_without_data_needs_review(model):
    # DAX averages a 0 for every value without data; the SQL only sees values with data
    t = _translate(model, Z="SUM(Sales[Amount]) + 0", R=ROLLING.replace("CALCULATE(SUM(Sales[Amount]))", "[Z]"))
    assert any("not blank where there is no data" in r for r in t["R"].reviews)


def test_iterated_count_is_blank_not_zero(model):
    # rows over 15: scenario 1 has 2 (20, 30), scenario 2 none (BLANK, skipped): the window for 2 is just 2
    rolling = ROLLING.replace("CALCULATE(SUM(Sales[Amount]))", "CALCULATE(COUNTROWS(Sales), Sales[Amount] > 15)")
    assert _totals(model, [("Sales", "Scenario")], ["R"], extra={"R": rolling})[1] == [(1, 2.0), (2, 2.0)]


def test_condition_with_calculate_inside_the_window_needs_review(model):
    t = _translate(model, R="VAR cur = MAX(Sales[Scenario]) RETURN AVERAGEX(FILTER(ALL(Sales[Scenario]), "
                            "CALCULATE(SUM(Sales[Amount])) > 20 && Sales[Scenario] <= cur), [Total])")
    assert any("CALCULATE or a measure in the FILTER condition" in r for r in t["R"].reviews)


def test_window_under_a_table_filter_needs_review(model):
    t = _translate(model, R=ROLLING, W="CALCULATE([R], FILTER(Sales, Sales[Amount] > 6))")
    assert any("FILTER(table" in r for r in t["W"].reviews)


def test_blank_member_joins_in_the_window(model):
    # store 9 is not in Store: its rows are the (Blank) region. Scenario 1 = 100, scenario 2 = 50
    plan, got = _totals(model, [("Store", "Region"), ("Sales", "Scenario")], ["R"], extra={"R": ROLLING},
                        sales_rows=[(9, 1, 100.0), (9, 2, 50.0)])
    assert (None, 1, 100.0) in got and (None, 2, 75.0) in got


def test_rows_with_only_a_to_date_value_are_kept(model):
    from datetime import date
    # April has no sales of its own, but its YTD average is 14.8
    plan, got = _ytd(model, [("Calendar", "Year"), ("Calendar", "Month")], names=("Total", "YTD Avg"),
                     cal_end=date(2026, 4, 30))
    assert (2026, 4, None, 14.8) in got


def test_date_arithmetic_in_a_window_needs_review(model):
    t, _, _ = _ytd(model, [], dax="VAR d = MAX(Calendar[Date]) RETURN AVERAGEX(FILTER(ALL(Calendar[Date]), "
                                  "Calendar[Date] > d - 40 && Calendar[Date] <= d), [Total])", translated=False)
    assert any("date arithmetic" in r for r in t.reviews)


def test_to_date_value_by_a_column_its_date_table_cannot_reach_still_runs(model):
    # Region is not on the calendar: the rows are Region x Month, the value joins through the region list.
    # March: 1 Jan - 31 Mar 2026; West's only sale in it is the 9 of 20 March
    plan, got = _ytd(model, [("Store", "Region"), ("Calendar", "Month")])
    assert got == [("East", 1, 10.0), ("East", 2, round(35 / 3, 6)), ("East", 3, 16.25), ("West", 3, 9.0),
                   ("West", 12, 7.0)]


def test_outer_filter_on_the_fact_does_not_reach_the_last_date(model):
    # Sales[StoreID] = 1 cannot filter Calendar, so the year's last date is still the calendar's
    plan, got = _ytd(model, [("Calendar", "Year")],
                     dax="CALCULATE(AVERAGEX(DATESYTD(Calendar[Date]), [Total]), Sales[StoreID] = 1)")
    assert not plan.reviews, plan.reviews
    assert got == [(2026, round(35 / 3, 6))]


# ---- RANKX and the Pareto pattern: windows over the visual's rows ---------------------------------------------
PARETO = {
    "Store Rank": "RANKX(ALLSELECTED(Store[StoreID]), [Total], , DESC, DENSE)",
    "Skip Rank": "RANKX(ALLSELECTED(Store[StoreID]), [Total])",
    # SKIP rank and no tie-break: TOPN keeps every row tied at the rank, which is the RANGE running sum exactly
    "Cum Pct": "VAR r = [Skip Rank] VAR T = ADDCOLUMNS(ALLSELECTED(Store[StoreID]), \"@Amt\", [Total]) "
               "VAR cum = SUMX(TOPN(r, T, [@Amt], DESC), [@Amt]) "
               "VAR tot = SUMX(T, [@Amt]) RETURN DIVIDE(cum, tot)",
    # the QI shape: a DENSE rank and a tie-break column keep exactly `rank` rows, which differs below a tie
    "Cum Pct Dense": "VAR r = [Store Rank] VAR T = ADDCOLUMNS(ALLSELECTED(Store[StoreID]), \"@Amt\", [Total]) "
                     "VAR cum = SUMX(TOPN(r, T, [@Amt], DESC, Store[StoreID], ASC), [@Amt]) "
                     "VAR tot = SUMX(T, [@Amt]) RETURN DIVIDE(cum, tot)",
}


def test_rankx_is_a_rank_over_the_rows(model):
    # store totals: 1 = 35, 2 = 30, 3 = 16 (store 4 has no sales)
    plan, got = _totals(model, [("Store", "StoreID")], ["Total", "Store Rank"], extra=PARETO)
    assert plan.ranked and "DENSE_RANK() OVER" in plan.sql
    assert got == [(1, 35.0, 1), (2, 30.0, 2), (3, 16.0, 3)]


def test_rankx_ranks_within_the_other_columns(model):
    plan, got = _totals(model, [("Store", "Region"), ("Store", "StoreID")], ["Store Rank"], extra=PARETO)
    assert got == [("East", 1, 1), ("East", 2, 2), ("West", 3, 1)]


def test_pareto_cumulative_share(model):
    plan, got = _totals(model, [("Store", "StoreID")], ["Total", "Cum Pct"], extra=PARETO)
    assert got == [(1, 35.0, round(35 / 81, 6)), (2, 30.0, round(65 / 81, 6)), (3, 16.0, 1.0)]


def test_pareto_with_a_dense_rank_and_a_tie_break_is_exact_with_ties(model):
    # one more sale puts stores 1 and 2 at 35 each (86 in all). Dense ranks: 1, 1, 2; TOPN keeps exactly that many
    # rows, ordered by the total then StoreID: store 1 -> 35, store 2 -> 35 (only the first row), store 3 -> 70
    extra = {**PARETO, "Cum Pct Skip TB": PARETO["Cum Pct Dense"].replace("[Store Rank]", "[Skip Rank]")}
    plan, got = _totals(model, [("Store", "StoreID")], ["Total", "Cum Pct Dense"], extra=extra,
                        sales_rows=[(2, 1, 5.0)])
    assert "ROW_NUMBER() OVER" in plan.sql
    assert got == [(1, 35.0, round(35 / 86, 6)), (2, 35.0, round(35 / 86, 6)), (3, 16.0, round(70 / 86, 6))]
    # skip ranks 1, 1, 3: store 3 keeps three rows, 86
    plan, got = _totals(model, [("Store", "StoreID")], ["Cum Pct Skip TB"], extra=extra, sales_rows=[(2, 1, 5.0)])
    assert got == [(1, round(35 / 86, 6)), (2, round(35 / 86, 6)), (3, 1.0)]


def test_pareto_with_a_dense_rank_and_a_tie_break_without_ties(model):
    plan, got = _totals(model, [("Store", "Region"), ("Store", "StoreID")], ["Cum Pct Dense"], extra=PARETO)
    # per region: East 35 / 65, 65 / 65; West 16 / 16
    assert got == [("East", 1, round(35 / 65, 6)), ("East", 2, 1.0), ("West", 3, 1.0)]


def test_pareto_dense_rank_without_a_tie_break_needs_review(model):
    t = _translate(model, **{**PARETO, "No TB": PARETO["Cum Pct Dense"].replace(", Store[StoreID], ASC", "")})
    assert any("without a tie-break" in r for r in t["No TB"].reviews)


def test_rank_cases_the_rows_cannot_reproduce_need_review(model):
    t = _translate(model, **{**PARETO, "Asc": "RANKX(ALLSELECTED(Store[StoreID]), [Total], , ASC)",
                             "Plus One": "RANKX(ALLSELECTED(Store[StoreID]), [Total] + 1)",
                             "Z": "SUM(Sales[Amount]) + 1", "Rank Z": "RANKX(ALLSELECTED(Store[StoreID]), [Z])",
                             "Filtered": "CALCULATE([Store Rank], Store[StoreID] = 3)",
                             "Rank Of Rank": "RANKX(ALLSELECTED(Store[StoreID]), [Store Rank])"})
    assert any("ascending" in r for r in t["Asc"].reviews)
    assert any("not blank where there is no data" in r for r in t["Rank Z"].reviews)
    assert any("CALCULATE filters" in r for r in t["Filtered"].reviews)
    assert any("itself a rank" in r for r in t["Rank Of Rank"].reviews)
    assert t["Plus One"].reviews        # [Total] + 1 is an expression, not a measure: no context transition


def test_rank_of_a_share_does_not_nest_windows(model):
    # the share's total is its own CTE (a window inside the rank's ORDER BY is invalid SQL)
    extra = {**PARETO, "Share": "DIVIDE([Total], CALCULATE([Total], ALLSELECTED(Store[StoreID])))",
             "Share Rank": "RANKX(ALLSELECTED(Store[StoreID]), [Share], , DESC, DENSE)"}
    plan, got = _totals(model, [("Store", "StoreID")], ["Share", "Share Rank"], extra=extra)
    assert got == [(1, round(35 / 81, 6), 1), (2, round(30 / 81, 6), 2), (3, round(16 / 81, 6), 3)]


def test_pareto_with_rolling_values_runs_in_the_cte_form(model):
    # the ranked measure is a rolling average (its own CTEs): the window sits in the final select
    extra = {**PARETO, "Rolling": ROLLING,
             "Rolling Rank": "RANKX(ALLSELECTED(Sales[Scenario]), [Rolling], , DESC, DENSE)"}
    plan, got = _totals(model, [("Sales", "Scenario")], ["Rolling", "Rolling Rank"], extra=extra)
    assert got == [(1, 67.0, 1), (2, 40.5, 2)]


def test_rankx_needs_review_when_it_cannot_be_a_window(model):
    from pbi_insights.analyze.ir import Bin, Col, Lit
    from pbi_insights.analyze.querygen import FilterSpec
    extra = {**PARETO, "All Rank": "RANKX(ALL(Store[StoreID]), [Total])",
             "Clash": "SUMX(ADDCOLUMNS(ALLSELECTED(Store[StoreID]), \"Total\", [TY]), [Total])"}
    # not grouped by the ranked column
    plan, _ = _totals(model, [("Store", "Region")], ["Store Rank"], extra=extra, reviews_ok=True)
    assert any("not grouped by" in r for r in plan.reviews)
    # ALL also ranks the stores a filter removes
    one_two = FilterSpec("Store", "StoreID", Bin("<", Col("Store", "StoreID"), Lit(3)), "StoreID < 3")
    plan, _ = _totals(model, [("Store", "StoreID")], ["All Rank"], [one_two], extra=extra, reviews_ok=True)
    assert any("ALL(Store[StoreID])" in r for r in plan.reviews)
    # [Total] in the row is the added column or the measure [Total]: ambiguous
    t = _translate(model, **{k: v for k, v in extra.items() if k == "Clash"})
    assert any("same name as the measure" in r for r in t["Clash"].reviews)


# ---- time intelligence as CALCULATE filters: the measure over the cell's shifted date range -------------------
# monthly totals: Feb 2025 = 9, Dec 2025 = 7, Jan 2026 = 10, Feb 2026 = 25, Mar 2026 = 30 (81 in all)
TI_DAYS = ["2026-01-15", "2026-02-10", "2026-02-20", "2026-03-05", "2025-12-01", "2025-02-20"]


def _ti(model, dims, dax, names=("Total", "YTD Avg"), days=TI_DAYS, **kw):
    from datetime import date
    return _ytd(model, dims, dax=dax, sales_days=days, names=names, cal_start=date(2025, 1, 1), **kw)


def test_dateadd_previous_month(model):
    plan, got = _ti(model, [("Calendar", "Year"), ("Calendar", "Month")],
                    "CALCULATE([Total], DATEADD(Calendar[Date], -1, MONTH))")
    assert not plan.reviews, plan.reviews
    assert [r for r in got if r[0] == 2026 or r[1] in (2, 3, 12)] == [
        (2025, 2, 9.0, None), (2025, 3, None, 9.0), (2025, 12, 7.0, None), (2026, 1, 10.0, 7.0), (2026, 2, 25.0, 10.0),
        (2026, 3, 30.0, 25.0)]


def test_same_period_last_year_and_ytd(model):
    plan, got = _ti(model, [("Calendar", "Year"), ("Calendar", "Month")],
                    "CALCULATE([Total], SAMEPERIODLASTYEAR(Calendar[Date]))")
    assert (2026, 2, 25.0, 9.0) in got and (2026, 3, 30.0, None) in got
    plan, got = _ti(model, [("Calendar", "Year"), ("Calendar", "Month")], "TOTALYTD([Total], Calendar[Date])")
    assert not plan.reviews, plan.reviews
    assert [r for r in got if r[1] in (12,) or r[0] == 2026] == [
        (2025, 12, 7.0, 16.0), (2026, 1, 10.0, 10.0), (2026, 2, 25.0, 35.0), (2026, 3, 30.0, 65.0)]


def test_dateadd_runs_to_the_end_of_the_target_month(model):
    # Feb 2026 ends on its last day, so +1 month is all of March, the 30th included
    days = ["2026-01-15", "2026-02-10", "2026-02-20", "2026-03-05", "2025-12-01", "2026-03-30"]
    plan, got = _ti(model, [("Calendar", "Year"), ("Calendar", "Month")],
                    "CALCULATE([Total], DATEADD(Calendar[Date], 1, MONTH))", days=days)
    assert (2026, 2, 25.0, 39.0) in got


def test_time_intelligence_on_a_card_shifts_the_whole_calendar(model):
    # no date on the visual: the cell's dates are the whole calendar (Jan 2025 - Mar 2026); a month back ends
    # on 28 Feb 2026, so March 2026 (30) drops out: 81 - 30
    plan, got = _ti(model, [], "CALCULATE([Total], DATEADD(Calendar[Date], -1, MONTH))", names=("YTD Avg",))
    assert got == [(51.0,)]


def test_time_intelligence_is_exact_for_distinct_counts(model):
    # the measure is computed over the rows in range, not added up per date
    plan, got = _ti(model, [("Calendar", "Year")],
                    "CALCULATE(DISTINCTCOUNT(Sales[StoreID]), DATEADD(Calendar[Date], -1, YEAR))", names=("YTD Avg",))
    assert got == [(2026, 1)]           # 2025 has stores 3 only (Feb and Dec 2025)


LM = "CALCULATE([Total], DATEADD(Calendar[Date], -1, MONTH))"


def test_dateadd_moves_each_date_not_the_range(model):
    # by Month alone, March is March 2025 + March 2026: last month is Feb 2025 + Feb 2026 = 9 + 25 (not every
    # month from Feb 2025 to Feb 2026)
    plan, got = _ti(model, [("Calendar", "Month")], LM)
    assert not plan.reviews, plan.reviews
    rows = {r[0]: r[1:] for r in got}
    assert rows[1] == (10.0, 7.0) and rows[2] == (34.0, 10.0) and rows[3] == (30.0, 34.0) and rows[12] == (7.0, None)


def test_rows_with_only_last_month_are_kept(model):
    # West sold 9 in Feb 2025 and nothing in Mar 2025: the March row still shows last month's 9
    plan, got = _ti(model, [("Store", "Region"), ("Calendar", "Year"), ("Calendar", "Month")], LM)
    assert ("West", 2025, 3, None, 9.0) in got


def test_time_intelligence_cases_that_need_review(model):
    for dax, words in (("CALCULATE([Total], KEEPFILTERS(DATEADD(Calendar[Date], -1, MONTH)))", "KEEPFILTERS"),
                       ("CALCULATE([Total] + 0, DATEADD(Calendar[Date], -1, MONTH))", "not blank")):
        t, _, _ = _ti(model, [], dax, translated=False)
        assert any(words in r for r in t.reviews), (dax, t.reviews)
        model["tables"] = [x for x in model["tables"] if x["name"] != "Calendar"]
        model["columns"] = [x for x in model["columns"] if x["table"] != "Calendar"]
        model["relationships"] = [x for x in model["relationships"] if x["to_table"] != "Calendar"]
        model["measures"] = [x for x in model["measures"] if x["name"] != "YTD Avg"]
    t, _, _ = _ti(model, [], LM, translated=False, cross="Both")
    assert any("two-way" in r for r in t.reviews)


def test_calculate_filter_next_to_dateadd_replaces_the_visual_filter(model):
    # the visual is filtered to store 3, but the measure asks for store 1: Power BI shows store 1's last month
    from pbi_insights.analyze.ir import Bin, Col, Lit
    from pbi_insights.analyze.querygen import FilterSpec
    store3 = FilterSpec("Sales", "StoreID", Bin("=", Col("Sales", "StoreID"), Lit(3)), "StoreID = 3")
    plan, got = _ti(model, [("Calendar", "Year"), ("Calendar", "Month")],
                    "CALCULATE([Total], DATEADD(Calendar[Date], -1, MONTH), Sales[StoreID] = 1)", filters=[store3])
    assert (2026, 2, None, 10.0) in got and (2026, 3, None, 25.0) in got and (2025, 2, 9.0, None) in got


def test_variable_from_outside_is_not_shifted(model):
    plan, got = _ti(model, [("Calendar", "Year")],
                    "VAR x = [Total] RETURN CALCULATE(x, DATEADD(Calendar[Date], -1, MONTH))")
    assert got == [(2025, 16.0, 16.0), (2026, 65.0, 65.0)]


def test_previousyear_works_from_the_last_date(model):
    # a card over Jan 2025 - Mar 2026: the last date is in 2026, so the previous year is 2025 (9 + 7)
    plan, got = _ti(model, [], "CALCULATE([Total], PREVIOUSYEAR(Calendar[Date]))", names=("YTD Avg",))
    assert got == [(16.0,)]


def test_filter_on_a_grouped_date_column_around_last_month_needs_review(model):
    model["measures"].append({"table": "Sales", "name": "LM", "dax": LM})
    plan, _ = _ti(model, [("Calendar", "Year")], "CALCULATE([LM], Calendar[Year] = 2026)")
    assert any("groups by" in r for r in plan.reviews)



def test_reserved_word_sort_column_is_quoted_in_every_cte(model):
    # Month sorted by a column named Order (a reserved word): every CTE that carries it must quote it
    plan, got = _ti(model, [("Calendar", "Year"), ("Calendar", "Month")], LM, month_sort="Order")
    assert (2026, 3, 3, 30.0, 25.0) in got


# ---- filters with a value of the visual cell, and iterators over SUMMARIZE / VALUES ---------------------------
def test_filter_with_a_value_from_the_cell(model):
    # Sales[Amount] >= MAX(Sales[Amount]): MAX is the cell's own (East 30, West 9), and the filter replaces any
    # filter on Amount
    plan, got = _totals(model, [("Store", "Region")], ["Top"],
                        extra={"Top": "CALCULATE([Total], Sales[Amount] >= MAX(Sales[Amount]))"})
    assert got == [("East", 30.0), ("West", 9.0)]


def test_average_over_summarize_groups(model):
    # per Region, the average of the per-scenario totals: East (60 + 5) / 2, West (7 + 9) / 2
    plan, got = _totals(model, [("Store", "Region")], ["Avg Scenario"],
                        extra={"Avg Scenario": "AVERAGEX(SUMMARIZE(Sales, Sales[Scenario]), [Total])"})
    assert got == [("East", 32.5), ("West", 8.0)]
    plan, got = _totals(model, [("Store", "Region")], ["Avg Values"],
                        extra={"Avg Values": "AVERAGEX(VALUES(Sales[Scenario]), [Total])"})
    assert got == [("East", 32.5), ("West", 8.0)]


def test_disconnected_axis_table_pattern(model):
    # a disconnected "axis" table: rows are axis values; the measure reads them with SELECTEDVALUE and filters
    # the facts with them. Axis rows: (Month, 1) -> scenario 1 total; (Avg, -) -> average over scenarios
    from pbi_insights.analyze.dax_translate import ModelIndex, Translator
    from pbi_insights.analyze.graph import RelGraph
    from pbi_insights.analyze.querygen import Dim, MeasureSpec, QueryBuilder, SortSpec
    model["tables"].append({"name": "Axis", "hidden": False, "calculated": False})
    model["columns"] += [{"table": "Axis", "column": c, "data_type": t, "dax": None, "sort_by": None}
                         for c, t in (("Label", "Text"), ("Type", "Text"), ("Scen", "Whole number"))]
    model["measures"].append({"table": "Axis", "name": "For Axis", "dax":
                              'VAR t = SELECTEDVALUE(Axis[Type]) VAR s = SELECTEDVALUE(Axis[Scen]) RETURN SWITCH(TRUE(), '
                              't = "Avg", CALCULATE(AVERAGEX(SUMMARIZE(Sales, Sales[Scenario]), [Total]), '
                              'ALL(Sales[Scenario])), '
                              't = "Scen", CALCULATE([Total], Sales[Scenario] = s))'})
    graph = RelGraph(model["relationships"])
    t = Translator(ModelIndex(model), graph).measure("For Axis")
    assert not t.reviews, t.reviews
    ds = [Dim("Axis", "Label", "Label")]
    plan = QueryBuilder(graph, dialect="sqlite").build(ds, [MeasureSpec("For Axis", "", t.ir)], [],
                                                       [SortSpec("dim", ds[0])])
    con = sqlite_with_data()
    con.execute("CREATE TABLE vw_axis (Label TEXT, Type TEXT, Scen INTEGER)")
    con.executemany("INSERT INTO vw_axis VALUES (?, ?, ?)", [("Avg", "Avg", None), ("S1", "Scen", 1), ("S2", "Scen", 2)])
    got = con.execute(plan.sql).fetchall()
    # scenario totals: 1 = 67, 2 = 14; average 40.5
    assert sorted(got) == [("Avg", 40.5), ("S1", 67.0), ("S2", 14.0)], plan.sql


def test_running_total_on_the_date_column(model):
    # Calendar[Date] <= MAX(Calendar[Date]) filters the relationship's date column, which removes the other date
    # filters too: a running total from the first date (Feb 2025 = 9, Dec 2025 + 7, then 10, 25, 30)
    plan, got = _ti(model, [("Calendar", "Year"), ("Calendar", "Month")],
                    "CALCULATE([Total], Calendar[Date] <= MAX(Calendar[Date]))", names=("YTD Avg",))
    assert not plan.reviews, plan.reviews
    rows = {(y, m): v for y, m, v in got}
    assert (2025, 1) not in rows and rows[(2025, 2)] == 9.0 and rows[(2025, 6)] == 9.0
    assert rows[(2025, 12)] == 16.0 and rows[(2026, 1)] == 26.0 and rows[(2026, 3)] == 81.0


def test_blank_cell_value_compares_as_zero(model):
    # several stores per region: SELECTEDVALUE(Store[Area]) is blank, and DAX compares Amount >= BLANK as >= 0
    plan, got = _totals(model, [("Store", "Region")], ["Min Area"],
                        extra={"Min Area": "CALCULATE([Total], Sales[Amount] >= SELECTEDVALUE(Store[Area]))"})
    assert got == [("East", 65.0), ("West", 16.0)]


def test_groups_iterations_that_need_review(model):
    t = _translate(model, **{
        "Same Group": "SUMX(VALUES(Sales[Scenario]), CALCULATE([Total], Sales[Scenario] = 1))",
        "Plus One": "SUMX(VALUES(Store[StoreID]), [Total] + 1)",
        "Distinct Dim": "AVERAGEX(DISTINCT(Store[Region]), [Total])"})
    assert any("filters the iterated column" in r for r in t["Same Group"].reviews)
    assert t["Plus One"].reviews
    assert any("blank row" in r for r in t["Distinct Dim"].reviews)


def test_sum_plus_sum_stays_blank_when_both_are_blank():
    from pbi_insights.analyze.dax_translate import ModelIndex, Translator
    from pbi_insights.analyze.planner import generic_measure_sql
    from pbi_insights.extract.model import from_tmsl
    import conftest
    m = from_tmsl(conftest.tmsl())
    m["measures"].append({"table": "Sales", "name": "Both", "dax": "SUM(Sales[Amount]) + SUM(Sales[Scenario])"})
    s = generic_measure_sql(Translator(ModelIndex(m)).measure("Both").ir, "tsql")
    assert "WHEN Sales.Amount IS NULL AND Sales.Scenario IS NULL THEN NULL" in s


def test_exact_running_total_inside_a_condition_is_valid_tsql(model):
    # T-SQL cannot select a comparison as a column: the condition stays in the final expression
    import re
    from pbi_insights.analyze.dax_translate import ModelIndex, Translator
    from pbi_insights.analyze.graph import RelGraph
    from pbi_insights.analyze.querygen import Dim, MeasureSpec, QueryBuilder
    extra = {**PARETO, "If Cum": "IF([Total] > 20, [Cum Pct Dense])"}
    plan, got = _totals(model, [("Store", "StoreID")], ["If Cum"], extra=extra, sales_rows=[(2, 1, 5.0)])
    assert got == [(1, round(35 / 86, 6)), (2, round(35 / 86, 6))]      # store 3 (16) is not over 20
    model["measures"] += [{"table": "Sales", "name": n, "dax": d} for n, d in extra.items()]
    graph = RelGraph(model["relationships"])
    ir = Translator(ModelIndex(model), graph).measure("If Cum").ir
    sql = QueryBuilder(graph, dialect="tsql").build([Dim("Store", "StoreID", "StoreID")],
                                                    [MeasureSpec("If Cum", "", ir)], [], []).sql
    assert not re.search(r"(>|<|=|IS NULL)\s*AS _p\d", sql), sql


def test_exact_running_total_measure_sql_points_to_the_insight(model):
    from pbi_insights.analyze.planner import generic_measure_sql
    t = _translate(model, **PARETO)["Cum Pct Dense"]
    s = generic_measure_sql(t.ir, "tsql")
    assert "RANGE BETWEEN" not in s and "see the insight SQL" in s
