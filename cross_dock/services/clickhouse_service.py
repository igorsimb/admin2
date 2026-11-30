"""Select cross-dock offers from the last completed supplier snapshot.

Current supplier metadata determines group membership and displayed names. Uploaded
pairs travel as external data so large reports do not expand the SQL text.
"""

import json

import pandas as pd
from clickhouse_connect.driver.external import ExternalData

from common.utils.clickhouse import get_clickhouse_client

DAYS_LOOKBACK = 2
OFFER_COLUMNS = ["price", "quantity", "supplier_name", "brand", "sku"]


def _supplier_ids(client, supplier_list: str) -> tuple[int, ...]:
    result = client.query(
        "SELECT dif_id FROM sup_stat.sup_list FINAL WHERE has(lists, %(supplier_list)s)",
        parameters={"supplier_list": supplier_list},
    )
    return tuple(row[0] for row in result.result_rows)


def query_cross_dock_offers(
    brand_sku_pairs: list[tuple[str, str]], supplier_list: str, days_lookback: int = DAYS_LOOKBACK
) -> pd.DataFrame:
    """Fetch up to three offers per canonical pair in one batch offer query."""
    if not brand_sku_pairs:
        return pd.DataFrame(columns=OFFER_COLUMNS)

    pairs = sorted({(str(brand).strip().upper(), str(sku).strip().upper()) for brand, sku in brand_sku_pairs})
    pairs = [(brand, sku) for brand, sku in pairs if brand and sku]
    with get_clickhouse_client() as client:
        supplier_ids = _supplier_ids(client, supplier_list)
        if not supplier_ids or not pairs:
            return pd.DataFrame(columns=OFFER_COLUMNS)

        external_data = ExternalData(
            file_name="uploaded_pairs",
            data="\n".join(json.dumps(pair, ensure_ascii=False) for pair in pairs).encode("utf-8"),
            fmt="JSONCompactEachRow",
            structure=["brand String", "sku String"],
        )
        query = """
        WITH recent_prices AS (
            SELECT
                df.price, df.quantity, sl.name AS supplier_name, df.brand, df.sku, df.supid,
                row_number() OVER (
                    PARTITION BY df.brand, df.sku, df.supid
                    ORDER BY df.update_date DESC, df.price ASC, df.quantity DESC
                ) AS offer_rank
            FROM sup_stat.rmv_cross_dock AS df
            INNER JOIN (SELECT dif_id, name FROM sup_stat.sup_list FINAL) AS sl ON df.supid = sl.dif_id
            WHERE (df.brand, df.sku) IN (SELECT brand, sku FROM uploaded_pairs)
              AND df.update_date >= now() - INTERVAL %(days_lookback)s DAY
              AND df.supid IN %(supplier_ids)s
              AND df.quantity > 0
        ), ranked_suppliers AS (
            SELECT price, quantity, supplier_name, brand, sku, supid,
                row_number() OVER (
                    PARTITION BY brand, sku
                    ORDER BY price ASC, supplier_name ASC, supid ASC
                ) AS supplier_rank
            FROM recent_prices
            WHERE offer_rank = 1
        )
        SELECT price, quantity, supplier_name, brand, sku
        FROM ranked_suppliers
        WHERE supplier_rank <= 3
        ORDER BY brand, sku, price ASC, supplier_name ASC, supid ASC
        """
        result = client.query(
            query,
            parameters={"supplier_ids": supplier_ids, "days_lookback": days_lookback},
            external_data=external_data,
        )
    return pd.DataFrame(result.result_rows, columns=OFFER_COLUMNS)
