"""OMI quotes are read from the public v2 views by ISTAT municipality key."""

from __future__ import annotations

import asyncio

import pytest

from land_registry import stats_service as svc

FORBIDDEN = (
    "omi_ref_zone", "omi_fact_quotazioni", "omi.zone_", "omi.quotation_fact",
    "omi_v2.zone_", "omi_v2.quotation_fact",
)


@pytest.mark.parametrize(
    "sql",
    [svc._OMI_ZONE_HISTORY_SQL, svc._OMI_LATEST_PERIOD_SQL, svc._OMI_LATEST_QUOTES_SQL],
)
def test_queries_use_the_public_views_and_the_istat_key(sql):
    assert "omi_v2_ref.v_" in sql
    assert "quotation.istat_code = %s" in sql or "istat_code = %s" in sql
    for relation in FORBIDDEN:
        assert relation not in sql


def test_quote_queries_return_the_float_forms_the_api_has_always_returned():
    for sql in (svc._OMI_ZONE_HISTORY_SQL, svc._OMI_LATEST_QUOTES_SQL):
        assert "quotation.purchase_min::float8 AS prezzo_min" in sql
        assert "quotation.rental_max::float8 AS locazione_max" in sql


class _Source(svc._AsyncPostgresSource):
    def __init__(self, rows):
        super().__init__("postgresql://u@localhost/aecs4u-stats")
        self.rows = rows
        self.calls = []

    async def _fetchrow_in(self, database, sql, params=()):
        self.calls.append((database, params))
        return self.rows


def _resolve(source, value):
    return asyncio.run(source._omi_istat_code(value))


def test_numeric_input_is_already_an_istat_key():
    source = _Source(None)
    assert _resolve(source, "14047") == "014047"
    assert _resolve(source, "058091") == "058091"
    assert _resolve(source, "1234567") is None
    assert source.calls == []


def test_belfiore_code_is_resolved_through_the_istat_database():
    source = _Source({"code": "058091"})
    assert _resolve(source, "h501") == "058091"
    assert source.calls == [("istat", ("H501",))]


def test_unknown_or_blank_codes_resolve_to_nothing():
    assert _resolve(_Source(None), "Z999") is None
    assert _resolve(_Source({"code": "058091"}), "  ") is None


class _ZoneSource(svc._AsyncPostgresSource):
    def __init__(self):
        super().__init__("postgresql://u@localhost/aecs4u-stats")
        self.calls = []

    async def _relations_available(self, relations, *, database=None):
        return database == "omi" and relations == ("omi_v2_ref.v_zone_geometry",)

    async def _fetchrow_in(self, database, sql, params=()):
        self.calls.append((database, sql, params))
        return {
            "zone_code": "B1",
            "zone_description": "Centro storico",
            "source_feature_id": 123,
            "municipality_name": "Roma",
        }


@pytest.mark.asyncio
async def test_zone_lookup_uses_the_omi_export_and_municipality_guard():
    source = _ZoneSource()

    result = await source.omi_zone_at_point("Roma", 41.9, 12.5, "H501")

    assert result["matched"] is True
    assert result["zone"] == "B1"
    assert result["source"] == "Agenzia delle Entrate OMI v2 zone geometry export"
    database, sql, params = source.calls[0]
    assert database == "omi"
    assert "omi_v2_ref.v_zone_geometry" in sql
    assert "ST_Covers" in sql
    assert "cadastral_municipality_code" in sql
    assert params == (12.5, 41.9, "H501", "H501")
    assert "zornade" not in sql.lower()


class _QuoteSource(svc._AsyncPostgresSource):
    def __init__(self):
        super().__init__("postgresql://u@localhost/aecs4u-stats")
        self.calls = []

    async def _relations_available(self, relations, *, database=None):
        return database == "omi" and relations == (
            "omi_v2_ref.v_zone_period", "omi_v2_ref.v_quotation"
        )

    async def _omi_istat_code(self, _cadastral_code):
        return "058091"

    async def _fetchrow_in(self, database, sql, params=()):
        self.calls.append((database, sql, params))
        return {"anno": 2025, "semestre": 2}

    async def _fetch_in(self, database, sql, params=()):
        self.calls.append((database, sql, params))
        return [{
            "anno": 2025,
            "semestre": 2,
            "zona": "B1",
            "cod_tipologia": "20",
            "tipologia": "Abitazioni civili",
            "stato_conservazione": "NORMALE",
            "stato_prevalente": "NORMALE",
            "prezzo_min": 1800.0,
            "prezzo_max": 2300.0,
            "locazione_min": 7.5,
            "locazione_max": 10.0,
        }]


@pytest.mark.asyncio
async def test_quote_history_and_latest_quotes_use_the_omi_database_views():
    source = _QuoteSource()

    latest = await source.omi_quotes_by_cadastral_code("H501")
    history = await source.omi_zone_quote_history("H501", "B1")

    assert latest["quotes"][0]["prezzo_min"] == 1800.0
    assert latest["source"] == "Agenzia delle Entrate OMI via aecs4u-stats.omi foreign tables"
    assert history["quotes"][0]["period"] == "2025-S2"
    assert history["source"] == "Agenzia delle Entrate OMI via the omi source database"
    assert all(database == "omi" for database, _sql, _params in source.calls)
    assert any("omi_v2_ref.v_zone_period" in sql for _database, sql, _params in source.calls)
    assert any("omi_v2_ref.v_quotation" in sql for _database, sql, _params in source.calls)
    assert all("zornade" not in sql.lower() for _database, sql, _params in source.calls)
