# PBI Extraction Insights

Local web app + CLI that decodes a Power BI file (.pbix / .pbit / .bim) and writes a migration workbook
(Excel) for rebuilding the report in Incorta, Amazon QuickSight or Tableau. This file is a starter: grow it
as the project grows (decisions, conventions, gotchas).

## Commands (Windows, from the project folder with .venv active)
- Set up: `python -m venv .venv`, `.venv\Scripts\activate`, `pip install -r requirements.txt -r requirements-dev.txt`
- Web app: `python app.py` then open http://127.0.0.1:5000 (or double-click `run.bat`)
- CLI: `python -m pbi_insights samples\MyReport.pbix --out outputs [--data] [--dialect spark]`
- Tests: `python -m pytest -q` (put real files in `samples/` to also run the sample test)

## How it works
`pbi_insights/pipeline.py` runs these steps; each lives in its own module:
1. `extract/package.py` opens the zip. `extract/layout.py` reads pages, visuals, fields, filters, sorts
   (legacy `Report/Layout` and PBIR). Visual IDs are `<page prefix>-<nn>`, e.g. `OV-02`.
2. `extract/model.py` reads the semantic model: VertiPaq via pbixray for .pbix, TMSL JSON for .pbit/.bim.
3. `extract/mquery.py` decodes Power Query M (connector, server, database, native SQL, renames, types);
   `extract/sqllineage.py` parses the native SQL with sqlglot (objects, column lineage, risky patterns).
4. `analyze/dax_parser.py` -> `analyze/dax_translate.py` -> IR (`analyze/ir.py`) -> `analyze/sqlrender.py`.
5. `analyze/planner.py` + `analyze/querygen.py`: one build plan and one reference SQL query per visual.
6. `analyze/sources.py` (target views), `analyze/findings.py`, `analyze/formulas.py` (tool drafts),
   `analyze/profile.py` (optional: profile saved data, test-run every query on SQLite).
7. `report/workbook.py` (the Excel file).

## Conventions
- Correct or flagged, never guessed: anything the translator cannot reproduce exactly becomes a
  `Review(reason)`, and the insight's approach becomes "Needs review".
- Generated SQL targets one view per Power BI table (`vw_<table in snake_case>`), LEFT JOIN from the many side.
- Keep DAX semantics (filter context, BLANK, one-way filters, grain). See the dax-to-sql skill.
- ALL / REMOVEFILTERS / ALLEXCEPT / ALLSELECTED as CALCULATE filters set `Agg.ignore` (`ir.Ignore`). If every
  filter that reaches the table is removed, the value is a `Scalar` (grand total). Otherwise querygen writes
  `SUM(SUM(x)) OVER (PARTITION BY kept columns)` when that is exact, else a separate `_total` CTE.
  `FILTER(T, ...)` conjuncts are tracked in `_Ctx.table_preds`: removing or replacing one column of T keeps them.
- Iterators over one column's values with a measure per value (`AVERAGEX(DATESYTD(Date[Date]), [M])`, or a rolling
  `AVERAGEX(FILTER(ALL(T[c]), T[c] >= MAX(T[c]) - 2 ...), CALCULATE(...))`) become `ir.OverValues`. In each insight
  the measure is grouped by the column in a `v<j>` CTE, and an `o<j>` CTE range-joins it to the cell's own
  `MAX(col)`. A VAR holding a table keeps its DAX (`TableVar`) and is expanded where a table is expected.
- Time intelligence as a CALCULATE filter becomes `OverValues(func="SET")`: the measure over the fact rows whose
  date is in the cell's shifted dates. DATEADD and SAMEPERIODLASTYEAR shift each date of the cell (the `d<j>` /
  `s<j>` CTEs); the other functions use the cell's first or last date, as Microsoft's docs specify.
- A boolean CALCULATE filter whose value comes from the visual cell (`T[c] = SELECTEDVALUE(P[x])`,
  `T[c] <= MAX(T[c])`) becomes `OverValues(func="SET")`. Its condition joins the fact rows to the cell's
  aggregates, with DAX's BLANK rule (0 / "" / 1899-12-30). On a relationship date column it also removes the other
  date filters. AVERAGEX & co over SUMMARIZE / VALUES group by those columns, then combine the groups
  (`extra` = the grouping columns after the first).
- RANKX(ALL|ALLSELECTED(T[c]), [M], , DESC) and the Pareto `SUMX(TOPN(rank, ADDCOLUMNS(...)), ...)` become
  `ir.OverRows`: windows over the visual's rows (the visual must group by T[c]), partitioned by its other columns.
  `SUMX(TOPN(rank, ..., T[c] tie-break), ...)` is exact with ties: `_exact_layers` numbers the rows (ROW_NUMBER),
  keeps a running total and self-joins on row number = rank. `_lift` keeps conditions in the final expression,
  because T-SQL cannot select a comparison.
- CTE joins use null-safe equality (`IS NOT DISTINCT FROM`, or `a = b OR both NULL` on T-SQL / Redshift / Oracle).
  Never put an OR in a join condition on other dialects: it forces nested loops.
- Workbook text is data: write cells through `_set`/`_sheet` (strips illegal characters, blocks formulas).
- Python 3.10+, type hints, no new heavy dependencies without a reason.

## Data handling
- `uploads/` and `samples/` hold client files: never commit them, never paste their data into chats or docs.
- Nothing leaves the machine: there is no AI/Claude API call in the pipeline.

## Claude Code helpers in .claude/
- Skills: `extract-pbix` (run and summarise a file), `dax-to-sql` (extend the translator),
  `add-workbook-sheet` (change the Excel output), `ui-from-mockup` (build the front end from the HTML
  mockups in `design/mockups/`; plan lives in `design/ui-plan.md`).

## Front end
- One page, no build step: `templates/index.html` (sections in `templates/partials/`) +
  `static/css/tokens.css` (all colours, fonts, spacing) + `static/css/style.css` (components, no hex values) +
  `static/js/app.js` (selects elements by ID; keep the IDs in sync when changing the markup).
- The page reads `/api/jobs/<id>` (`_public()` + `_preview()` in `app.py`). Measures to review are grouped by
  `analyze/review_groups.py` (reads translator output only); "Mark as done" is stored in `outputs/<id>/review.json`.
- Design rules (design/ui-plan.md): green = translated / main action, amber = needs review only, red = High only;
  monospace only for real code and object names; sentence case.
- Runs offline: no CDN, web fonts or remote images; vendor assets into `static/`.
- Design mockups go in `design/mockups/` (placeholder data only; `design/mockups/private/` is ignored).
- Agent: `dax-sql-reviewer` (checks generated SQL against DAX semantics).

## Roadmap / open items
- Fine-grain the workbook layout with the team (it follows the Retail Analysis Sample Phase 1 plan).
- Time intelligence is done for DATEADD (MONTH/QUARTER/YEAR), SAMEPERIODLASTYEAR, DATESxTD, TOTALxTD,
  PREVIOUS/NEXT MONTH/QUARTER/YEAR and PARALLELPERIOD, both as CALCULATE filters and as iterator tables. It
  needs a relationship on the date column and no two-way relationship to the date table. Still flagged: DAY
  shifts, DATESBETWEEN / DATESINPERIOD, year-end arguments, and KEEPFILTERS around them.
- Thin reports (live connection) have no model inside: export a .pbit or use the model's own .pbix.
- Compare test-run results with Power BI's rendered visuals for sign-off.
