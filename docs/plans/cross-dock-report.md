# Cross-dock report

## Purpose and scope

Cross-dock generates an Excel report with up to three supplier offers for each uploaded brand/article row.
It reads the last completed `sup_stat.rmv_cross_dock` snapshot and applies current supplier metadata,
eligibility filters, and ranking at report time. The snapshot contains offers, not precomputed top-three results.

The application, tests, and report contract are described here. ClickHouse schema and refresh SQL remain in
[refreshable_cross_dock.sql](../cross_dock/refreshable_cross_dock.sql). Supplier ingestion and refresh orchestration
belong to Airflow. The separate parser report is outside this application workflow.

## Application flow

1. An authenticated user uploads an Excel file, selects a supplier group, and clicks **Сформировать отчёт**.
   `ОПТ-2` is selected by default; `Группа для проценки ТРЕШКА` is also available.
2. `views.process_file` validates the upload, saves it under `MEDIA_ROOT/uploads`, creates a `PENDING` task,
   and sends `file_path`, `supplier_list`, and `task_id` to Celery. It redirects to the task list.
3. `tasks.process_file_task` marks the task `RUNNING` and invokes `process_cross_dock_data_from_file`.
4. The file service reads identifiers as strings with `keep_default_na=False`, retaining leading zeros and literal
   values such as `NA`. Existing column-name mapping and inference apply when the expected headers are absent.
5. `process_cross_dock_data` retains original pairs and normalizes a parallel list with the same order and length.
6. `query_cross_dock_offers` fetches offers for all distinct normalized pairs in one batch offer query.
   Supplier-ID selection and dictionary queries are separate metadata operations.
7. The report organizes offers into `offers_by_pair`. Its Excel row loop reads only that dictionary;
   the offer-query connection has already closed.
8. The workbook is saved under `MEDIA_ROOT/exports`. The worker records `SUCCESS` and its media URL,
   then removes the temporary upload.

Query, normalization, conversion, and save errors propagate. The worker records `FAILURE`, keeps the error visible
in task details, removes the temporary upload where possible, and re-raises the exception for Celery.
A query failure does not become a successful empty report. Failed queue submission also marks the created task failed.

The existing task list/details, comments, authentication, and visibility rules remain in place. In particular,
the application does not currently restrict cross-dock records to their creator.

## Main interfaces

```python
query_cross_dock_offers(brand_sku_pairs, supplier_list, days_lookback=2) -> pd.DataFrame
normalize_brand_sku_pairs(pairs) -> list[tuple[str, str]]
process_cross_dock_data(data, supplier_list, input_filename="cross_dock.xlsx") -> tuple[str, str]
process_cross_dock_data_from_file(input_file_path, supplier_list, input_filename=None) -> str
process_file_task(self, file_path, supplier_list, task_id)
```

The offer DataFrame has columns `price`, `quantity`, `supplier_name`, `brand`, and `sku`.
An empty pair list avoids the offer connection. An empty supplier group or a list containing only blank pairs
returns an empty DataFrame without issuing an offer query.

The upload endpoint is `POST /cross-dock/process/`, with `file_upload` and `supplier_list` form fields.
Task creation, listing, and details retain their existing routes in `cross_dock/urls.py`.

## Offer selection

Supplier IDs come from:

```sql
SELECT dif_id
FROM sup_stat.sup_list FINAL
WHERE has(lists, %(supplier_list)s)
```

Offers come from `sup_stat.rmv_cross_dock`, joined to current names in `sup_stat.sup_list FINAL` by supplier ID.
Before ranking, the query keeps uploaded pairs, selected supplier IDs, positive quantity, and:

```sql
df.update_date >= now() - INTERVAL %(days_lookback)s DAY
```

`days_lookback` defaults to two. Keep `now()` rather than changing this to a calendar-day expression:
`update_date` is a `Date`, so the exact cutoff depends on the time of day.

For each `(brand, sku, supid)`, choose one qualifying offer by:

1. Newest update date.
2. Lowest price on that date.
3. Highest quantity for equal date and price.

Then choose up to three suppliers per pair by price, supplier name, and supplier ID, all ascending.
Two IDs with the same displayed name remain distinct suppliers. Price is not subject to an additional positive-price
filter. Zero and negative quantities are excluded before selecting the latest qualifying date: yesterday's positive
row may therefore remain eligible when today's separate daily row has zero stock.

## Normalization and Excel contract

`normalization.py` uses `dif.zap_brand_cross` and `dif.unique_brands`. It strips surrounding whitespace,
uses Unicode uppercase, prefers an exact alias over a space-insensitive alias, and falls back to the uppercase
input for unknown brands. Missing canonical records, empty canonical names, conflicting mappings, and database
failures fail the report.

Normalization preserves the number and order of input rows. Equivalent aliases and duplicate pairs share one lookup,
but every input row remains in the workbook. Both `Бренд` and the brand portion of `SKU` use the normalized brand
(for example, `GKN (Loebro)` becomes `GKN` when mapped in the dictionary). Articles are converted to uppercase,
then keep only `0-9`, `A-Z`, `А-Я`, and `Ё`; all other characters are removed.
The normalized article is used for offer lookup and in both `Артикул` and `SKU`. Leading zeros are retained.

The workbook has one default sheet and these 12 columns:

| Columns | Values |
| --- | --- |
| 1-3 | `SKU` (`brand|article`), `Бренд`, `Артикул` |
| 4-6 | `Лучшая цена 1`, `Количество 1`, `Название поставщика 1` |
| 7-9 | `Лучшая цена 2`, `Количество 2`, `Название поставщика 2` |
| 10-12 | `Лучшая цена 3`, `Количество 3`, `Название поставщика 3` |

Prices are numeric, quantities are integers when present, and supplier names are strings. Unfilled offer slots
are blank cells. An empty input produces headers only. Report names use `<input_stem>_<5 random characters>.xlsx`,
with lowercase Latin letters and digits, for example `cross-doc_27.11.2026_a7k2m.xlsx`.
The worker takes the original upload name from `CrossDockTask.filename`, not the temporary upload path.
Direct file-service calls default to the input path basename; in-memory calls default to `cross_dock`.
Download URLs encode special characters while the filename on disk retains the original stem;
the in-memory service returns `("100%", file_url)`, and the file service returns the local output path.

## Large uploads

Distinct pairs are sent as UTF-8 `JSONCompactEachRow` using ClickHouse Connect `ExternalData` named `uploaded_pairs`,
with `brand String` and `sku String` columns:

```sql
WHERE (df.brand, df.sku) IN (SELECT brand, sku FROM uploaded_pairs)
```

Keep pairs outside SQL text. Inline tuple expansion can exceed `max_query_size=262144`; raising a setting inside an
oversized statement does not solve parsing of that statement. External data is query-scoped and requires no permanent
pair table. Reports still hold input, offers, and workbook data in memory.

Unit and isolated ClickHouse tests cover 40,001 distinct pairs, duplicates, Unicode, quotes, backslashes, tabs,
and newlines. This is correctness coverage for the transport, not a full-report performance benchmark.

## Snapshot lifecycle and operations

The plain `MergeTree` target is replaced by each successful refresh of `sup_stat.rmv_cross_dock_view`.
Its definition reads five days of `sup_stat.dif_step_1 FINAL`, keeps zero-stock rows, and preserves canonical brand/SKU
values. Source replacement resolution happens before the report's positive-stock filtering.

The ingestion workflow refreshes the snapshot after supplier ingestion with `SYSTEM REFRESH VIEW` followed by
`SYSTEM WAIT VIEW`. The definition also has `REFRESH AFTER 1 DAY`. Report uploads do not initiate refreshes.
Current supplier names and group membership apply immediately; offer changes appear after a successful refresh.

Inspect `system.view_refreshes` for status, last success time, duration, and exceptions. Check snapshot age and data
coverage as well as row count. The reader has no maximum snapshot-age guard; an old snapshot can produce fewer or no
eligible offers as the two-day cutoff advances. Resolve refresh failures in the ingestion workflow.

The SQL file contains staged schema setup and source/snapshot verification. Do not run the full setup script as part
of an application-only deployment. This application cleanup requires no schema or refresh-definition changes.

Deploy web and Celery workers together and restart workers to load the task signature. No Django migration is needed:
`CrossDockTask` stores status, result/error, supplier group, filename, user, and timestamps, not report options.
Existing task records, comments, and report files remain available.

## Verification

```text
uv run pytest -n 0 tests/cross_dock tests/accounts/test_auth_pages.py
uv run ruff check cross_dock tests/cross_dock
uv run ruff format --check cross_dock tests/cross_dock
git diff --check
```

`tests/cross_dock/services/test_snapshot_report.py` additionally needs `CROSS_DOCK_TEST_CONTAINER` pointing to an
isolated local ClickHouse 24.10 container with HTTP bound to loopback. Each test creates a unique database and removes
only that database afterward. Application SELECTs use the real readonly HTTP client; fixture setup uses the container CLI.
Never point this fixture at a production container.

Tests assert independent expected offers and workbook rows. They cover source replacements, refresh/deletion semantics,
live metadata, supplier identity and ordering, date/quantity eligibility, aliases, duplicate rows, missing offers,
external data, and errors. Ranking fixtures insert directly into the test snapshot to retain same-day alternatives.
Boundary fixtures replace only the query clock with a fixed time in the test adapter; production SQL keeps `now()`.

The ordinary suite also checks one batch offer query before row output, exact Celery arguments, one upload action,
workbook values/types, input cleanup, and historical task detail access.
