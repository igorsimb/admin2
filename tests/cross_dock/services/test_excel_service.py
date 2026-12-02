"""Protect normalized output brands and articles, and one batch lookup per report."""

import json
from types import SimpleNamespace
from unittest import mock
from urllib.parse import unquote

import pandas as pd
import pytest
from clickhouse_connect.driver.httpclient import HttpClient
from openpyxl import Workbook, load_workbook

from cross_dock.services.excel_service import process_cross_dock_data, process_cross_dock_data_from_file
from cross_dock.services.normalization import normalize_brand_sku_pairs


@pytest.fixture(autouse=True)
def mock_normalization():
    with mock.patch("cross_dock.services.excel_service.normalize_brand_sku_pairs") as mock_normalize:
        mock_normalize.side_effect = lambda pairs: [(b.strip().upper(), a.strip().upper()) for b, a in pairs]
        yield mock_normalize


def test_workbook_preserves_headers_values_types_and_missing_offers(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    settings.MEDIA_URL = "/media/"
    data = [{"Бренд": "BOSCH", "Артикул": "001a"}, {"Бренд": "missing", "Артикул": "NA"}]
    offers = pd.DataFrame(
        [
            (90.25, 3, "Supplier C", "BOSCH", "001A"),
            (100.5, 5, "Supplier A", "BOSCH", "001A"),
            (120.75, 10, "Supplier B", "BOSCH", "001A"),
        ],
        columns=["price", "quantity", "supplier_name", "brand", "sku"],
    )
    with mock.patch("cross_dock.services.excel_service.query_cross_dock_offers", return_value=offers):
        progress, url = process_cross_dock_data(data, "ОПТ-2")

    assert progress == "100%"
    assert url.startswith("/media/exports/cross_dock_") and url.endswith(".xlsx")
    workbook = load_workbook(tmp_path / "exports" / url.rsplit("/", 1)[-1])
    assert workbook.sheetnames == ["Sheet"]
    sheet = workbook.active
    assert list(sheet.values) == [
        (
            "SKU",
            "Бренд",
            "Артикул",
            "Лучшая цена 1",
            "Количество 1",
            "Название поставщика 1",
            "Лучшая цена 2",
            "Количество 2",
            "Название поставщика 2",
            "Лучшая цена 3",
            "Количество 3",
            "Название поставщика 3",
        ),
        ("BOSCH|001A", "BOSCH", "001A", 90.25, 3, "Supplier C", 100.5, 5, "Supplier A", 120.75, 10, "Supplier B"),
        ("MISSING|NA", "MISSING", "NA", None, None, None, None, None, None, None, None, None),
    ]
    assert [cell.data_type for cell in sheet[2]] == ["s", "s", "s", "n", "n", "s", "n", "n", "s", "n", "n", "s"]


def test_report_fetches_all_pairs_once_before_writing_rows(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    input_path = tmp_path / "input.xlsx"
    pd.DataFrame(
        {
            "Бренд": [" BOSCH ", "VAG", " BOSCH ", "missing"],
            "Артикул": [" AB123 ", "001", " AB123 ", "none"],
        }
    ).to_excel(input_path, index=False)
    mock_http = mock.create_autospec(HttpClient, instance=True, spec_set=True)
    mock_http.query.side_effect = [
        SimpleNamespace(result_rows=[(1,)]),
        SimpleNamespace(
            result_rows=[
                (100.0, 5, "Supplier A", "BOSCH", "AB123"),
                (50.5, 2, "Supplier B", "VAG", "001"),
            ]
        ),
    ]
    workbook = Workbook()
    original_cell = workbook.active.cell
    with (
        mock.patch("cross_dock.services.clickhouse_service.get_clickhouse_client") as mock_get,
        mock.patch("cross_dock.services.excel_service.create_workbook", return_value=workbook),
    ):
        mock_get.return_value.__enter__.return_value = mock_http

        def write_cell(*args, **kwargs):
            if kwargs.get("row", 1) >= 2:
                assert mock_http.query.call_count == 2
                mock_get.return_value.__exit__.assert_called_once()
            return original_cell(*args, **kwargs)

        with mock.patch.object(workbook.active, "cell", side_effect=write_cell):
            output = process_cross_dock_data_from_file(str(input_path), "ОПТ-2")

    mock_get.assert_called_once_with()
    assert mock_http.query.call_count == 2
    offer_calls = [call for call in mock_http.query.call_args_list if "external_data" in call.kwargs]
    assert len(offer_calls) == 1
    assert [json.loads(row) for row in offer_calls[0].kwargs["external_data"].files[0].data.splitlines()] == [
        ["BOSCH", "AB123"],
        ["MISSING", "NONE"],
        ["VAG", "001"],
    ]
    rows = list(load_workbook(output).active.values)
    assert rows[1:] == [
        ("BOSCH|AB123", "BOSCH", "AB123", 100, 5, "Supplier A", None, None, None, None, None, None),
        ("VAG|001", "VAG", "001", 50.5, 2, "Supplier B", None, None, None, None, None, None),
        ("BOSCH|AB123", "BOSCH", "AB123", 100, 5, "Supplier A", None, None, None, None, None, None),
        ("MISSING|NONE", "MISSING", "NONE", None, None, None, None, None, None, None, None, None),
    ]


@pytest.mark.parametrize(("alias", "canonical"), [(" hyundai/kia ", "HYUNDAI/KIA/MOBIS"), ("GKN (Loebro)", "GKN")])
def test_aliases_export_normalized_pairs_preserving_duplicates(
    settings, tmp_path, mock_normalization, alias, canonical
):
    settings.MEDIA_ROOT = tmp_path
    mock_normalization.side_effect = None
    mock_normalization.return_value = [(canonical, "001A")] * 3
    data = [
        {"Бренд": alias, "Артикул": "001a"},
        {"Бренд": canonical, "Артикул": "001A"},
        {"Бренд": alias, "Артикул": "001a"},
    ]
    offers = pd.DataFrame(
        [(100, 5, "Supplier A", canonical, "001A")],
        columns=["price", "quantity", "supplier_name", "brand", "sku"],
    )
    with mock.patch("cross_dock.services.excel_service.query_cross_dock_offers", return_value=offers) as mock_query:
        _, url = process_cross_dock_data(data, "ОПТ-2")

    mock_normalization.assert_called_once_with(
        [
            (alias, "001a"),
            (canonical, "001A"),
            (alias, "001a"),
        ]
    )
    mock_query.assert_called_once_with([(canonical, "001A")], "ОПТ-2")
    rows = list(load_workbook(tmp_path / "exports" / url.rsplit("/", 1)[-1]).active.values)
    assert len(rows) == 4
    for row in rows[1:]:
        assert row[:3] == (f"{canonical}|001A", canonical, "001A")
        assert row[3:] == (100, 5, "Supplier A", None, None, None, None, None, None)


def test_article_normalization_is_used_for_lookup_and_export(settings, tmp_path, mock_normalization):
    settings.MEDIA_ROOT = tmp_path
    mock_normalization.side_effect = normalize_brand_sku_pairs
    data = [
        {"Бренд": "GKN (Loebro)", "Артикул": article}
        for article in [" 00-ab.12_/c ", "00AB12C", "236д-1003/009", " -_/."]
    ]
    offers = pd.DataFrame(
        [(100, 5, "Supplier A", "GKN", "00AB12C")],
        columns=["price", "quantity", "supplier_name", "brand", "sku"],
    )
    with (
        mock.patch("cross_dock.services.normalization.get_clickhouse_client") as mock_get,
        mock.patch("cross_dock.services.excel_service.query_cross_dock_offers", return_value=offers) as mock_query,
    ):
        mock_get.return_value.__enter__.return_value.query.side_effect = [
            SimpleNamespace(result_rows=[("GKN (LOEBRO)", 1)]),
            SimpleNamespace(result_rows=[(1, "GKN")]),
        ]
        _, url = process_cross_dock_data(data, "ОПТ-2")

    mock_query.assert_called_once_with([("GKN", ""), ("GKN", "00AB12C"), ("GKN", "236Д1003009")], "ОПТ-2")
    rows = list(load_workbook(tmp_path / "exports" / url.rsplit("/", 1)[-1]).active.values)
    assert [row[:3] for row in rows[1:]] == [
        ("GKN|00AB12C", "GKN", "00AB12C"),
        ("GKN|00AB12C", "GKN", "00AB12C"),
        ("GKN|236Д1003009", "GKN", "236Д1003009"),
        ("GKN|", "GKN", None),
    ]
    assert rows[1][3:] == rows[2][3:] == (100, 5, "Supplier A", None, None, None, None, None, None)
    assert rows[3][3:] == rows[4][3:] == (None,) * 9


@pytest.mark.parametrize("failure", ["query", "input", "cell"])
def test_report_does_not_save_incomplete_workbook(failure):
    data = [{"Бренд": "BOSCH", "Артикул": "123"}]
    with (
        mock.patch("cross_dock.services.excel_service.query_cross_dock_offers") as mock_query,
        mock.patch("cross_dock.services.excel_service.save_workbook") as mock_save,
    ):
        if failure == "query":
            mock_query.side_effect = RuntimeError("Query failed")
            expected_error = RuntimeError
        elif failure == "input":
            data = [{"Бренд": "BOSCH"}]
            expected_error = KeyError
        else:
            mock_query.return_value = pd.DataFrame(
                [("invalid price", 5, "Supplier A", "BOSCH", "123")],
                columns=["price", "quantity", "supplier_name", "brand", "sku"],
            )
            expected_error = ValueError
        with pytest.raises(expected_error):
            process_cross_dock_data(data, "ОПТ-2")
    mock_save.assert_not_called()


def test_save_failure_propagates():
    with (
        mock.patch("cross_dock.services.excel_service.query_cross_dock_offers", return_value=pd.DataFrame()),
        mock.patch("cross_dock.services.excel_service.save_workbook", side_effect=OSError("Disk full")),
        pytest.raises(OSError, match="Disk full"),
    ):
        process_cross_dock_data([], "ОПТ-2")


def test_normalization_failure_does_not_save_an_empty_report(mock_normalization):
    mock_normalization.side_effect = RuntimeError("Dictionary unavailable")
    with mock.patch("cross_dock.services.excel_service.save_workbook") as mock_save:
        with pytest.raises(RuntimeError, match="Dictionary unavailable"):
            process_cross_dock_data([{"Бренд": "BOSCH", "Артикул": "123"}], "ОПТ-2")
    mock_save.assert_not_called()


def test_empty_input_writes_only_headers_without_opening_offer_connection(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    with mock.patch("cross_dock.services.clickhouse_service.get_clickhouse_client") as mock_get:
        progress, url = process_cross_dock_data([], "ОПТ-2")
    mock_get.assert_not_called()
    sheet = load_workbook(tmp_path / "exports" / url.rsplit("/", 1)[-1]).active
    assert progress == "100%"
    assert sheet.max_row == 1
    assert sheet.max_column == 12


def test_file_input_preserves_leading_zeros_and_literal_na(tmp_path):
    path = tmp_path / "input.xlsx"
    pd.DataFrame({"Бренд": ["NA", "BOSCH"], "Артикул": ["00123", "1E3354697011"]}).to_excel(path, index=False)
    with mock.patch("cross_dock.services.excel_service.process_cross_dock_data") as mock_process:
        mock_process.return_value = ("100%", "/media/exports/result.xlsx")
        process_cross_dock_data_from_file(str(path), "ОПТ-2")
    mock_process.assert_called_once_with(
        [
            {"Бренд": "NA", "Артикул": "00123"},
            {"Бренд": "BOSCH", "Артикул": "1E3354697011"},
        ],
        "ОПТ-2",
        input_filename="input.xlsx",
    )


def test_reports_with_the_same_input_name_receive_separate_suffixes(settings, tmp_path):
    settings.MEDIA_ROOT = tmp_path
    with mock.patch("cross_dock.services.excel_service.secrets.choice", side_effect="a7k2mz8b3n"):
        _, first_url = process_cross_dock_data([], "ОПТ-2", input_filename="cross-doc_27.11.2026.xlsx")
        _, second_url = process_cross_dock_data([], "ОПТ-2", input_filename="cross-doc_27.11.2026.xlsx")

    assert unquote(first_url.rsplit("/", 1)[-1]) == "cross-doc_27.11.2026_a7k2m.xlsx"
    assert unquote(second_url.rsplit("/", 1)[-1]) == "cross-doc_27.11.2026_z8b3n.xlsx"
    assert len(list((tmp_path / "exports").glob("*.xlsx"))) == 2
