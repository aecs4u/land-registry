"""Inventory of parcel detail blocks that carry data.

The parcel read model declares a long list of blocks (``_PARCEL_DETAIL_BLOCKS``)
but only some are filled by ``_build_parcel_enrichment``. This test pins that
split with every external source stubbed, so a change in coverage is a visible,
deliberate edit instead of a silent one. See
``docs/ZORNADE_GAP_ANALYSIS.md (Appendix A)`` (Phase 0 and Phase 3).
"""

from land_registry import stats_service

REFERENCE = "H501_048600.E"

# Blocks the builder fills when its sources return data.
POPULATED_BLOCKS = {
    "basic",
    "cadastral",
    "address",
    "population",
    "demographics",
    "economics",
    "buildings",
    "opendata",
    "pvp",
    "valuation",
}

ENVELOPE_KEYS = {
    "available",
    "data",
    "source",
    "dataset_version",
    "model_version",
    "coverage",
    "coverage_status",
    "confidence",
    "spatial_resolution",
    "benchmarks",
    "match_method",
}


def _stub_sources(monkeypatch):
    parcel = {
        "type": "Feature",
        "properties": {
            "municipality_code": "H501",
            "sheet_number": "486",
            "urban_section": "A",
            "area_sqm": 3764.85,
        },
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[12.47, 41.89], [12.48, 41.89], [12.48, 41.90], [12.47, 41.90], [12.47, 41.89]]],
        },
    }
    monkeypatch.setattr(stats_service, "get_parcel_by_reference", lambda ref: parcel)
    monkeypatch.setattr(stats_service, "_get_postgres_stats_source", lambda: None)
    monkeypatch.setattr(
        stats_service,
        "get_buildings_for_parcel",
        lambda *args, **kwargs: {
            "available": True,
            "source": "SISTER SQLite",
            "buildings": [{"category": "A/2"}],
            "addresses": ["Via Roma 1"],
            "address_count": 1,
            "addresses_truncated": False,
            "address_source": "SISTER SQLite visura_properties.address",
        },
    )
    monkeypatch.setattr(
        stats_service,
        "get_opendata_for_parcel",
        lambda *args, **kwargs: {"available": True, "source": "OpenData", "records": [{"id": 1}]},
    )
    monkeypatch.setattr(
        stats_service,
        "get_pvp_for_parcel",
        lambda *args, **kwargs: {"available": True, "source": "PVP", "records": [{"id": 2}]},
    )
    monkeypatch.setattr(
        stats_service,
        "get_omi_zone_at_point",
        lambda *args, **kwargs: {"matched": True, "zone": "B31"},
    )
    monkeypatch.setattr(
        stats_service,
        "_census_section_for_parcel",
        lambda *args, **kwargs: {"type": "Feature", "properties": {"p1": 120, "pf1": 50}, "geometry": None},
    )


def _build(monkeypatch):
    _stub_sources(monkeypatch)
    return stats_service._build_parcel_enrichment(
        REFERENCE,
        municipality_override={"name": "Roma", "province": "Roma", "province_sigla": "RM"},
        omi_override={"quotes": [{"zona": "B31", "prezzo_min": 7400, "prezzo_max": 9700}]},
        income_override={"year": 2022, "taxpayers": 1000, "mean_taxable_income_eur": 25000, "income_distribution": []},
    )


def test_every_declared_block_has_the_common_envelope(monkeypatch):
    result = _build(monkeypatch)

    assert set(result["blocks"]) == set(stats_service._PARCEL_DETAIL_BLOCKS)
    for name, block in result["blocks"].items():
        assert ENVELOPE_KEYS <= set(block), name
        assert block["coverage"] in {"full", "partial", "unavailable"}, name
        assert block["coverage_status"] == block["coverage"], name


def test_populated_block_inventory_is_pinned(monkeypatch):
    result = _build(monkeypatch)

    populated = {name for name, block in result["blocks"].items() if block["available"]}

    assert populated == POPULATED_BLOCKS


def test_address_block_uses_cadastral_match_and_marks_cache_coverage_partial(monkeypatch):
    result = _build(monkeypatch)
    block = result["blocks"]["address"]

    assert block["available"] is True
    assert block["source"] == "SISTER SQLite visura_properties.address"
    assert block["match_method"] == "cadastral_reference"
    assert block["coverage"] == "partial"
    assert block["coverage_status"] == "partial"
    assert block["data"] == {"addresses": ["Via Roma 1"], "count": 1, "truncated": False}


def test_cached_or_capped_record_sources_are_not_labelled_complete(monkeypatch):
    result = _build(monkeypatch)

    for name in ("buildings", "opendata", "pvp"):
        block = result["blocks"][name]
        assert block["available"] is True
        assert block["coverage"] == "partial", name


def test_declared_but_empty_blocks_are_explicitly_unavailable(monkeypatch):
    result = _build(monkeypatch)

    empty = set(stats_service._PARCEL_DETAIL_BLOCKS) - POPULATED_BLOCKS
    assert empty, "every declared block is populated; update this inventory"
    for name in empty:
        block = result["blocks"][name]
        assert block["available"] is False, name
        assert block["data"] is None, name
        assert block["coverage"] == "unavailable", name
        assert block["coverage_status"] == "unavailable", name


def test_valuation_is_unavailable_when_nothing_matched(monkeypatch):
    """An empty OMI lookup must not report a populated valuation block."""
    _stub_sources(monkeypatch)
    monkeypatch.setattr(
        stats_service,
        "get_omi_zone_at_point",
        lambda *args, **kwargs: {"matched": False, "zone": None},
    )

    result = stats_service._build_parcel_enrichment(
        REFERENCE,
        municipality_override={"name": "Roma", "province": "Roma", "province_sigla": "RM"},
        omi_override={"quotes": []},
        income_override=None,
    )

    block = result["blocks"]["valuation"]
    assert block["available"] is False
    assert block["data"] is None
    assert block["coverage"] == "unavailable"
    assert block["coverage_status"] == "unavailable"


def test_valuation_is_available_with_a_matched_zone_but_no_quotes(monkeypatch):
    _stub_sources(monkeypatch)

    result = stats_service._build_parcel_enrichment(
        REFERENCE,
        municipality_override={"name": "Roma", "province": "Roma", "province_sigla": "RM"},
        omi_override={"quotes": []},
        income_override=None,
    )

    assert result["blocks"]["valuation"]["available"] is True


def test_solar_block_exposes_only_available_municipal_aggregates(monkeypatch):
    _stub_sources(monkeypatch)
    profile = {
        "pv_n_buildings": 125,
        "pv_pvout_pessimistic_kwh_year_total": 940000,
        "pv_pvout_modern_kwh_year_total": 1210000,
        "pv_high_viability_pct": 18.5,
        "pv_medium_viability_pct": 32.0,
        "pv_low_viability_pct": 21.5,
        "pv_not_eligible_pct": 28.0,
        "pv_observation_count": 110,
    }
    municipality_profile = {**profile, "solar_data_version": "solar-2026", "solar_updated_at": "2026-09-30"}
    result = stats_service._build_parcel_enrichment(
        REFERENCE,
        municipality_override={"name": "Roma", "province": "Roma", "province_sigla": "RM"},
        omi_override={"quotes": []},
        income_override=None,
        postgres_context_override={"municipality_profile": municipality_profile},
    )

    solar = result["blocks"]["solar"]
    assert solar["available"] is True
    assert solar["data"] == profile
    assert solar["spatial_resolution"] == "municipality"
    assert solar["match_method"] == "municipality"
    assert solar["source"] == "ISTAT / Eurostat municipality profile"
    assert solar["dataset_version"] == "solar-2026"
    assert solar["updated_at"] == "2026-09-30"


def test_census_distributions_require_complete_counts_and_urban_atlas_stays_gated(monkeypatch):
    _stub_sources(monkeypatch)
    census = {
        "type": "Feature",
        "properties": {
            "source_release": "ISTAT_2021",
            "p1": 100, "p83": 90,
            "p86": 10, "p87": 20, "p88": 25, "p89": 25, "p90": 10,
            "pf1": 40, "pf3": 10, "pf4": 10, "pf5": 8, "pf6": 6, "pf7": 4, "pf8": 2,
        },
        "geometry": None,
    }
    result = stats_service._build_parcel_enrichment(
        REFERENCE,
        municipality_override={"name": "Roma", "province": "Roma", "province_sigla": "RM"},
        omi_override={"quotes": []},
        income_override=None,
        postgres_context_override={"census": census},
    )

    education = result["blocks"]["education_distribution"]
    households = result["blocks"]["household_size_distribution"]
    assert education["available"] is True
    assert education["data"]["reference_year"] == 2021
    assert sum(item["count"] for item in education["data"]["items"]) == 90
    assert education["source"] == "ISTAT Permanent Census 2021 via aecs4u-stats PostgreSQL"
    assert households["available"] is True
    assert sum(item["count"] for item in households["data"]["items"]) == 40

    atlas = result["blocks"]["urban_atlas"]
    assert atlas["available"] is False
    assert atlas["reference_year"] == 2021
    assert atlas["reason"] == "source_not_provisioned"
    assert atlas["source_url"].endswith("urban-atlas-2021")


def test_census_distribution_does_not_normalise_non_reconciling_counts():
    assert stats_service._census_education_distribution({
        "p83": 100, "p86": 10, "p87": 20, "p88": 25, "p89": 30, "p90": 14,
    }) is None


def test_primary_panel_read_model_drops_legacy_duplicates_and_caps_report_preview():
    quotes = [{"zone": "B31", "price": index} for index in range(12)]
    payload = {
        "national_reference": REFERENCE,
        "parcel": {"geometry": {"type": "Polygon"}},
        "omi": {"quotes": quotes},
        "omi_zone": {"zone": "B31"},
        "census": {"properties": {"p1": 100}},
        "postgres_context": {"tax_facts": [{"year": 2025}]},
        "buildings": {"buildings": [{"category": "A/2"}]},
        "opendata": {"records": [{"id": 1}]},
        "pvp": {"records": [{"id": 2}]},
        "blocks": {
            "basic": {"available": True, "data": {"area_sqm": 1200}},
            "valuation": {"available": True, "data": {"zone": {"zone": "B31"}, "quotes": quotes}},
        },
        "read_model": {"cached": True},
        "source": "test",
    }

    result = stats_service.parcel_panel_read_model(payload)

    assert set(result) == {"national_reference", "blocks", "read_model", "source"}
    assert set(result["blocks"]) == {"basic", "valuation"}
    assert result["blocks"]["valuation"]["data"]["quote_count"] == 12
    assert result["blocks"]["valuation"]["data"]["quote_preview"] == quotes[:8]
    assert "quotes" not in result["blocks"]["valuation"]["data"]
