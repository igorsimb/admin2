"""Check real ClickHouse replacement and snapshot semantics in an opt-in local container.

Set CROSS_DOCK_TEST_CONTAINER to an isolated ClickHouse 24.10 container with port
8123 published on localhost. Queries use the real HTTP client in readonly mode;
each test creates and removes its own database through the local container CLI.
"""

import json
import os
import subprocess
import uuid
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from clickhouse_connect import get_client
from clickhouse_connect.driver.binding import bind_query
from clickhouse_connect.driver.exceptions import DatabaseError
from openpyxl import load_workbook

from cross_dock.services import clickhouse_service, normalization
from cross_dock.services.excel_service import process_cross_dock_data


@pytest.fixture
def snapshot_client(monkeypatch):
    container = os.environ.get("CROSS_DOCK_TEST_CONTAINER")
    if not container:
        pytest.skip("Set CROSS_DOCK_TEST_CONTAINER to an isolated ClickHouse 24.10 container")
    database = "cross_dock_test_" + uuid.uuid4().hex
    published = subprocess.run(
        ["docker", "port", container, "8123/tcp"], capture_output=True, encoding="utf-8", check=True, timeout=10
    ).stdout.strip()
    assert published.startswith("127.0.0.1:"), "The test HTTP port must be bound to localhost"
    http_client = get_client(host="127.0.0.1", port=int(published.rsplit(":", 1)[1]), settings={"readonly": 1})

    class Client:
        query_time = None

        def query(self, sql, parameters=None, external_data=None):
            sql = sql.replace("sup_stat.", database + ".").replace("dif.", database + ".")
            if sql.lstrip().upper().startswith(("SELECT", "WITH")):
                if self.query_time is not None:
                    sql = sql.replace("now()", f"toDateTime('{self.query_time}')")
                return http_client.query(sql, parameters=parameters, external_data=external_data)
            sql, _ = bind_query(sql, parameters)
            result = subprocess.run(
                ["docker", "exec", "-i", container, "clickhouse-client", "--format", "JSONCompact"],
                input=sql.encode("utf-8"),
                capture_output=True,
                check=True,
                timeout=60,
            )
            payload = json.loads(result.stdout) if result.stdout.strip() else {"data": []}
            return SimpleNamespace(result_rows=[tuple(row) for row in payload["data"]])

    client = Client()
    client.query(f"CREATE DATABASE {database}")
    try:
        client.query("""CREATE TABLE sup_stat.dif_step_1
            (dateupd Date, supid Int32, b String, a String, p Float64, q Int32)
            ENGINE = ReplacingMergeTree PARTITION BY toYYYYMMDD(dateupd) ORDER BY (dateupd, supid, b, a)""")
        client.query("""CREATE TABLE sup_stat.sup_list (dif_id Int32, name String, lists Array(String))
            ENGINE = ReplacingMergeTree ORDER BY dif_id""")
        client.query(
            "CREATE TABLE dif.zap_brand_cross (brand String, parent_id Int32) ENGINE = MergeTree ORDER BY brand"
        )
        client.query("CREATE TABLE dif.unique_brands (id Int32, brand String) ENGINE = MergeTree ORDER BY id")
        client.query("SYSTEM STOP MERGES sup_stat.dif_step_1")
        client.query("SYSTEM STOP MERGES sup_stat.sup_list")
        ddl = (Path(__file__).resolve().parents[3] / "docs/cross_dock/refreshable_cross_dock.sql").read_text("utf-8")
        for prefix in ("CREATE TABLE sup_stat.rmv_cross_dock", "CREATE MATERIALIZED VIEW sup_stat.rmv_cross_dock_view"):
            client.query(ddl[ddl.index(prefix) :].split(";", 1)[0])
        client.query("SYSTEM WAIT VIEW sup_stat.rmv_cross_dock_view")

        @contextmanager
        def connection():
            yield client

        monkeypatch.setattr(clickhouse_service, "get_clickhouse_client", connection)
        monkeypatch.setattr(normalization, "get_clickhouse_client", connection)
        yield client
    finally:
        try:
            client.query(f"DROP DATABASE {database} SYNC")
        finally:
            http_client.close()


def refresh(client):
    client.query("SYSTEM REFRESH VIEW sup_stat.rmv_cross_dock_view")
    client.query("SYSTEM WAIT VIEW sup_stat.rmv_cross_dock_view")


def assert_offers(brand, sku, expected):
    offers = clickhouse_service.query_cross_dock_offers([(brand, sku), (brand, sku)], "Group")
    assert list(offers[["price", "quantity", "supplier_name"]].itertuples(index=False, name=None)) == expected


def test_replacements_stock_dates_current_metadata_and_price_ties(snapshot_client):
    client = snapshot_client
    client.query("""INSERT INTO sup_stat.sup_list VALUES
        (1,'Zeta',['Group']),(2,'Beta',['Group']),(3,'Alpha',['Group']),
        (4,'Omega',['Group']),(5,'Removed',['Group']),(6,'Old',['Group'])""")
    client.query("""INSERT INTO sup_stat.dif_step_1 VALUES
        (today(),1,'BOSCH','001A',10,9), (today()-1,2,'BOSCH','001A',80,8),
        (today(),2,'BOSCH','001A',90,9), (today(),3,'BOSCH','001A',100,3),
        (today(),4,'BOSCH','001A',100,4), (today(),5,'BOSCH','001A',2,5),
        (today()-3,6,'BOSCH','001A',1,6), (today(),1,'ЯМЗ','236Д1003009',50,2)""")
    client.query("""INSERT INTO sup_stat.dif_step_1 VALUES
        (today(),1,'BOSCH','001A',100,5), (today(),2,'BOSCH','001A',90,0)""")
    refresh(client)
    # Metadata changes after the snapshot must apply immediately without another refresh.
    client.query("INSERT INTO sup_stat.sup_list VALUES (1,'Aardvark',['Group']),(5,'Removed',['Other'])")

    assert_offers("BOSCH", "001A", [(80, 8, "Beta"), (100, 5, "Aardvark"), (100, 3, "Alpha")])
    assert_offers("ЯМЗ", "236Д1003009", [(50, 2, "Aardvark")])
    assert_offers("MISSING", "001A", [])


def test_report_keeps_last_snapshot_until_refresh_then_reflects_replacements_and_deletes(snapshot_client):
    client = snapshot_client
    client.query("INSERT INTO sup_stat.sup_list VALUES (1,'Supplier',['Group'])")
    client.query("INSERT INTO sup_stat.dif_step_1 VALUES (today(),1,'BOSCH','A',100,5)")
    refresh(client)
    client.query("INSERT INTO sup_stat.dif_step_1 VALUES (today(),1,'BOSCH','A',120,8)")
    assert_offers("BOSCH", "A", [(100, 5, "Supplier")])
    refresh(client)
    assert_offers("BOSCH", "A", [(120, 8, "Supplier")])
    client.query("SYSTEM START MERGES sup_stat.dif_step_1")
    client.query("ALTER TABLE sup_stat.dif_step_1 DELETE WHERE a = 'A' SETTINGS mutations_sync = 2")
    refresh(client)
    assert_offers("BOSCH", "A", [])


def test_report_normalizes_pairs_preserving_duplicates_and_unicode(snapshot_client, settings, tmp_path):
    client = snapshot_client
    settings.MEDIA_ROOT = tmp_path
    client.query("INSERT INTO sup_stat.sup_list VALUES (1,'Supplier',['Group'])")
    client.query("""INSERT INTO dif.zap_brand_cross VALUES
        ('HYUNDAI/KIA',1),('Hyundai/Kia',1),('HYUNDAI/KIA/MOBIS',1),('Ямз',2)""")
    client.query("INSERT INTO dif.unique_brands VALUES (1,'HYUNDAI/KIA/MOBIS'),(2,'ЯМЗ')")
    client.query("""INSERT INTO sup_stat.dif_step_1 VALUES
        (today(),1,'HYUNDAI/KIA/MOBIS','001A',100,5), (today(),1,'ЯМЗ','236Д1003009',50,2)""")
    refresh(client)
    data = [
        {"Бренд": " hyundai/kia ", "Артикул": "001a"},
        {"Бренд": "Hyundai/Kia/Mobis", "Артикул": "001A"},
        {"Бренд": " hyundai/kia ", "Артикул": "001a"},
        {"Бренд": "ямз", "Артикул": "236д1003009"},
        {"Бренд": "unknown", "Артикул": "missing"},
    ]
    _, url = process_cross_dock_data(data, "Group")
    rows = list(load_workbook(tmp_path / "exports" / url.rsplit("/", 1)[-1]).active.values)
    assert rows[1:] == [
        ("HYUNDAI/KIA/MOBIS|001A", "HYUNDAI/KIA/MOBIS", "001A", 100, 5, "Supplier", None, None, None, None, None, None),
        ("HYUNDAI/KIA/MOBIS|001A", "HYUNDAI/KIA/MOBIS", "001A", 100, 5, "Supplier", None, None, None, None, None, None),
        ("HYUNDAI/KIA/MOBIS|001A", "HYUNDAI/KIA/MOBIS", "001A", 100, 5, "Supplier", None, None, None, None, None, None),
        ("ЯМЗ|236Д1003009", "ЯМЗ", "236Д1003009", 50, 2, "Supplier", None, None, None, None, None, None),
        ("UNKNOWN|MISSING", "UNKNOWN", "MISSING", None, None, None, None, None, None, None, None, None),
    ]


def test_large_external_pair_list_works_with_default_query_limit(snapshot_client):
    client = snapshot_client
    assert client.query("SELECT value FROM system.settings WHERE name = 'max_query_size'").result_rows == [("262144",)]
    assert client.query("SELECT value FROM system.settings WHERE name = 'readonly'").result_rows == [("1",)]
    client.query("INSERT INTO sup_stat.sup_list VALUES (1,'Supplier',['Group'])")
    client.query("""INSERT INTO sup_stat.dif_step_1
        SELECT today(), 1, 'BOSCH', leftPad(toString(number), 8, '0'), toFloat64(number + 1), 5
        FROM numbers(40000)""")
    special_pair = ("O'БРЕНД", '00"A\\B\tC\nD')
    client.query(
        "INSERT INTO sup_stat.dif_step_1 VALUES (today(), 1, %(brand)s, %(sku)s, 123, 2)",
        parameters={"brand": special_pair[0], "sku": special_pair[1]},
    )
    assert client.query("SELECT b, a FROM sup_stat.dif_step_1 WHERE b != 'BOSCH'").result_rows == [special_pair]
    refresh(client)
    pairs = [("BOSCH", f"{i:08d}") for i in range(40_000)] + [special_pair]
    with pytest.raises(DatabaseError, match="Max query size exceeded"):
        client.query(
            "SELECT count() FROM sup_stat.rmv_cross_dock WHERE (brand, sku) IN %(pairs)s",
            parameters={"pairs": pairs},
        )

    result = clickhouse_service.query_cross_dock_offers(pairs + pairs[:2], "Group")

    assert len(result) == len(pairs)
    offers = {(row.brand, row.sku): (row.price, row.quantity) for row in result.itertuples(index=False)}
    assert offers == {**{pair: (i + 1, 5) for i, pair in enumerate(pairs[:-1])}, special_pair: (123, 2)}
    assert_offers(*special_pair, [(123, 2, "Supplier")])


def test_latest_qualifying_offer_uses_date_then_price_then_quantity(snapshot_client):
    client = snapshot_client
    client.query_time = "2026-11-30 12:00:00"
    client.query("INSERT INTO sup_stat.sup_list VALUES (1,'Supplier',['Group'])")
    # Direct snapshot rows keep same-day alternatives from being collapsed by source FINAL.
    client.query("""INSERT INTO sup_stat.rmv_cross_dock VALUES
        (1,'BOSCH','TIES',1,99,'2026-11-29',now()),
        (1,'BOSCH','TIES',110,20,'2026-11-30',now()),
        (1,'BOSCH','TIES',100,5,'2026-11-30',now()),
        (1,'BOSCH','TIES',100,8,'2026-11-30',now()),
        (1,'BOSCH','STOCK',80,4,'2026-11-29',now()),
        (1,'BOSCH','STOCK',1,0,'2026-11-30',now()),
        (1,'BOSCH','STOCK',2,-1,'2026-11-30',now())""")

    assert_offers("BOSCH", "TIES", [(100, 8, "Supplier")])
    assert_offers("BOSCH", "STOCK", [(80, 4, "Supplier")])


def test_top_three_use_price_name_and_supplier_id_without_merging_equal_names(snapshot_client):
    client = snapshot_client
    client.query_time = "2026-11-30 12:00:00"
    client.query("""INSERT INTO sup_stat.sup_list VALUES
        (10,'Same',['Group']),(20,'Same',['Group']),(30,'Alpha',['Group']),
        (40,'Zeta',['Group']),(50,'Excluded',['Other'])""")
    client.query("""INSERT INTO sup_stat.rmv_cross_dock VALUES
        (20,'BOSCH','A',100,20,'2026-11-30',now()),
        (10,'BOSCH','A',100,10,'2026-11-30',now()),
        (30,'BOSCH','A',100,30,'2026-11-30',now()),
        (40,'BOSCH','A',100,40,'2026-11-30',now()),
        (50,'BOSCH','A',1,50,'2026-11-30',now()),
        (99,'BOSCH','A',1,99,'2026-11-30',now()),
        (10,'BOSCH','B',100,10,'2026-11-30',now()),
        (30,'BOSCH','B',110,30,'2026-11-30',now())""")

    offers = clickhouse_service.query_cross_dock_offers([("BOSCH", "B"), ("BOSCH", "A")], "Group")
    assert list(offers.itertuples(index=False, name=None)) == [
        (100, 30, "Alpha", "BOSCH", "A"),
        (100, 10, "Same", "BOSCH", "A"),
        (100, 20, "Same", "BOSCH", "A"),
        (100, 10, "Same", "BOSCH", "B"),
        (110, 30, "Alpha", "BOSCH", "B"),
    ]


@pytest.mark.parametrize(
    ("query_time", "expected"),
    [("2026-11-30 00:00:00", [(100, 5, "Supplier")]), ("2026-11-30 00:00:01", [])],
)
def test_date_cutoff_uses_exact_two_day_interval_including_the_boundary(snapshot_client, query_time, expected):
    client = snapshot_client
    client.query_time = query_time
    client.query("INSERT INTO sup_stat.sup_list VALUES (1,'Supplier',['Group'])")
    client.query("""INSERT INTO sup_stat.rmv_cross_dock VALUES
        (1,'BOSCH','A',100,5,'2026-11-28',now())""")

    assert_offers("BOSCH", "A", expected)
