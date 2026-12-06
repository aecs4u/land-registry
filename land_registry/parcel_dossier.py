"""Typst parcel dossier ("scheda tecnica particella").

This is the maintained PDF report. It replaces the ReportLab renderer in :mod:`land_registry.parcel_report`, which is
deprecated. The page structure follows the market-standard parcel data sheet (cover with locator map and key figures,
table of contents, summary, thematic sections, source register); the content is ours and stays evidence-first:

* every figure comes from a named section of the server read model and carries its source in the final register;
* a missing or unavailable dataset is stated as such, never rendered as zero or "low";
* nothing is fetched from the browser, so the PDF is reproducible from the parcel reference alone.

Valuable pieces carried over from the ReportLab implementation: locale-aware number formatting, parcel/profile
matching, the provenance register with catalogue licence status, the dataset version footer, the locator map and the
chart geometry (see :mod:`land_registry.parcel_dossier_svg`).

``build_dossier`` is a pure function of the gathered inputs, so it can be tested without a database; ``gather_inputs``
does the I/O; ``render_dossier_pdf`` compiles the Typst template with ``aecs4u-documents``.
"""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from contextvars import ContextVar
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

from land_registry import parcel_dossier_svg as svg
from land_registry.source_catalog import SourceCatalogEntry, find_source_catalog_entry

log = logging.getLogger(__name__)
_source_timing_collector: ContextVar[dict[str, float] | None] = ContextVar(
    "parcel_dossier_source_timings", default=None
)

TEMPLATES_DIR = Path(__file__).parent / "documents"
TEMPLATE_NAME = "parcel_dossier"
SOURCE_TIMEOUT_SECONDS = 8.0
NEIGHBOUR_LIMIT = 40

# -- labels ---------------------------------------------------------------------------------------------------------
# (italian, english). The template receives the resolved dictionary, so it contains no user-facing text itself.
_TEXT: dict[str, tuple[str, str]] = {
    "doc_title": ("Scheda tecnica particella", "Parcel data sheet"),
    "eyebrow": ("Identificativo catastale", "Cadastral identifier"),
    "contents": ("Cosa contiene", "What it contains"),
    "purpose_title": ("A cosa serve questo documento", "What this document is for"),
    "purpose_text": (
        "Documento informativo generato da fonti pubbliche, ciascuna indicata nel registro finale. "
        "Non sostituisce una visura catastale o una perizia professionale.",
        "Informational document generated from public sources, each listed in the final register. "
        "It is not a cadastral extract or a professional appraisal.",
    ),
    "confirmed_valuation_note": (
        "La superficie, la base di calcolo e la tipologia OMI sono state confermate dall'utente. Non sono state applicate conversioni netto/lordo, ponderazioni delle pertinenze o correzioni per piano/ascensore. Non è una perizia.",
        "The user confirmed the surface, calculation basis and OMI type. No net/gross conversion, accessory-area weighting or floor/lift adjustment was applied. This is not an appraisal.",
    ),
    "rooftop_screening_note": (
        "Scenario di screening, non progetto né capacità massima installabile. Le impronte OSM non descrivono falde, inclinazione, orientamento, ombreggiamento, ostacoli o capacità strutturale. I parametri economici sono illustrativi e non sono preventivi o tariffe previste.",
        "Screening scenario, not an installation design or maximum installable capacity. OSM footprints do not describe roof planes, pitch, orientation, shading, obstructions or structural capacity. Economic inputs are illustrative, not a quote or tariff forecast.",
    ),
    "rooftop_truncated_note": (
        "La risposta è limitata ai primi edifici mappati per superficie; altri edifici possono essere stati esclusi dal limite della richiesta.",
        "The response is limited to the largest mapped footprints; other buildings may have been omitted by the query limit.",
    ),
    "qr_caption": ("Apri la particella sulla mappa online", "Open the parcel on the online map"),
    "toc": ("Indice", "Contents"),
    "summary": ("Sintesi", "Summary"),
    "not_replace_title": ("Cosa questo documento non sostituisce", "What this document does not replace"),
    "not_replace_items": (
        "La visura catastale ufficiale (intestatari, diritti, rendita)|La planimetria e l'elaborato planimetrico|"
        "La verifica di conformità urbanistica ed edilizia",
        "The official cadastral extract (owners, rights, income)|The floor plan and planimetric drawing|"
        "Verification of planning and building compliance",
    ),
    "not_replace_footer": (
        "Per questi documenti: Agenzia delle Entrate o un professionista abilitato.",
        "For these documents: Agenzia delle Entrate or a qualified professional.",
    ),
    "footer_generated": ("Generato da AECS4U", "Generated by AECS4U"),
    "footer_disclaimer": (
        "Dati a titolo informativo. Verificare sempre con fonti ufficiali.",
        "For information only. Always verify against official sources.",
    ),
    "page_of": ("Pagina {n} di {total}", "Page {n} of {total}"),
    "report": ("Report", "Report"),
    "generated": ("Generato il", "Generated on"),
    # KPI labels
    "area": ("Superficie", "Area"),
    "omi_price": ("€/m² (OMI)", "€/m² (OMI)"),
    "seismic": ("Zona sismica", "Seismic zone"),
    "buildings": ("Edifici (SISTER)", "Buildings (SISTER)"),
    "perimeter": ("Perimetro", "Perimeter"),
    "density": ("Densità (ab/km²)", "Density (res./km²)"),
    "n_a": ("n.d.", "n/a"),
    # sections
    "sec_map": ("Mappa e inquadramento", "Map and location"),
    "sec_cadastre": ("Dati catastali e identificativi", "Cadastral data and identifiers"),
    "sec_location": ("Localizzazione", "Location"),
    "sec_municipality_profile": ("Profilo comunale", "Municipality profile"),
    "sec_buildings": ("Edifici e indirizzi", "Buildings and addresses"),
    "sec_osm_buildings": ("Copertura degli edifici OSM", "OSM building footprints"),
    "sec_risks": ("Rischi e vincoli", "Risks and constraints"),
    "sec_terrain": ("Terreno (TINITALY)", "Terrain (TINITALY)"),
    "sec_land_cover": ("Copertura del suolo (CORINE)", "Land cover (CORINE)"),
    "sec_population": ("Popolazione e demografia", "Population and demographics"),
    "sec_quality_of_life": ("Qualità della vita (provincia)", "Quality of life (province)"),
    "sec_income": ("Economia e redditi", "Economy and income"),
    "sec_solar": ("Potenziale solare comunale", "Municipal solar potential"),
    "sec_solar_scenario": ("Scenario fotovoltaico della particella", "Parcel PV scenario"),
    "sec_rooftop": ("Screening fotovoltaico per edificio", "Building rooftop PV screening"),
    "sec_nightlights": ("Luminosità notturna", "Night lights"),
    "sec_omi": ("Quotazioni OMI", "OMI quotations"),
    "omi_boundary_title": ("Confini delle zone OMI", "OMI zone boundaries"),
    "omi_boundary_note": (
        "La zona automatica usa confini OMI del periodo {vintage}; la geometria è approssimativa e va verificata.",
        "The automatic match uses OMI boundaries from {vintage}; the geometry is approximate and should be checked.",
    ),
    "sec_sources": ("Fonti, rilasci dei dataset e licenze", "Sources, dataset releases and licences"),
    "sec_personal": ("Appendice: dati personali", "Appendix: personal data"),
    # fields
    "f_reference": ("Riferimento catastale nazionale", "National cadastral reference"),
    "f_sheet": ("Foglio", "Sheet"),
    "f_parcel": ("Particella", "Parcel"),
    "f_section": ("Sezione urbana", "Urban section"),
    "f_code": ("Codice catastale del comune", "Cadastral municipality code"),
    "f_municipality": ("Comune", "Municipality"),
    "f_province": ("Provincia", "Province"),
    "f_province_code": ("Sigla provincia", "Province code"),
    "f_region": ("Regione", "Region"),
    "f_postcode": ("CAP", "Postcode"),
    "f_latest_population": ("Popolazione residente disponibile", "Latest available resident population"),
    "f_population_year": ("Anno di riferimento", "Reference year"),
    "f_provincial_capital": ("Capoluogo di provincia", "Provincial capital"),
    "f_official_website": ("Sito istituzionale", "Official website"),
    "f_istat": ("Codice ISTAT", "ISTAT code"),
    "f_nuts3": ("NUTS3", "NUTS3"),
    "f_residents": ("Residenti nel comune", "Municipal residents"),
    "f_qol_indicator": ("Indicatore ISTAT", "ISTAT indicator"),
    "f_qol_value": ("Valore", "Value"),
    "f_qol_period": ("Periodo di riferimento", "Reference period"),
    "f_qol_unit": ("Unità", "Unit"),
    "f_area": ("Superficie (m²)", "Area (m²)"),
    "f_perimeter": ("Perimetro (m)", "Perimeter (m)"),
    "f_release": ("Rilascio dati", "Data release"),
    "f_inspire": ("Identificativo INSPIRE", "INSPIRE identifier"),
    "f_centroid": ("Punto rappresentativo (lat, lng)", "Representative point (lat, lng)"),
    "f_zone": ("Zona OMI", "OMI zone"),
    "f_type": ("Tipologia", "Typology"),
    "f_state": ("Stato", "Condition"),
    "f_sale": ("Compravendita €/m²", "Sale €/m²"),
    "f_rent": ("Locazione €/m²·mese", "Rent €/m²·month"),
    "f_yield": ("Resa lorda", "Gross yield"),
    "f_percentile": ("Percentile", "Percentile"),
    "f_semester": ("Semestre", "Semester"),
    "f_residents_sec": ("Residenti (sezione)", "Residents (section)"),
    "f_households": ("Famiglie", "Households"),
    "f_dwellings": ("Abitazioni", "Dwellings"),
    "f_res_buildings": ("Edifici residenziali", "Residential buildings"),
    "f_employment": ("Occupazione 15–64", "Employment 15–64"),
    "f_tertiary": ("Istruzione terziaria", "Tertiary education"),
    "f_foreign": ("Residenti stranieri", "Foreign residents"),
    "f_vacant": ("Abitazioni vuote", "Vacant dwellings"),
    "f_hh_size": ("Dimensione media famiglia", "Average household size"),
    "f_census_section": ("Sezione di censimento 2021", "Census section 2021"),
    "f_land_cover_class": ("Classe prevalente", "Majority class"),
    "f_land_cover_code": ("Codice CORINE", "CORINE code"),
    "f_land_cover_share": ("Quota della particella", "Share of parcel"),
    "f_land_cover_coverage": ("Copertura cartografata", "Mapped coverage"),
    "f_elevation_min": ("Quota minima", "Minimum elevation"),
    "f_elevation_mean": ("Quota media", "Mean elevation"),
    "f_elevation_max": ("Quota massima", "Maximum elevation"),
    "f_elevation_range": ("Dislivello", "Elevation range"),
    "f_elevation_std": ("Deviazione standard della quota", "Elevation standard deviation"),
    "f_slope_mean": ("Pendenza media", "Mean slope"),
    "f_slope_max": ("Pendenza massima", "Maximum slope"),
    "f_terrain_tri": ("Indice medio di rugosità (TRI)", "Mean terrain ruggedness (TRI)"),
    "f_aspect_predominant": ("Esposizione prevalente", "Predominant aspect"),
    "f_aspect_mean": ("Esposizione media", "Mean aspect"),
    "f_terrain_samples": ("Campioni raster validi", "Valid raster samples"),
    "f_terrain_coverage": ("Copertura", "Coverage"),
    "f_income_year": ("Anno d'imposta", "Tax year"),
    "f_taxpayers": ("Contribuenti", "Taxpayers"),
    "f_mean_income": ("Reddito imponibile medio", "Mean taxable income"),
    "f_pv_high": ("Alta idoneità", "High viability"),
    "f_pv_medium": ("Media idoneità", "Medium viability"),
    "f_pv_low": ("Bassa idoneità", "Low viability"),
    "f_pv_not_eligible": ("Non idoneo", "Not eligible"),
    "f_pv_buildings": ("Edifici inclusi nella stima", "Buildings included in estimate"),
    "f_pv_capacity": ("Capacità fotovoltaica massima stimata", "Estimated maximum PV capacity"),
    "f_pv_output_pessimistic": ("Produzione annua (scenario prudenziale)", "Annual output (pessimistic scenario)"),
    "f_pv_output_modern": ("Produzione annua (scenario moderno)", "Annual output (modern scenario)"),
    "f_pv_per_resident": ("Produzione annua per residente", "Annual output per resident"),
    "f_scenario_system": ("Potenza impianto ipotizzata", "Assumed system size"),
    "f_scenario_yield": ("Produzione PVGIS per kWp", "PVGIS yield per kWp"),
    "f_scenario_generation": ("Produzione nel primo anno", "First-year generation"),
    "f_scenario_capex": ("Costo iniziale stimato", "Estimated upfront cost"),
    "f_scenario_npv": ("Valore attuale netto", "Net present value"),
    "f_scenario_lcoe": ("Costo livellato dell'energia", "Levelized cost of energy"),
    "f_scenario_payback": ("Rientro semplice", "Simple payback"),
    "f_scenario_discounted_payback": ("Rientro attualizzato", "Discounted payback"),
    "f_scenario_self_consumption": ("Autoconsumo ipotizzato", "Assumed self-consumption"),
    "f_scenario_lifetime": ("Durata dello scenario", "Scenario lifetime"),
    "f_scenario_assumption_source": ("Fonte delle ipotesi economiche", "Economic assumption source"),
    "f_scenario_assumption_date": ("Data di riferimento dei parametri", "Parameter reference date"),
    "f_scenario_assumption_version": ("Versione del parametro economico", "Economic parameter-set version"),
    "f_scenario_replacement": ("Costi di sostituzione esclusi", "Replacement costs excluded"),
    "rooftop_assumption_source": (
        "Valori illustrativi Land Registry basati su SolarScenarioAssumptions in land_registry/solar_economics.py; non sono prezzi o tariffe correnti.",
        "Land Registry illustrative defaults based on SolarScenarioAssumptions in land_registry/solar_economics.py; not current market prices or tariff forecasts.",
    ),
    "rooftop_replacement_assumption": (
        "Non sono inclusi i costi di sostituzione di inverter o moduli.",
        "No inverter or module replacement costs are included.",
    ),
    "f_scenario_install_cost": ("Costo installazione per kWp", "Installation cost per kWp"),
    "f_scenario_electricity_price": ("Prezzo energia autoconsumata", "Self-consumed electricity price"),
    "f_scenario_export_price": ("Prezzo energia immessa", "Export electricity price"),
    "f_scenario_maintenance": ("Manutenzione annua per kWp", "Annual maintenance per kWp"),
    "f_scenario_degradation": ("Degrado annuo", "Annual degradation"),
    "f_scenario_discount": ("Tasso di attualizzazione", "Discount rate"),
    "f_scenario_year": ("Anno", "Year"),
    "f_scenario_cash_flow": ("Flusso netto", "Net cash flow"),
    "f_scenario_cumulative": ("Flusso cumulato", "Cumulative cash flow"),
    "f_confirmed_total": ("Intervallo indicativo confermato", "Confirmed indicative value range"),
    "f_confirmed_surface": ("Superficie confermata", "Confirmed surface"),
    "f_confirmed_basis": ("Base della superficie", "Surface basis"),
    "f_confirmed_type": ("Tipologia OMI", "OMI property type"),
    "f_confirmed_zone": ("Zona OMI confermata", "Confirmed OMI zone"),
    "f_confirmed_state": ("Stato di conservazione OMI", "OMI conservation state"),
    "f_confirmed_rent": ("Canone annuo indicativo", "Indicative annual rent"),
    "f_confirmed_yield": ("Resa lorda prima di costi e imposte", "Gross yield before costs and taxes"),
    "f_recorded_balcony": ("Balcone registrato", "Recorded balcony"),
    "f_recorded_terrace": ("Terrazza registrata", "Recorded terrace"),
    "f_recorded_garden": ("Giardino registrato", "Recorded garden"),
    "f_recorded_cellar": ("Cantina registrata", "Recorded cellar"),
    "f_recorded_attic": ("Soffitta registrata", "Recorded attic"),
    "f_recorded_floor": ("Piano registrato", "Recorded floor"),
    "f_recorded_lift": ("Ascensore registrato", "Recorded lift"),
    "recorded_valuation_inputs_note": ("Le pertinenze, il piano e l'ascensore sono registrati per la revisione e non modificano il calcolo.", "Accessory areas, floor and lift are recorded for review and do not change the calculation."),
    "f_roof_building": ("Edificio OSM", "OSM building"),
    "f_roof_area": ("Impronta nel perimetro della particella", "Footprint clipped to parcel"),
    "f_roof_capacity": ("Intervallo di potenza di screening", "Screened capacity range"),
    "f_roof_orientation_scenarios": ("Scenari PVGIS di orientamento", "PVGIS orientation scenarios"),
    "f_roof_east": ("Est", "East"),
    "f_roof_south": ("Sud", "South"),
    "f_roof_west": ("Ovest", "West"),
    "f_roof_tilt": ("Inclinazione ipotizzata", "Assumed tilt"),
    "f_roof_losses": ("Perdite di sistema ipotizzate", "Assumed system losses"),
    "f_roof_technology": ("Tecnologia dei moduli", "PV module technology"),
    "f_roof_crystalline": ("Silicio cristallino", "Crystalline silicon"),
    "f_roof_production": ("Produzione annua stimata", "Estimated annual production"),
    "f_roof_capex": ("Costo iniziale illustrativo", "Illustrative upfront cost"),
    "f_roof_npv": ("Valore attuale netto illustrativo", "Illustrative net present value"),
    "f_roof_lcoe": ("Costo livellato illustrativo", "Illustrative levelized cost"),
    "f_roof_payback": ("Rientro semplice illustrativo", "Illustrative simple payback"),
    "f_roof_count": ("Edifici mappati", "Mapped buildings"),
    "f_roof_included": ("Edifici con stima", "Buildings with estimates"),
    "f_roof_unavailable": ("Edifici senza stima", "Buildings without estimates"),
    "rooftop_building_unavailable": ("Screening non disponibile per questo edificio.", "Screening is unavailable for this building."),
    "f_scenario_generation_short": ("Produzione", "Generation"),
    "f_scenario_revenue": ("Ricavi", "Revenue"),
    "f_nightlights_radiance": ("Radiazione annuale", "Annual radiance"),
    "f_nightlights_year": ("Anno di osservazione", "Observation year"),
    "f_nightlights_pixels": ("Pixel validi", "Valid pixels"),
    "f_nightlights_method": ("Metodo di campionamento", "Sampling method"),
    "f_seismic_zone": ("Zona sismica del comune", "Municipal seismic zone"),
    "f_landslide": ("Frane (comune): aree P3+P4, % del territorio", "Landslides (municipality): P3+P4 areas, % of territory"),
    "f_flood": ("Alluvioni (comune): scenario P2, % del territorio", "Floods (municipality): P2 scenario, % of territory"),
    "f_pga": ("PGA attesa (INGV MPS04)", "Expected PGA (INGV MPS04)"),
    "f_composite_risk": ("Indice comunale di pericolosità", "Municipal hazard context index"),
    "f_protection_records": ("Vincoli e beni tutelati", "Protection records"),
    "f_protection_landscape_coverage": ("Copertura della fonte paesaggistica", "Landscape source coverage"),
    "f_protection_heritage_coverage": ("Copertura della fonte sui beni culturali", "Cultural heritage source coverage"),
    "f_protection_category": ("Categoria normativa", "Legal category"),
    "f_protection_act": ("Atto o decreto", "Act or decree"),
    "f_protection_overlap": ("Sovrapposizione con la particella", "Parcel overlap"),
    "f_protection_relation": ("Relazione con la particella", "Relation to parcel"),
    "f_protection_distance": ("Distanza dalla particella", "Distance from parcel"),
    "f_protection_distance_method": ("Metodo di distanza", "Distance method"),
    "f_protection_geometry_type": ("Tipo di geometria della fonte", "Source geometry type"),
    "f_protection_geometry_precision": ("Precisione della geometria", "Geometry precision"),
    "f_protection_source": ("Fonte", "Source"),
    "f_source_record": ("Scheda della fonte", "Source record"),
    "f_hazard_landslide": ("Frane sulla particella: classe più alta", "Landslide on the parcel: highest class"),
    "f_hazard_flood": ("Alluvioni sulla particella: scenario più alto", "Flood on the parcel: highest scenario"),
    "f_coastal_period": ("Classificazione ISPRA 2006–2020", "ISPRA 2006–2020 classification"),
    "f_coastal_nearest": ("Tratto cartografato più vicino", "Nearest mapped segment"),
    "f_coastal_count": ("Tratti entro 1 km", "Segments within 1 km"),
    "f_coastal_accuracy": ("Accuratezza posizionale dichiarata", "Reported positional accuracy"),
    "f_coastal_threshold": ("Soglia di classificazione", "Classification threshold"),
    "f_subsidence_class": ("Classe di movimento (EGMS)", "Movement class (EGMS)"),
    "f_subsidence_velocity": ("Velocità verticale media", "Mean vertical velocity"),
    "f_buildings_count": ("Edifici registrati", "Recorded buildings"),
    "f_osm_building_count": ("Impronte di edifici mappate", "Mapped building footprints"),
    "f_osm_footprint_area": ("Superficie delle impronte nella particella", "Footprint area inside parcel"),
    "f_osm_coverage": ("Superficie della particella coperta", "Parcel area covered"),
    "f_land_count": ("Terreni registrati", "Recorded land records"),
    "f_addresses": ("Indirizzi", "Addresses"),
    "sec_anncsu_addresses": ("Numeri civici georeferenziati (ANNCSU)", "Geocoded civic addresses (ANNCSU)"),
    "f_coordinate_method": ("Metodo di georeferenziazione", "Coordinate method"),
    "f_municipality_coordinate_coverage": ("Copertura coordinate nel comune", "Municipality coordinate coverage"),
    "f_anncsu_match": ("Esito della corrispondenza civici", "Civic-address match result"),
    "anncsu_coverage_full": ("Copertura coordinate quasi completa", "Coordinate coverage is nearly complete"),
    "anncsu_coverage_partial": ("Copertura coordinate parziale", "Coordinate coverage is partial"),
    "anncsu_coverage_unknown": ("Copertura coordinate non nota", "Coordinate coverage is unknown"),
    "anncsu_method_1": ("Rilievo sul campo, accuratezza stimata < 5 m", "Field survey, estimated accuracy < 5 m"),
    "anncsu_method_2": ("Rilievo sul campo, accuratezza stimata ≥ 5 m", "Field survey, estimated accuracy ≥ 5 m"),
    "anncsu_method_3": ("Derivazione indiretta, accuratezza stimata < 5 m", "Indirect mapping, estimated accuracy < 5 m"),
    "anncsu_method_4": ("Derivazione indiretta, accuratezza stimata ≥ 5 m", "Indirect mapping, estimated accuracy ≥ 5 m"),
    "anncsu_method_5": ("Derivazione indiretta tramite Portale per i Comuni", "Indirect mapping via Portale per i Comuni"),
    "f_label": ("Nome di riferimento", "Reference name"),
    "f_status": ("Stato", "Status"),
    "f_priority": ("Priorità", "Priority"),
    "f_favorite": ("Preferita", "Favourite"),
    "f_tags": ("Etichette", "Tags"),
    "f_notes": ("Note", "Notes"),
    "yes": ("Sì", "Yes"),
    "no": ("No", "No"),
    # notes and states
    "unavailable": ("Dato non disponibile", "Data not available"),
    "not_reported": ("Non riportato", "Not reported"),
    "no_match": ("Nessuna corrispondenza per questa particella", "No match for this parcel"),
    "map_caption": (
        "Contorno della particella (verde) e particelle confinanti (grigio) dalla geometria catastale. "
        "Schema indicativo, non un rilievo.",
        "Parcel outline (green) and neighbouring parcels (grey) from the cadastral geometry. Indicative diagram, not a survey.",
    ),
    "modelled_note": (
        "Valori riferiti alla sezione di censimento, non osservazioni sulla particella.",
        "Values refer to the census section, not observations of this parcel.",
    ),
    "zone_note": (
        "Intervallo di quotazione della zona OMI: non è una stima di valore della particella né di sviluppo.",
        "Quotation range of the OMI zone: it is not a valuation of the parcel nor a development appraisal.",
    ),
    "seismic_note": (
        "Zona sismica a scala comunale e PGA a griglia: non sono una valutazione ingegneristica della particella.",
        "Municipal seismic zone and gridded PGA are not an engineering assessment of the parcel.",
    ),
    "composite_risk_note": (
        "Indice euristico comunale con componenti disponibili pesate in modo uguale; i componenti mancanti sono esclusi. Non è una probabilità, una stima per la particella o una valutazione ingegneristica.",
        "Heuristic municipality-level index with equal weights for available components; missing components are excluded. It is not a probability, a parcel estimate or an engineering assessment.",
    ),
    "protection_note": (
        "Dati di fonte, non un certificato legale; verificare con la Soprintendenza competente.",
        "Source data, not a legal certificate; confirm with the competent Soprintendenza.",
    ),
    "protection_coverage_full": ("Copertura completa della particella", "Full parcel coverage"),
    "protection_coverage_unknown": ("Copertura non verificata; il mancato riscontro non esclude un vincolo", "Coverage not confirmed; no match does not rule out a constraint"),
    "protection_no_records": ("Nessun record interseca la particella nelle fonti coperte", "No source record intersects the parcel in the covered sources"),
    "protection_unresolved": ("Non determinato: la copertura della fonte non è confermata", "Not determined: source coverage is not confirmed"),
    "protection_invalid_geometry": ("Sovrapposizione non calcolata: geometria della fonte non valida", "Overlap not calculated: source geometry is invalid"),
    "protection_point_geometry": ("Record puntuale; la sovrapposizione areale non si applica", "Point record; area overlap does not apply"),
    "protection_non_binding": ("Record di catalogo; non costituisce un vincolo cogente", "Catalogue record; not a binding constraint"),
    "protection_truncated": ("Oltre 100 record intersecano la particella; l'elenco è incompleto", "More than 100 records intersect the parcel; the list is truncated"),
    "coastal_note": (
        "La dinamica costiera descrive le variazioni osservate tra il 2006 e il 2020; non è una previsione attuale. "
        "Un tratto non trovato non dimostra l'assenza di erosione.",
        "Coastal change describes observations from 2006 to 2020; it is not a current forecast. "
        "No mapped segment does not establish absence of erosion.",
    ),
    "coastal_coverage_note": (
        "Il dataset esclude alcuni tratti di costa a dinamica molto variabile, comprese parti del delta del Po e della costa friulana.",
        "The dataset excludes some highly variable coastal segments, including parts of the Po Delta and Friulian coast.",
    ),
    "coastal_partial": (
        "La ricerca locale ha raggiunto il limite di elementi; il risultato è parziale.",
        "The local query reached its candidate limit; this result is partial.",
    ),
    "buildings_note": (
        "Edifici e indirizzi provengono dalla cache SISTER abbinata per comune, foglio e particella: la copertura può essere incompleta.",
        "Buildings and addresses come from the SISTER cache matched by municipality, sheet and parcel; coverage may be incomplete.",
    ),
    "buildings_none": (
        "Nessun record SISTER per questa particella: non significa assenza di edifici. Verificare con visura catastale.",
        "No SISTER record for this parcel: this does not mean there are no buildings. Verify with a cadastral extract.",
    ),
    "anncsu_unmatched": (
        "Nessun punto ANNCSU georeferenziato ricade nella particella. Il risultato non dimostra che sia priva di indirizzo.",
        "No geocoded ANNCSU point falls inside the parcel. This does not show that it has no address.",
    ),
    "anncsu_no_point": (
        "Nessun punto civico è disponibile per questa particella.",
        "No civic-address point is available for this parcel.",
    ),
    "anncsu_partial_unmatched": (
        "Nessun punto corrispondente è stato trovato prima del limite di ricerca; il risultato è parziale.",
        "No matching point was found before the search limit; the result is partial.",
    ),
    "anncsu_note": (
        "Le coordinate sono fornite dai comuni e possono mancare per alcuni numeri civici; la copertura comunale è indicativa.",
        "Municipalities supply the coordinates, and some civic addresses may have none; municipal coverage is an indication only.",
    ),
    "anncsu_partial": (
        "La ricerca ha raggiunto un limite; l'elenco può essere incompleto.",
        "The query reached a limit; the list may be incomplete.",
    ),
    "osm_buildings_note": (
        "Le impronte OpenStreetMap sono mappate dalla comunità e la copertura può essere incompleta. Le aree sono tagliate sul confine della particella; le geometrie sovrapposte sono conteggiate una sola volta.",
        "OpenStreetMap building footprints are community mapped and coverage may be incomplete. Areas are clipped to the parcel boundary; overlapping geometries are counted once.",
    ),
    "history_none": ("Storico OMI non disponibile per questa zona.", "OMI history is not available for this zone."),
    "hazard_parcel": (
        "Pericolosità frane e alluvioni a scala di particella",
        "Landslide and flood hazard at parcel scale",
    ),
    "income_note": (
        "Dati IRPEF a scala comunale: non descrivono i redditi di chi abita nella particella.",
        "IRPEF data are municipal aggregates; they do not describe the incomes of people living on the parcel.",
    ),
    "land_cover_note": (
        "CLC 2018 ha un'unità minima di mappatura di 25 ha e una larghezza minima di 100 m; descrive il contesto generale del suolo, non un rilievo della particella né la classificazione di un edificio.",
        "CLC 2018 has a 25 ha minimum mapping unit and a 100 m minimum width; this is broad land-cover context, not a parcel survey or building classification.",
    ),
    "land_cover_not_built": (
        "Dati CORINE regionali non installati su questo server.",
        "Regional CORINE data are not installed on this server.",
    ),
    "land_cover_no_match": (
        "Nessun poligono CORINE interseca questa particella; la classe è sconosciuta.",
        "No CORINE polygon intersects this parcel; its class is unknown.",
    ),
    "terrain_note": (
        "TINITALY è un modello del terreno a 10 m privo degli edifici. Fornisce contesto generale, non un rilievo della particella né una valutazione ingegneristica.",
        "TINITALY is a 10 m bare-earth terrain model. It is context, not a parcel survey or engineering assessment.",
    ),
    "terrain_not_built": (
        "Dati altimetrici TINITALY non installati per questa regione.",
        "TINITALY terrain data are not installed for this region.",
    ),
    "terrain_no_match": (
        "Nessuna cella altimetrica TINITALY valida per questa particella.",
        "No valid TINITALY elevation cells were found for this parcel.",
    ),
    "terrain_point_fallback": (
        "È stato campionato un punto rappresentativo perché nessun centro di cella raster ricade nella particella.",
        "A representative point was sampled because no raster cell centre falls inside this parcel.",
    ),
    "terrain_flat": ("Pianeggiante", "Flat"),
    "solar_scope_note": (
        "Aggregati riferiti al comune: non sono stime per questa particella, per un edificio o per un tetto.",
        "Municipal aggregates only; these are not estimates for this parcel, a building or a roof.",
    ),
    "solar_scenario_note": (
        "La resa deriva dal potenziale solare medio comunale esposto da aecs4u-stats e basato su PVGIS; non è una stima per questa particella, edificio o tetto. Potenza, autoconsumo, prezzi e costi derivano dagli input dello scenario. I flussi non simulano profili orari, ombreggiamento o vincoli tecnici; sono al lordo di imposte, incentivi, finanziamento e sostituzione dell'inverter.",
        "Yield comes from the municipality-wide PVGIS-derived solar potential exposed by aecs4u-stats; it is not an estimate for this parcel, building or roof. Capacity, self-consumption, prices and costs come from the scenario inputs. Cash flows do not model hourly demand, shading or technical constraints and exclude taxes, incentives, financing and inverter replacement.",
    ),
    "solar_scenario_unavailable": (
        "Il potenziale solare comunale non è disponibile; lo scenario non è stato incluso in questo PDF.",
        "Municipal solar potential is unavailable; the scenario was not included in this PDF.",
    ),
    "municipality_profile_note": (
        "Dati riferiti all'intero comune. La serie storica può avere anni mancanti e non descrive la particella.",
        "Figures refer to the whole municipality. The series may have missing years and does not describe the parcel.",
    ),
    "quality_of_life_note": (
        "Indicatori ISTAT riferiti alla provincia (NUTS3), non al comune o alla particella. È mostrata l'ultima edizione annuale; i periodi di riferimento variano tra indicatori. Nomi e unità seguono la pubblicazione ISTAT; il supplemento COVID è escluso.",
        "ISTAT indicators refer to the province (NUTS3), not the municipality or parcel. The latest annual edition is shown; reference periods vary by indicator. Names and units follow the ISTAT release; the COVID supplement is omitted.",
    ),
    "qol_cluster_wealth_consumption": ("Ricchezza e consumi", "Wealth and consumption"),
    "qol_cluster_business_work": ("Imprese e lavoro", "Business and work"),
    "qol_cluster_environment_services": ("Ambiente e servizi", "Environment and services"),
    "qol_cluster_demography_society": ("Demografia e società", "Demography and society"),
    "qol_cluster_justice_safety": ("Giustizia e sicurezza", "Justice and safety"),
    "qol_cluster_culture_leisure": ("Cultura e tempo libero", "Culture and leisure"),
    "nightlights_note": (
        "NASA Black Marble usa una griglia di circa 460 m. La radiazione annuale è un indicatore su scala ampia e può non rappresentare l'illuminazione della particella o di un edificio.",
        "NASA Black Marble uses a roughly 460 m grid. Annual radiance is a broad-area proxy and may not represent lighting on the parcel or a building.",
    ),
    "nightlights_unmatched": (
        "Nessun pixel valido di buona qualità per questa particella; i dati mancanti o fuori copertura non sono considerati pari a zero.",
        "No good-quality pixel is available for this parcel; missing or out-of-coverage data are not treated as zero.",
    ),
    "nightlights_point_method": ("pixel del punto rappresentativo", "representative-point pixel"),
    "nightlights_mean_method": ("media dei pixel nella particella", "mean of parcel pixels"),
    "chart_age": ("Popolazione della sezione per fascia di età", "Section population by age group"),
    "chart_municipality_population": ("Popolazione residente nel comune per anno", "Municipal resident population by year"),
    "chart_income_dist": ("Contribuenti per fascia di reddito, quota sul totale (%)", "Taxpayers per income bracket, share of total (%)"),
    "chart_income_avg": ("Reddito imponibile medio per ambito (€)", "Mean taxable income by area (€)"),
    "chart_omi_range": ("Intervalli di compravendita OMI per tipologia (€/m²)", "OMI sale ranges per typology (€/m²)"),
    "chart_omi_history": ("Storico compravendita OMI, valori min–max per semestre (€/m²)", "OMI sale history, min–max per semester (€/m²)"),
    "income_nation": ("Italia", "Italy"),
    "income_region": ("Regione", "Region"),
    "income_province": ("Provincia", "Province"),
    "income_municipality": ("Comune", "Municipality"),
    # source register
    "r_source": ("Fonte", "Source"),
    "r_provider": ("Fornitore in catalogo", "Catalogue provider"),
    "r_url": ("URL fornitore", "Provider URL"),
    "r_vintage": ("Rilascio / vintage", "Dataset release / vintage"),
    "r_match_method": ("Metodo di corrispondenza", "Match method"),
    "r_spatial_resolution": ("Risoluzione spaziale", "Spatial resolution"),
    "r_dataset": ("Versione dataset", "Dataset version"),
    "r_model": ("Versione modello", "Model version"),
    "r_updated": ("Aggiornato", "Updated"),
    "r_licence": ("Licenza", "Licence"),
    "r_licence_status": ("Stato verifica licenza", "Licence review status"),
    "r_terms": ("URL condizioni d'uso", "Use terms URL"),
    "r_citation": ("Citazione", "Citation"),
    "r_attribution": ("Attribuzione", "Attribution"),
    "r_no_match": ("Nessuna corrispondenza in catalogo", "No catalogue match"),
    "r_not_available": ("Non disponibile", "Not available"),
    "r_not_reported_meta": ("Non riportato nei metadati della fonte", "Not reported in source metadata"),
    "r_register_note": (
        "Il registro elenca i metadati di fonte allegati ai dati usati in questo documento. Le versioni non riportate "
        "dalla fonte non vengono inventate.",
        "The register lists the source metadata attached to the data used in this document. Versions the source does "
        "not report are not invented.",
    ),
    "r_versions": ("Versioni dataset/modello", "Dataset/model versions"),
    "r_no_versions": ("Nessuna versione di dataset o modello riportata.", "No dataset or model version was reported."),
}

_LICENCE_STATUS: dict[str, tuple[str, str]] = {
    "official_terms_reviewed": ("Condizioni ufficiali del fornitore verificate", "Official provider terms reviewed"),
    "official_methodology_reviewed": ("Metodologia ufficiale del fornitore verificata", "Official provider methodology reviewed"),
    "official_general_policy_reviewed": (
        "Politica generale sui dati verificata; licenza del prodotto da verificare",
        "Official general data policy reviewed; product licence pending",
    ),
    "official_policy_scope_reviewed": (
        "Ambito della politica verificato; condizioni del prodotto da verificare",
        "Official policy scope reviewed; product-specific terms pending",
    ),
    "official_reuse_policy_reviewed": (
        "Politica di riuso verificata; nessuna licenza dichiarata",
        "Official reuse policy reviewed; no licence name asserted",
    ),
    "official_service_access_reviewed": (
        "Accesso al servizio verificato; condizioni di riuso da verificare",
        "Official service access reviewed; data reuse terms pending",
    ),
    "official_public_access_reviewed": (
        "Guida all'accesso pubblico verificata; licenza di riuso non indicata",
        "Official public-access guide reviewed; reuse licence not stated",
    ),
    "provider_product_page_reviewed": ("Pagina prodotto del fornitore verificata", "Provider product page reviewed"),
    "upstream_contract_review_pending": (
        "Contratto del pacchetto a monte; verifica condizioni del fornitore in sospeso",
        "Upstream package contract; provider terms review pending",
    ),
    "adapter_declaration_review_pending": (
        "Dichiarazione dell'adattatore; verifica condizioni ufficiali in sospeso",
        "Adapter declaration; official provider terms review pending",
    ),
    "citation_verified_license_pending": (
        "Citazione del fornitore verificata; licenza da verificare",
        "Provider citation verified; licence review pending",
    ),
    "provider_terms_review_pending": ("Verifica condizioni del fornitore in sospeso", "Provider terms review pending"),
}


def labels(locale: str | None) -> dict[str, str]:
    """Resolved label dictionary for ``locale`` (Italian by default)."""
    index = 1 if (locale or "it").lower().startswith("en") else 0
    return {key: pair[index] for key, pair in _TEXT.items()}


# -- formatting (ported from the ReportLab report) ------------------------------------------------------------------


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number == number else None  # NaN


def format_number(value: Any, locale: str | None = None, decimals: int | None = None) -> str:
    """Group thousands with the locale's separators (``1.298,56`` for Italian, ``1,298.56`` otherwise)."""
    number = float(value)
    if decimals is None:
        decimals = 0 if number == int(number) else 2
    text = f"{number:,.{decimals}f}"
    if (locale or "it").lower().startswith("it"):
        text = text.replace(",", "\x00").replace(".", ",").replace("\x00", ".")
    return text


def _fmt(value: Any, locale: str, decimals: int | None = None, unit: str = "") -> str | None:
    number = _number(value)
    if number is None:
        return None
    return f"{format_number(number, locale, decimals)}{(' ' + unit) if unit else ''}"


def _fmt_scaled(value: Any, locale: str, unit: str, kilo_unit: str, mega_unit: str) -> str | None:
    """Format large municipal totals without changing their stated units."""
    number = _number(value)
    if number is None:
        return None
    if number >= 1_000_000:
        return _fmt(number / 1_000_000, locale, 1, mega_unit)
    if number >= 1_000:
        return _fmt(number / 1_000, locale, 1, kilo_unit)
    return _fmt(number, locale, 0, unit)


def _pct(value: Any, locale: str, decimals: int = 1) -> str | None:
    return _fmt(value, locale, decimals, "%")


def _range(low: Any, high: Any, locale: str, decimals: int = 0) -> str | None:
    lo, hi = _number(low), _number(high)
    if lo is None or hi is None:
        return None
    if lo == hi:
        return format_number(lo, locale, decimals)
    return f"{format_number(lo, locale, decimals)}–{format_number(hi, locale, decimals)}"


def _range_unit(low: Any, high: Any, locale: str, decimals: int, unit: str) -> str | None:
    value = _range(low, high, locale, decimals)
    return f"{value} {unit}" if value is not None else None


_BRACKET_PREFIX = {"over": "> ", "under": "< ", "le": "≤ "}


def bracket_label(raw: Any) -> str:
    """``10_15k`` → ``10–15 k€``, ``over_120k`` → ``> 120 k€``, ``le_0`` → ``≤ 0``."""
    text = str(raw)
    for prefix, symbol in _BRACKET_PREFIX.items():
        if text.startswith(prefix + "_"):
            text = symbol + text[len(prefix) + 1 :]
            break
    text = text.replace("_", "–")
    return text[:-1] + " k€" if text.endswith("k") else text


def profile_matches_parcel(parcel: dict[str, Any], profile: dict[str, Any] | None) -> bool:
    """Avoid attaching reference-keyed enrichment to a different duplicate polygon."""
    if not isinstance(profile, dict):
        return False
    modeled = profile.get("parcel")
    if not isinstance(modeled, dict):
        return False
    props, modeled_props = parcel.get("properties") or {}, modeled.get("properties") or {}
    parcel_id, modeled_id = parcel.get("id", props.get("id")), modeled.get("id", modeled_props.get("id"))
    if parcel_id is not None and modeled_id is not None:
        return str(parcel_id) == str(modeled_id)
    geometry, modeled_geometry = parcel.get("geometry"), modeled.get("geometry")
    if isinstance(geometry, dict) and isinstance(modeled_geometry, dict):
        try:
            from shapely.errors import ShapelyError
            from shapely.geometry import shape

            return shape(geometry).equals(shape(modeled_geometry))
        except (ShapelyError, TypeError, ValueError):
            return False
    return False


# -- provenance register (ported) -----------------------------------------------------------------------------------


def _licence_status(entry: SourceCatalogEntry | None, reported: bool, locale: str) -> str:
    index = 1 if locale.startswith("en") else 0
    if entry is None:
        if reported:
            return (
                "Nessuna corrispondenza in catalogo; la licenza dichiarata non è stata verificata in modo indipendente",
                "No catalogue match; reported licence has not been independently reviewed",
            )[index]
        return (
            "Nessuna corrispondenza in catalogo; occorre verificare fornitore e licenza",
            "No catalogue match; provider and licence review required",
        )[index]
    pair = _LICENCE_STATUS.get(entry.license_basis, _LICENCE_STATUS["provider_terms_review_pending"])
    return pair[index]


def source_register_rows(source: Any, metadata: dict[str, Any], locale: str) -> list[list[str]]:
    """Catalogue data combined with response-specific provenance, without inventing vintages."""
    text = labels(locale)
    source_text = source if isinstance(source, str) and source.strip() else text["not_reported"]
    entry = find_source_catalog_entry(source_text)
    reported = metadata.get("license") or metadata.get("licence")
    catalogue_licence = entry.license_name if entry is not None else None
    missing = text["r_not_reported_meta"]
    rows = [
        [text["r_source"], source_text],
        [text["r_provider"], entry.display_name if entry else text["r_no_match"]],
        [text["r_url"], entry.provider_url if entry else text["r_not_available"]],
        [text["r_vintage"], str(metadata.get("data_vintage") or missing)],
        [text["r_dataset"], str(metadata.get("dataset_version") or metadata.get("data_vintage") or missing)],
        [text["r_model"], str(metadata.get("model_version") or missing)],
        [text["r_updated"], str(metadata.get("updated_at") or missing)],
        [text["r_licence"], str(reported or catalogue_licence or text["r_not_reported_meta"])],
        [text["r_licence_status"], _licence_status(entry, bool(reported), locale)],
    ]
    if metadata.get("match_method"):
        rows.append([text["r_match_method"], str(metadata["match_method"])])
    if metadata.get("spatial_resolution"):
        rows.append([text["r_spatial_resolution"], str(metadata["spatial_resolution"])])
    if entry is not None and entry.terms_url:
        rows.append([text["r_terms"], entry.terms_url])
    if entry is not None and entry.citation:
        rows.append([text["r_citation"], entry.citation])
    if entry is not None and entry.attribution_text:
        rows.append([text["r_attribution"], entry.attribution_text])
    return rows


def _provenance(source: Any, payload: dict[str, Any] | None, **extra: Any) -> dict[str, Any]:
    payload = payload or {}
    keys = (
        "dataset_version", "data_vintage", "model_version", "license", "licence", "updated_at",
        "match_method", "spatial_resolution",
    )
    meta = {key: payload.get(key) for key in keys if payload.get(key)}
    meta.update({key: value for key, value in extra.items() if value})
    return {"source": source or payload.get("source"), "metadata": meta}


# -- inputs ---------------------------------------------------------------------------------------------------------


def representative_point(geometry: Any) -> tuple[float, float] | None:
    """(lat, lng) of a point inside the geometry, or ``None``."""
    try:
        from shapely.geometry import shape

        point = shape(geometry).representative_point()
        return float(point.y), float(point.x)
    except Exception:  # noqa: BLE001 - any malformed geometry simply has no point
        return None


async def _safe(awaitable: Awaitable[Any], name: str, timeout: float = SOURCE_TIMEOUT_SECONDS) -> Any:
    """Await one source; a failing or slow source degrades to ``None`` and never fails the report."""
    started = time.perf_counter()
    try:
        result = await asyncio.wait_for(awaitable, timeout=timeout)
    except Exception as exc:  # noqa: BLE001
        elapsed_ms = (time.perf_counter() - started) * 1000
        collector = _source_timing_collector.get()
        if collector is not None:
            collector[name] = elapsed_ms
        log.warning("Dossier source %s unavailable after %.0f ms: %s", name, elapsed_ms, exc)
        return None
    elapsed_ms = (time.perf_counter() - started) * 1000
    collector = _source_timing_collector.get()
    if collector is not None:
        collector[name] = elapsed_ms
    if elapsed_ms >= 500:
        log.info("Dossier source timing source=%s elapsed_ms=%.0f", name, elapsed_ms)
    return result


@contextmanager
def collect_source_timings() -> Iterator[dict[str, float]]:
    """Collect source durations for one report request, including child tasks."""
    timings: dict[str, float] = {}
    token = _source_timing_collector.set(timings)
    try:
        yield timings
    finally:
        _source_timing_collector.reset(token)


async def gather_inputs(
    reference: str,
    parcel: dict[str, Any],
    *,
    neighbours: list[Any] | None = None,
    solar_scenario: Any = None,
    include_rooftop_pv: bool = False,
) -> dict[str, Any]:
    """Collect every server-side source the dossier uses. Missing sources are ``None``."""
    from land_registry import stats_service

    props = parcel.get("properties") or {}
    geometry = parcel.get("geometry")
    code = str(props.get("municipality_code") or reference.split("_", 1)[0] or "").strip().upper()
    point = representative_point(geometry)
    feature_region = str(
        props.get("region") or props.get("REGIONE") or props.get("region_name") or ""
    ).strip()
    feature_nuts3 = str(props.get("nuts3") or props.get("NUTS3") or "").strip().upper()
    if not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{3}", feature_nuts3):
        feature_nuts3 = ""

    async def protection_constraints() -> Any:
        if not geometry:
            return {"status": "unavailable", "reason": "parcel_geometry_unavailable"}
        from land_registry.map_layers import get_map_layer_source

        return await _safe(
            get_map_layer_source().read_protection_constraints(geometry),
            "protection-constraints",
        )

    def start_region_detail_sources(region_context: dict[str, Any] | None) -> dict[str, asyncio.Task[Any]]:
        # These CPU/disk lookups need the selected feature geometry and its
        # region. The canonical feature often carries that region already, so
        # start them before the slower municipality enrichment request.
        return {
            "land_cover": asyncio.create_task(_safe(
                asyncio.to_thread(stats_service.get_land_cover_for_feature, parcel, region_context),
                "land-cover",
            )),
            "terrain": asyncio.create_task(_safe(
                asyncio.to_thread(stats_service.get_terrain_for_feature, parcel, region_context),
                "terrain",
            )),
            "building_footprints": asyncio.create_task(_safe(
                asyncio.to_thread(stats_service.get_building_footprints_for_feature, parcel, region_context),
                "building-footprints",
            )),
            "anncsu_addresses": asyncio.create_task(_safe(
                asyncio.to_thread(stats_service.get_anncsu_addresses_for_feature, parcel, region_context, code),
                "anncsu-addresses",
            )),
        }

    region_detail_tasks = (
        start_region_detail_sources({"region": feature_region})
        if geometry and feature_region else None
    )

    # These lookups need only the parcel point, geometry, or cadastral code.
    # Start them before waiting for the municipality so their latency overlaps
    # that lookup instead of extending the dossier's critical path.
    municipality_task = asyncio.create_task(
        _safe(stats_service.aget_municipality_by_cadastral_code(code), "municipality") if code else _none()
    )

    async def census_for_point() -> Any:
        municipality = await municipality_task
        return await _safe(
            stats_service.aget_census_section_at_point(
                point[0], point[1], cadastral_code=code, municipality=municipality
            ),
            "census",
        )

    census_task = asyncio.create_task(census_for_point() if point else _none())
    income_task = asyncio.create_task(_safe(stats_service.aget_income_profile(code), "income") if code else _none())
    mps04_task = asyncio.create_task(
        _safe(stats_service.aget_mps04_pga_at_point(*point), "mps04") if point else _none()
    )
    hazards_task = asyncio.create_task(
        _safe(stats_service.aget_parcel_hazard_intersections(geometry), "hazards") if geometry else _none()
    )
    subsidence_task = asyncio.create_task(
        _safe(stats_service.aget_parcel_subsidence_intersections(geometry), "subsidence") if geometry else _none()
    )
    coastal_task = asyncio.create_task(
        _safe(stats_service.aget_parcel_coastal_erosion(geometry), "coastal-erosion", timeout=12)
        if geometry else _none()
    )
    protection_task = asyncio.create_task(protection_constraints())
    nightlights_task = asyncio.create_task(
        _safe(stats_service.aget_parcel_nightlights(geometry), "nightlights") if geometry else _none()
    )
    quality_of_life_task = (
        asyncio.create_task(_safe(
            stats_service.aget_quality_of_life_indicators_by_nuts3(feature_nuts3),
            "quality-of-life",
            timeout=15,
        ))
        if feature_nuts3 else None
    )

    municipality = await municipality_task
    province_name = (municipality or {}).get("province") or props.get("province") or ""
    istat = (municipality or {}).get("istat_code") or (municipality or {}).get("procom")
    if quality_of_life_task is None:
        nuts3 = (municipality or {}).get("nuts3")
        quality_of_life_task = asyncio.create_task(
            _safe(
                stats_service.aget_quality_of_life_indicators_by_nuts3(str(nuts3)),
                "quality-of-life",
                timeout=15,
            )
            if nuts3 else _none()
        )
    if geometry and region_detail_tasks is None:
        region_detail_tasks = start_region_detail_sources(municipality)
    solar_profile_task = asyncio.create_task(
        _safe(stats_service.aget_municipality_solar_potential(str(istat)), "municipal-solar")
        if istat else _none()
    )
    async def rooftop_pv() -> Any:
        from land_registry.rooftop_pv import aget_rooftop_solar

        return await aget_rooftop_solar(reference, parcel=parcel)

    rooftop_pv_task = asyncio.create_task(
        _safe(rooftop_pv(), "building-rooftop-pv", timeout=24)
        if include_rooftop_pv else _none()
    )

    async def omi() -> tuple[Any, Any, Any]:
        if not point or not province_name:
            return None, None, None
        zone = await _safe(
            stats_service.aget_omi_zone_at_point(province_name, point[0], point[1], cadastral_code=code), "omi-zone"
        )
        code_zone = (zone or {}).get("zone")
        if not code_zone:
            return zone, None, None
        quotes, history = await asyncio.gather(
            _safe(stats_service.aget_omi_quotes(code, zona=code_zone), "omi-quotes"),
            _safe(asyncio.to_thread(stats_service.get_omi_history, code, code_zone), "omi-history"),
        )
        return zone, quotes, history

    async def risks_with_seismic() -> Any:
        risks = await _safe(asyncio.to_thread(stats_service.get_environmental_risks, istat), "risks")
        risks = dict(risks) if isinstance(risks, dict) else {"istat_code": str(istat), "seismic": None, "hydrogeological": None}
        if not risks.get("seismic"):
            risks["seismic"] = await _safe(stats_service.aget_seismic_by_istat_code(istat), "seismic")
        return risks

    async def parcel_solar_scenario() -> dict[str, Any] | None:
        if solar_scenario is None:
            return None
        from land_registry import solar_economics

        try:
            solar_profile = await solar_profile_task
            production = solar_economics.annual_yield_from_municipal_potential(solar_profile)
            scenario = solar_scenario.model_dump() if hasattr(solar_scenario, "model_dump") else dict(solar_scenario)
            economics, calculation_method = solar_economics.calculate_economics(
                production["annual_yield_kwh_per_kwp"],
                scenario["system_kwp"],
                solar_economics.assumptions_from_request(scenario),
            )
            return {
                "available": True,
                "source": production.get("source") or "aecs4u-stats solar.solar_potential_comuni",
                "location": {
                    "cadastral_code": code,
                    "istat_code": str(istat) if istat else None,
                    "municipality": (municipality or {}).get("official_name") or (municipality or {}).get("name"),
                    "match_method": "cadastral municipality code",
                    "spatial_scope": "municipal aggregate; not an estimate for this parcel, building, or roof",
                },
                "production": production,
                "scenario": scenario,
                "economics": economics,
                "calculation_method": calculation_method,
                "dataset_version": production.get("dataset_version"),
                "updated_at": production.get("updated_at"),
                "model_version": production.get("model") or solar_economics.PVGIS_MODEL,
            }
        except solar_economics.SolarSourceUnavailable:
            return {"available": False, "reason": "municipal_solar_unavailable"}
        except Exception as exc:  # noqa: BLE001 - optional scenario must not fail the dossier
            log.warning("Dossier parcel solar scenario unavailable for %s: %s", reference, exc)
            return {"available": False, "reason": "scenario_calculation_failed"}

    results = await asyncio.gather(
        omi(),
        census_task,
        income_task,
        risks_with_seismic() if istat else _none(),
        mps04_task,
        hazards_task,
        subsidence_task,
        coastal_task,
        protection_task,
        nightlights_task,
        region_detail_tasks["land_cover"] if region_detail_tasks else _none(),
        region_detail_tasks["terrain"] if region_detail_tasks else _none(),
        region_detail_tasks["building_footprints"] if region_detail_tasks else _none(),
        _safe(
            stats_service.aget_buildings_for_parcel(reference, cadastral_code=code, municipality=municipality), "buildings"
        ),
        region_detail_tasks["anncsu_addresses"] if region_detail_tasks else _none(),
        solar_profile_task,
        quality_of_life_task,
        _safe(parcel_solar_scenario(), "parcel-solar-scenario", timeout=18)
        if solar_scenario is not None else _none(),
        rooftop_pv_task,
    )
    (zone, quotes, history), census_feature, income, risks, mps04, hazards, subsidence, coastal, protection, nightlights, land_cover, terrain, building_footprints, buildings, anncsu_addresses, solar_profile, quality_of_life, parcel_solar, building_rooftop = results
    if solar_scenario is not None and parcel_solar is None:
        parcel_solar = {"available": False, "reason": "scenario_calculation_failed"}
    return {
        "reference": reference,
        "parcel": parcel,
        "neighbours": list(neighbours or [])[:NEIGHBOUR_LIMIT],
        "point": point,
        "municipality": municipality,
        "omi_zone": zone,
        "omi_quotes": quotes,
        "omi_history": history,
        "census": census_feature,
        "income": income,
        "risks": risks,
        "mps04": mps04,
        "hazards": hazards,
        "subsidence": subsidence,
        "coastal_erosion": coastal,
        "protection_constraints": protection,
        "nightlights": nightlights,
        "land_cover": land_cover,
        "terrain": terrain,
        "building_footprints": building_footprints,
        "buildings": buildings,
        "anncsu_addresses": anncsu_addresses,
        "solar": solar_profile,
        "solar_scenario": parcel_solar,
        "building_rooftop": building_rooftop,
        "quality_of_life": quality_of_life,
    }


async def _none() -> None:
    return None


# -- assembly -------------------------------------------------------------------------------------------------------

_RESIDENTIAL = re.compile(r"abitaz|civil|econom|vill|resid|apartment|home|house", re.IGNORECASE)
_CENSUS_AGE_COLUMNS = (
    ("<5", "p14"), ("5–9", "p15"), ("10–14", "p16"), ("15–19", "p17"), ("20–24", "p18"), ("25–29", "p19"),
    ("30–34", "p20"), ("35–39", "p21"), ("40–44", "p22"), ("45–49", "p23"), ("50–54", "p24"), ("55–59", "p25"),
    ("60–64", "p26"), ("65–69", "p27"), ("70–74", "p28"), ("75+", "p29"),
)
_SEISMIC_TONE = {1: "high", 2: "high", 3: "medium", 4: "low"}


def _kv(rows: list[list[str | None]]) -> dict[str, Any]:
    return {"type": "kv", "rows": [[label, value] for label, value in rows if value not in (None, "")]}


def _pick_quote(quotes: list[dict[str, Any]]) -> dict[str, Any] | None:
    for quote_row in quotes:
        if _RESIDENTIAL.search(str(quote_row.get("tipologia") or "")) and _number(quote_row.get("prezzo_min")) is not None:
            return quote_row
    return next((q for q in quotes if _number(q.get("prezzo_min")) is not None), None)


def _history_points(history: dict[str, Any] | None, state: str | None, limit: int = 24) -> list[dict[str, Any]]:
    rows = []
    for row in (history or {}).get("history") or []:
        low, high = _number(row.get("prezzo_min")), _number(row.get("prezzo_max"))
        row_state = str(row.get("stato_conservazione") or "").strip().upper()
        if low is None or high is None or (state and row_state and row_state != state.strip().upper()):
            continue
        rows.append(
            {
                "label": f"{row.get('anno')} S{row.get('semestre')}",
                "min": low,
                "max": high,
                "mid": (low + high) / 2,
                "rent_min": _number(row.get("locazione_min")),
                "rent_max": _number(row.get("locazione_max")),
            }
        )
    return rows[-limit:]


def build_dossier(
    inputs: dict[str, Any],
    *,
    locale: str = "it",
    report_id: str,
    now: datetime | None = None,
    page_url: str | None = None,
    saved: dict[str, Any] | None = None,
    document_type: str | None = None,
) -> tuple[dict[str, Any], dict[str, bytes]]:
    """Template variables and virtual files (SVG images) for one parcel. Pure: no I/O."""
    locale = "en" if str(locale).lower().startswith("en") else "it"
    text = labels(locale)
    now = now or datetime.now(UTC)
    parcel = inputs["parcel"]
    props = parcel.get("properties") or {}
    geometry = parcel.get("geometry")
    reference = inputs["reference"]
    municipality = inputs.get("municipality") or {}
    files: dict[str, bytes] = {}
    register: list[dict[str, Any]] = []

    area = _number(props.get("computed_area_sqm")) or _number(props.get("area_sqm"))
    perimeter = svg.geometry_perimeter_m(geometry)
    comune = props.get("municipality_name") or municipality.get("name") or ""
    comune_display = str(comune).title() if str(comune).isupper() else str(comune)
    province_code = props.get("province") or municipality.get("province_sigla") or ""
    sheet = props.get("sheet") or props.get("sheet_number") or props.get("foglio") or ""
    parcel_no = props.get("parcel") or props.get("parcel_number") or props.get("particella") or ""
    cadastral_code = props.get("municipality_code") or reference.split("_", 1)[0]
    region = props.get("region") or municipality.get("region") or ""
    region_display = str(region).title() if str(region).isupper() else str(region)

    # --- key figures
    quotes = (inputs.get("omi_quotes") or {}).get("quotes") or []
    selected_quote = inputs.get("selected_omi_quote")
    picked = selected_quote if isinstance(selected_quote, dict) else _pick_quote(quotes)
    omi_mid = None
    omi_range = None
    if picked:
        low, high = _number(picked.get("prezzo_min")), _number(picked.get("prezzo_max"))
        if low is not None and high is not None:
            omi_mid = (low + high) / 2
            omi_range = _range(low, high, locale)
    seismic_zone = ((inputs.get("risks") or {}).get("seismic") or {}).get("zone")
    census_props = (inputs.get("census") or {}).get("properties") or {}
    census_pop = _number(census_props.get("p1") if census_props.get("p1") is not None else census_props.get("pop21"))
    census_area = _number(census_props.get("area_sqm") or census_props.get("area_m2") or census_props.get("shape_area"))
    density = census_pop / (census_area / 1e6) if census_pop is not None and census_area else None
    buildings = inputs.get("buildings") or {}
    buildings_known = bool(buildings) and buildings.get("available") is not False
    buildings_found = buildings_known and int(buildings.get("count") or 0) > 0
    n_a = text["n_a"]
    kpis = [
        {"label": text["area"], "value": _fmt(area, locale, 0, "m²") or n_a},
        {"label": text["omi_price"], "value": _fmt(omi_mid, locale, 0) or n_a, "hint": omi_range},
        {"label": text["seismic"], "value": f"{seismic_zone}" if seismic_zone is not None else n_a},
        {"label": text["buildings"], "value": str(buildings.get("count")) if buildings_found else n_a},
        {"label": text["perimeter"], "value": _fmt(perimeter, locale, 0, "m") or n_a},
        {"label": text["density"], "value": _fmt(density, locale, 0) or n_a},
    ]
    confirmed_valuation = inputs.get("confirmed_valuation") or {}
    if confirmed_valuation.get("confirmed") is True:
        confirmed_min = _number(confirmed_valuation.get("sale_min_eur"))
        confirmed_max = _number(confirmed_valuation.get("sale_max_eur"))
        if confirmed_min is not None and confirmed_max is not None:
            kpis.append({
                "label": text["f_confirmed_total"],
                "value": _range_unit(confirmed_min, confirmed_max, locale, 0, "€") or n_a,
            })

    # --- risk chips (state each dataset honestly)
    chips: list[dict[str, str]] = []
    if seismic_zone is not None:
        tone = _SEISMIC_TONE.get(int(seismic_zone), "medium") if str(seismic_zone).isdigit() else "medium"
        chips.append({"label": f"{text['seismic']} {seismic_zone}", "tone": tone})
    subsidence = inputs.get("subsidence") or {}
    coastal = inputs.get("coastal_erosion") or {}
    if subsidence.get("available") and subsidence.get("matched"):
        cls = subsidence.get("dominant_class")
        if cls:
            chips.append({"label": f"{text['f_subsidence_class']}: {cls}", "tone": "info"})

    # --- map
    sections: list[dict[str, Any]] = []
    caption = f"{reference}" + (f" · {_fmt(area, locale, 0, 'm²')}" if area else "")
    map_svg = svg.locator_svg(geometry, inputs.get("neighbours"), 520.0, 250.0, caption=caption)
    cover_map = svg.locator_svg(geometry, inputs.get("neighbours"), 520.0, 200.0)
    if cover_map:
        files["cover_map.svg"] = cover_map.encode()
    map_blocks: list[dict[str, Any]] = []
    if map_svg:
        files["locator_map.svg"] = map_svg.encode()
        map_blocks.append({"type": "image", "file": "locator_map.svg", "caption": text["map_caption"]})
    else:
        map_blocks.append({"type": "unavailable", "text": text["unavailable"]})
    sections.append({"id": "map", "title": text["sec_map"], "blocks": map_blocks})

    # --- cadastral identity + location
    register.append(
        {
            "title": text["sec_cadastre"],
            **_provenance(
                f"Agenzia delle Entrate INSPIRE cadastral extract · {props.get('source_release')}"
                if props.get("source_release")
                else "Agenzia delle Entrate INSPIRE cadastral extract",
                {},
                dataset_version=props.get("source_release"),
            ),
        }
    )
    sections.append(
        {
            "id": "cadastre",
            "title": text["sec_cadastre"],
            "blocks": [
                _kv(
                    [
                        [text["f_reference"], str(props.get("national_cadastral_reference") or reference)],
                        [text["f_sheet"], str(sheet) or None],
                        [text["f_parcel"], str(parcel_no) or None],
                        [text["f_section"], str(props.get("urban_section") or "") or None],
                        [text["f_code"], str(cadastral_code) or None],
                        [text["f_area"], _fmt(area, locale, 1)],
                        [text["f_perimeter"], _fmt(perimeter, locale, 1)],
                        [text["f_release"], props.get("source_release")],
                        [text["f_inspire"], props.get("inspire_localid")],
                    ]
                )
            ],
        }
    )
    centroid = inputs.get("point")
    sections.append(
        {
            "id": "location",
            "title": text["sec_location"],
            "blocks": [
                _kv(
                    [
                        [text["f_municipality"], comune_display or None],
                        [text["f_province"], municipality.get("province")],
                        [text["f_province_code"], province_code or None],
                        [text["f_region"], region_display or None],
                        [text["f_istat"], str(municipality.get("istat_code") or "") or None],
                        [text["f_nuts3"], municipality.get("nuts3")],
                        [text["f_postcode"], str(municipality.get("postal_code") or municipality.get("cap") or "") or None],
                        [text["f_centroid"], f"{centroid[0]:.6f}, {centroid[1]:.6f}" if centroid else None],
                    ]
                )
            ],
        }
    )

    # --- municipality profile and population history
    population_history = municipality.get("population_history") or []
    population_by_year: dict[str, float] = {}
    if isinstance(population_history, list):
        for entry in population_history:
            if not isinstance(entry, dict) or entry.get("year") is None:
                continue
            residents = _number(entry.get("resident_population"))
            if residents is not None:
                population_by_year[str(entry["year"])] = residents
    latest_population = municipality.get("population")
    if isinstance(latest_population, dict):
        year = latest_population.get("year")
        residents = _number(latest_population.get("resident_population"))
        if year is not None and residents is not None:
            population_by_year[str(year)] = residents
    ordered_population = sorted(population_by_year.items(), key=lambda item: item[0])
    latest_year, latest_residents = ordered_population[-1] if ordered_population else (None, None)
    municipality_blocks: list[dict[str, Any]] = []
    if municipality:
        profile_rows = [
            [text["f_latest_population"], _fmt(latest_residents, locale, 0)],
            [text["f_population_year"], latest_year],
            [
                text["f_provincial_capital"],
                text["yes"] if municipality.get("is_provincial_capital") is True else (
                    text["no"] if municipality.get("is_provincial_capital") is False else None
                ),
            ],
            [text["f_official_website"], municipality.get("website")],
        ]
        profile_rows = [row for row in profile_rows if row[1] not in (None, "")]
        if profile_rows:
            municipality_blocks.append(_kv(profile_rows))
        if ordered_population:
            municipality_blocks.append(
                {
                    "type": "table",
                    "columns": [
                        {"title": text["f_population_year"], "align": "left", "width": "24mm"},
                        {"title": text["f_latest_population"], "align": "right", "width": "1fr"},
                    ],
                    "rows": [[year, _fmt(residents, locale, 0) or "–"] for year, residents in ordered_population],
                }
            )
            if len(ordered_population) > 1:
                chart = svg.column_chart_svg(
                    ordered_population,
                    520.0,
                    150.0,
                    value_format=lambda value: format_number(value, locale, 0),
                )
                if chart:
                    files["chart_municipality_population.svg"] = chart.encode()
                    municipality_blocks.append(
                        {
                            "type": "image",
                            "file": "chart_municipality_population.svg",
                            "caption": text["chart_municipality_population"],
                        }
                    )
        municipality_blocks.append({"type": "note", "text": text["municipality_profile_note"]})
        register.append(
            {
                "title": text["sec_municipality_profile"],
                **_provenance(municipality.get("source"), municipality, spatial_resolution="municipality"),
            }
        )
    else:
        municipality_blocks.append({"type": "unavailable", "text": text["unavailable"]})
    if municipality and not ordered_population and not municipality.get("website") and municipality.get("is_provincial_capital") is None:
        municipality_blocks.insert(0, {"type": "unavailable", "text": text["unavailable"]})
    sections.append(
        {"id": "municipality_profile", "title": text["sec_municipality_profile"], "blocks": municipality_blocks}
    )

    # --- buildings
    b_blocks: list[dict[str, Any]] = []
    if buildings_known and not buildings_found:
        # An empty SISTER cache is "no record", not "no buildings".
        b_blocks.append({"type": "unavailable", "text": text["buildings_none"]})
        register.append({"title": text["sec_buildings"], **_provenance(buildings.get("source"), buildings)})
    elif buildings_known:
        addresses = [a.get("address") if isinstance(a, dict) else a for a in (buildings.get("addresses") or [])]
        addresses = [str(a) for a in addresses if a][:8]
        b_blocks.append(
            _kv(
                [
                    [text["f_buildings_count"], str(buildings.get("count", 0))],
                    [text["f_land_count"], str(len(buildings.get("land") or []))],
                    [text["f_addresses"], "; ".join(addresses) or None],
                ]
            )
        )
        b_blocks.append({"type": "note", "text": text["buildings_note"]})
        register.append({"title": text["sec_buildings"], **_provenance(buildings.get("source"), buildings)})
    else:
        b_blocks.append({"type": "unavailable", "text": text["unavailable"]})
    footprint_block = inputs.get("building_footprints") or {}
    footprint_data = footprint_block.get("data") or {}
    if footprint_block.get("available") is True:
        b_blocks.append(
            _kv(
                [
                    [text["f_osm_building_count"], _fmt(footprint_data.get("building_count"), locale, 0)],
                    [text["f_osm_footprint_area"], _fmt(footprint_data.get("footprint_area_sqm"), locale, 1, "m²")],
                    [text["f_osm_coverage"], _fmt(footprint_data.get("coverage_pct"), locale, 2, "%")],
                ]
            )
        )
        b_blocks.append({"type": "note", "text": text["osm_buildings_note"]})
        register.append({
            "title": text["sec_osm_buildings"],
            **_provenance(footprint_block.get("source"), footprint_block),
        })
    else:
        b_blocks.append({"type": "unavailable", "text": text["unavailable"]})
        register.append({
            "title": text["sec_osm_buildings"],
            **_provenance(footprint_block.get("source"), footprint_block),
        })
    sections.append({"id": "buildings", "title": text["sec_buildings"], "blocks": b_blocks})

    # --- geocoded civic addresses
    anncsu_block = inputs.get("anncsu_addresses") or {}
    anncsu_data = anncsu_block.get("data") or {}
    anncsu_rows: list[list[str | None]] = []
    if anncsu_block.get("available") is True and isinstance(anncsu_data, dict):
        anncsu_addresses = anncsu_data.get("addresses") or []
        for address in anncsu_addresses[:12]:
            label = str(address.get("address") or "").strip()
            method_code = str(address.get("coordinate_method") or "")
            method = text.get(f"anncsu_method_{method_code}") or address.get("coordinate_method_label") or method_code
            if label:
                anncsu_rows.append([label, str(method) if method else None])
        coverage_pct = _number(anncsu_data.get("municipality_coordinate_coverage_pct"))
        coverage_status = str(anncsu_data.get("municipality_coordinate_coverage_status") or "").lower()
        if coverage_status not in {"full", "partial", "unknown"}:
            coverage_status = (
                "unknown" if coverage_pct is None
                else "full" if coverage_pct >= 99.99
                else "partial"
            )
        coverage_label = text[f"anncsu_coverage_{coverage_status}"]
        if coverage_pct is not None:
            coverage_label = f"{coverage_label} · {_pct(coverage_pct, locale, 2)}"
        anncsu_rows.append([text["f_municipality_coordinate_coverage"], coverage_label])
        if not anncsu_addresses:
            result_status = str(anncsu_data.get("status") or "")
            match_result = (
                text["anncsu_partial_unmatched"] if result_status == "partial"
                else text["anncsu_unmatched"] if result_status == "no_geocoded_match"
                else text["anncsu_no_point"]
            )
            anncsu_rows.append([text["f_anncsu_match"], match_result])
        anncsu_blocks: list[dict[str, Any]] = []
        if anncsu_rows:
            anncsu_blocks.append(_kv(anncsu_rows))
        anncsu_blocks.append({"type": "note", "text": text["anncsu_note"]})
        if anncsu_data.get("status") == "partial" or anncsu_data.get("candidate_limit_reached") or anncsu_data.get("truncated"):
            anncsu_blocks.append({"type": "note", "text": text["anncsu_partial"]})
        anncsu_metadata = {
            "source": anncsu_block.get("source"),
            "dataset_version": anncsu_block.get("dataset_version"),
            "updated_at": anncsu_block.get("updated_at"),
            "match_method": anncsu_block.get("match_method"),
            "spatial_resolution": anncsu_block.get("spatial_resolution"),
            "license": anncsu_block.get("license"),
        }
        register.append({
            "title": text["sec_anncsu_addresses"],
            **_provenance(anncsu_block.get("source"), anncsu_metadata),
        })
    else:
        anncsu_blocks = [{"type": "unavailable", "text": text["unavailable"]}]
        register.append({
            "title": text["sec_anncsu_addresses"],
            **_provenance(anncsu_block.get("source"), anncsu_block),
        })
    sections.append({
        "id": "anncsu_addresses",
        "title": text["sec_anncsu_addresses"],
        "blocks": anncsu_blocks,
    })

    # --- risks
    r_rows: list[list[str | None]] = []
    risks = inputs.get("risks") or {}
    hydro = risks.get("hydrogeological") or {}
    if seismic_zone is not None:
        r_rows.append([text["f_seismic_zone"], str((risks.get("seismic") or {}).get("zone_label") or seismic_zone)])
    landslide = ((hydro.get("landslide") or {}).get("area_pct") or {})
    flood = ((hydro.get("flood") or {}).get("area_pct") or {})
    p34 = None
    if landslide:
        values = [_number(landslide.get("P3_high")), _number(landslide.get("P4_very_high"))]
        p34 = sum(v for v in values if v is not None) if any(v is not None for v in values) else None
    r_rows.append([text["f_landslide"], _pct(p34, locale, 1)])
    r_rows.append([text["f_flood"], _pct(flood.get("P2_medium_probability"), locale, 1)])
    mps04 = inputs.get("mps04") or {}
    pga = _number(mps04.get("pga_g") if mps04.get("pga_g") is not None else mps04.get("pga"))
    r_rows.append([text["f_pga"], _fmt(pga, locale, 3, "g") if mps04.get("available") else None])
    composite_score = _number(risks.get("composite_score"))
    if composite_score is not None and 0 <= composite_score <= 100:
        composite_value = _fmt(composite_score, locale, 1, "/100")
        if risks.get("composite_score_version"):
            composite_value = f"{composite_value} · {risks['composite_score_version']}"
        r_rows.append([text["f_composite_risk"], composite_value])
    protection = inputs.get("protection_constraints") or {}
    protection_records = [
        record for record in (protection.get("constraints") or [])
        if record.get("protection_type") != "cultural_heritage"
        or (
            record.get("licence_reviewed") is True
            and str(record.get("source") or "").strip().casefold() in {
                "vincoli in rete", "carta del rischio", "catalogo generale dei beni culturali",
            }
            and record.get("geometry_type")
            and record.get("geometry_precision")
            and record.get("spatial_relation") in {"contains", "intersects", "within_distance"}
            and record.get("distance_method")
        )
    ]
    protection_coverage = protection.get("coverage") or {}
    if protection.get("status") == "published":
        r_rows.append([text["f_protection_records"], str(len(protection_records))])
        r_rows.append([
            text["f_protection_landscape_coverage"],
            text["protection_coverage_full"] if protection_coverage.get("landscape") == "covered"
            else text["protection_coverage_unknown"],
        ])
        r_rows.append([
            text["f_protection_heritage_coverage"],
            text["protection_coverage_full"] if protection_coverage.get("cultural_heritage") == "covered"
            else text["protection_coverage_unknown"],
        ])
        register.append({
            "title": text["sec_risks"],
            **_provenance(protection.get("source"), protection),
        })
    hazards = inputs.get("hazards") or {}
    if hazards.get("available"):
        land, flo = hazards.get("landslide") or {}, hazards.get("flood") or {}
        r_rows.append([text["f_hazard_landslide"], str(land.get("worst_class") or text["no_match"])])
        r_rows.append([text["f_hazard_flood"], str(flo.get("worst_class") or text["no_match"])])
        register.append({"title": text["sec_risks"], **_provenance(hazards.get("source"), hazards)})
    if subsidence.get("available") and subsidence.get("matched"):
        classes = subsidence.get("class_distribution") or []
        class_text = ", ".join(f"{c.get('class')} ({_pct(c.get('area_pct'), locale, 1)})" for c in classes) or subsidence.get("dominant_class")
        r_rows.append([text["f_subsidence_class"], str(class_text) if class_text else None])
        r_rows.append([text["f_subsidence_velocity"], _fmt(subsidence.get("mean_velocity_mm_per_year"), locale, 2, "mm/anno" if locale == "it" else "mm/yr")])
        register.append({"title": text["sec_risks"], **_provenance(subsidence.get("source"), subsidence)})
    if coastal.get("available"):
        nearest = coastal.get("nearest_segment") or {}
        if coastal.get("matched"):
            r_rows.append([
                text["f_coastal_period"],
                str(nearest.get("classification") or text["no_match"]),
            ])
            r_rows.append([
                text["f_coastal_nearest"],
                _fmt(nearest.get("distance_m"), locale, 0, "m"),
            ])
            r_rows.append([text["f_coastal_count"], str(coastal.get("segment_count") or 0)])
            r_rows.append([text["f_coastal_accuracy"], _fmt(coastal.get("positional_accuracy_m"), locale, 0, "m")])
            r_rows.append([text["f_coastal_threshold"], _fmt(coastal.get("classification_threshold_m"), locale, 0, "m")])
        else:
            r_rows.append([text["f_coastal_period"], text["no_match"]])
        register.append({"title": text["sec_risks"], **_provenance(coastal.get("source"), coastal)})
    if hydro:
        register.append({"title": text["sec_risks"], **_provenance(hydro.get("source"), hydro)})
    seismic_source = risks.get("seismic") if isinstance(risks.get("seismic"), dict) else {}
    if seismic_source:
        register.append({
            "title": text["sec_risks"],
            **_provenance(seismic_source.get("source"), seismic_source),
        })
    if mps04.get("available"):
        register.append({"title": text["sec_risks"], **_provenance(mps04.get("source"), mps04)})
    risk_blocks: list[dict[str, Any]] = [_kv(r_rows)]
    unavailable_notes = []
    if not hazards.get("available"):
        unavailable_notes.append(f"{text['hazard_parcel']}: {text['unavailable'].lower()}")
    if not (subsidence.get("available") and subsidence.get("matched")):
        unavailable_notes.append(f"{text['f_subsidence_class']}: {text['unavailable'].lower()}")
    if not coastal.get("available"):
        unavailable_notes.append(f"{text['f_coastal_period']}: {text['unavailable'].lower()}")
    if protection.get("status") != "published":
        unavailable_notes.append(f"{text['f_protection_records']}: {text['unavailable'].lower()}")
    if unavailable_notes:
        risk_blocks.append({"type": "unavailable", "text": " · ".join(unavailable_notes)})
    risk_blocks.append({"type": "note", "text": text["seismic_note"]})
    if composite_score is not None and 0 <= composite_score <= 100:
        risk_blocks.append({"type": "note", "text": text["composite_risk_note"]})
    risk_blocks.append({"type": "note", "text": text["coastal_note"]})
    if coastal.get("available"):
        risk_blocks.append({"type": "note", "text": text["coastal_coverage_note"]})
    if coastal.get("truncated"):
        risk_blocks.append({"type": "note", "text": text["coastal_partial"]})
    if protection.get("status") == "published":
        if protection_records:
            for record in protection_records[:100]:
                ratio = _number(record.get("overlap_ratio"))
                if record.get("geometry_valid") is False:
                    overlap = text["protection_invalid_geometry"]
                elif ratio is None:
                    overlap = text["protection_point_geometry"]
                else:
                    overlap = _pct(ratio * 100, locale, 1)
                source_url = str(record.get("source_url") or "").strip()
                try:
                    parsed_url = urlsplit(source_url)
                except ValueError:
                    parsed_url = None
                if (
                    parsed_url is None
                    or parsed_url.scheme.lower() not in {"http", "https"}
                    or not parsed_url.netloc
                ):
                    source_url = ""
                record_rows = [
                    [text["f_protection_records"], str(record.get("source_label") or record.get("category") or record.get("id"))],
                    [text["f_protection_category"], str(record.get("category") or "")],
                    [text["f_protection_act"], str(record.get("act_reference") or "")],
                    [text["f_protection_overlap"], overlap],
                    [text["f_protection_relation"], str(record.get("spatial_relation") or "")],
                    [text["f_protection_distance"], _fmt(record.get("distance_m"), locale, 1, "m")],
                    [text["f_protection_distance_method"], str(record.get("distance_method") or "")],
                    [text["f_protection_geometry_type"], str(record.get("geometry_type") or "")],
                    [text["f_protection_geometry_precision"], str(record.get("geometry_precision") or "")],
                    [text["f_protection_source"], str(record.get("source") or "")],
                    [text["f_source_record"], source_url],
                ]
                risk_blocks.append(_kv(record_rows))
                if record.get("is_binding") is False:
                    risk_blocks.append({"type": "note", "text": text["protection_non_binding"]})
        elif all(protection_coverage.get(kind) == "covered" for kind in ("landscape", "cultural_heritage")):
            risk_blocks.append({"type": "note", "text": text["protection_no_records"]})
        else:
            risk_blocks.append({"type": "unavailable", "text": text["protection_unresolved"]})
        if protection.get("truncated"):
            risk_blocks.append({"type": "note", "text": text["protection_truncated"]})
        risk_blocks.append({"type": "note", "text": text["protection_note"]})
    sections.append({"id": "risks", "title": text["sec_risks"], "blocks": risk_blocks})

    # --- TINITALY terrain
    terrain_block = inputs.get("terrain") or {}
    terrain = terrain_block.get("data") or {}
    terrain_blocks: list[dict[str, Any]] = []
    register.append({
        "title": text["sec_terrain"],
        **_provenance(terrain_block.get("source"), terrain_block),
    })
    if terrain_block.get("available") and terrain:
        terrain_blocks.append(
            _kv(
                [
                    [text["f_elevation_min"], _fmt(terrain.get("elevation_min_m"), locale, 1, "m")],
                    [text["f_elevation_mean"], _fmt(terrain.get("elevation_mean_m"), locale, 1, "m")],
                    [text["f_elevation_max"], _fmt(terrain.get("elevation_max_m"), locale, 1, "m")],
                    [text["f_elevation_range"], _fmt(terrain.get("ruggedness_index_m"), locale, 1, "m")],
                    [text["f_elevation_std"], _fmt(terrain.get("elevation_std_m"), locale, 1, "m")],
                    [text["f_slope_mean"], _fmt(terrain.get("slope_mean_deg"), locale, 1, "°")],
                    [text["f_slope_max"], _fmt(terrain.get("slope_max_deg"), locale, 1, "°")],
                    [text["f_terrain_tri"], _fmt(terrain.get("tri_mean_m"), locale, 1, "m")],
                    [text["f_aspect_predominant"], str(terrain.get("aspect_predominant") or "") or None],
                    [text["f_aspect_mean"], _fmt(terrain.get("aspect_mean_deg"), locale, 1, "°")],
                    [text["f_terrain_samples"], _fmt(terrain.get("sample_count"), locale, 0)],
                    [text["f_terrain_coverage"], _pct(terrain.get("coverage_pct"), locale, 1)],
                ]
            )
        )
        if terrain.get("match_method") == "representative_point_fallback":
            terrain_blocks.append({"type": "note", "text": text["terrain_point_fallback"]})
        terrain_blocks.append({"type": "note", "text": text["terrain_note"]})
    else:
        reason = terrain_block.get("reason")
        message = (
            text["terrain_not_built"] if reason == "not_built"
            else text["terrain_no_match"] if reason == "no_matching_raster"
            else text["unavailable"]
        )
        terrain_blocks.append({"type": "unavailable", "text": message})
        terrain_blocks.append({"type": "note", "text": text["terrain_note"]})
    sections.append({"id": "terrain", "title": text["sec_terrain"], "blocks": terrain_blocks})

    # --- CORINE land cover
    land_cover_block = inputs.get("land_cover") or {}
    land_cover = land_cover_block.get("data") or {}
    land_cover_blocks: list[dict[str, Any]] = []
    register.append({
        "title": text["sec_land_cover"],
        **_provenance(land_cover_block.get("source"), land_cover_block),
    })
    if land_cover_block.get("available") and land_cover:
        class_name = (
            land_cover.get("class_name_it") if locale == "it"
            else land_cover.get("class_name_en")
        ) or land_cover.get("class_code")
        land_cover_blocks.append(
            _kv(
                [
                    [text["f_land_cover_class"], str(class_name or "") or None],
                    [text["f_land_cover_code"], str(land_cover.get("class_code") or "") or None],
                    [text["f_land_cover_share"], _pct(land_cover.get("class_share_of_parcel_pct"), locale, 1)],
                    [text["f_land_cover_coverage"], _pct(land_cover.get("coverage_pct"), locale, 1)],
                ]
            )
        )
        distribution_rows = []
        for item in (land_cover.get("distribution") or [])[:5]:
            item_name = (
                item.get("class_name_it") if locale == "it" else item.get("class_name_en")
            ) or item.get("class_code")
            label = f"{item.get('class_code') or ''} · {item_name or ''}".strip(" ·")
            distribution_rows.append(
                [
                    label,
                    _fmt(item.get("area_sqm"), locale, 0, "m²"),
                    _pct(item.get("share_of_parcel_pct"), locale, 1),
                ]
            )
        if distribution_rows:
            land_cover_blocks.append(
                {
                    "type": "table",
                    "columns": [
                        {"title": text["f_land_cover_class"], "align": "left", "width": "1fr"},
                        {"title": text["f_area"], "align": "right", "width": "28mm"},
                        {"title": text["f_land_cover_share"], "align": "right", "width": "26mm"},
                    ],
                    "rows": distribution_rows,
                }
            )
        land_cover_blocks.append({"type": "note", "text": text["land_cover_note"]})
    else:
        reason = land_cover_block.get("reason")
        message = (
            text["land_cover_not_built"] if reason == "not_built"
            else text["land_cover_no_match"] if reason == "no_matching_polygon"
            else text["unavailable"]
        )
        land_cover_blocks.append({"type": "unavailable", "text": message})
        land_cover_blocks.append({"type": "note", "text": text["land_cover_note"]})
    sections.append({"id": "land_cover", "title": text["sec_land_cover"], "blocks": land_cover_blocks})

    # --- population (census section)
    p_blocks: list[dict[str, Any]] = []
    if census_props:
        ratios = census_props.get("ratios") or {}

        def ratio(key: str) -> str | None:
            value = _number(ratios.get(key))
            return None if value is None else f"{format_number(value * 100 if value <= 1 else value, locale, 1)} %"

        p_blocks.append(
            _kv(
                [
                    [text["f_census_section"], str(census_props.get("sez21_id") or "") or None],
                    [text["f_residents_sec"], _fmt(census_pop, locale, 0)],
                    [text["density"], _fmt(density, locale, 1)],
                    [text["f_households"], _fmt(census_props.get("pf1") if census_props.get("pf1") is not None else census_props.get("fam21"), locale, 0)],
                    [text["f_dwellings"], _fmt(census_props.get("a8") if census_props.get("a8") is not None else census_props.get("abi21"), locale, 0)],
                    [text["f_res_buildings"], _fmt(census_props.get("e3") if census_props.get("e3") is not None else census_props.get("edi21"), locale, 0)],
                    [text["f_employment"], ratio("employment_rate_working_age")],
                    [text["f_tertiary"], ratio("education_tertiary_rate")],
                    [text["f_foreign"], ratio("foreign_resident_share")],
                    [text["f_vacant"], ratio("vacancy_rate")],
                    [text["f_hh_size"], _fmt(ratios.get("avg_household_size"), locale, 2)],
                ]
            )
        )
        ages = [(label, _number(census_props.get(key))) for label, key in _CENSUS_AGE_COLUMNS]
        age_svg = svg.column_chart_svg(ages, 520.0, 150.0, value_format=lambda v: format_number(v, locale, 0))
        if age_svg and any(v for _, v in ages):
            files["chart_age.svg"] = age_svg.encode()
            p_blocks.append({"type": "image", "file": "chart_age.svg", "caption": text["chart_age"]})
        p_blocks.append({"type": "note", "text": text["modelled_note"]})
        register.append({"title": text["sec_population"], **_provenance(inputs.get("census", {}).get("source"), inputs.get("census"))})
    else:
        p_blocks.append({"type": "unavailable", "text": text["unavailable"]})
    sections.append({"id": "population", "title": text["sec_population"], "blocks": p_blocks})

    # --- provincial quality-of-life indicators; retain each published reference period
    quality_of_life = inputs.get("quality_of_life") or {}
    qol_blocks: list[dict[str, Any]] = []
    years = quality_of_life.get("years") or []
    annual_years = [year for year in years if "covid" not in str(year).casefold()]
    latest_edition = annual_years[-1] if annual_years else None
    clusters = quality_of_life.get("clusters") or []
    if latest_edition and clusters:
        for cluster in clusters:
            if not isinstance(cluster, dict) or cluster.get("key") == "covid_supplement":
                continue
            table_rows = []
            for indicator in cluster.get("indicators") or []:
                value = (indicator.get("values") or {}).get(latest_edition)
                if not isinstance(value, dict) or value.get("value") is None:
                    continue
                table_rows.append(
                    [
                        str(indicator.get("name") or ""),
                        _fmt(value.get("value"), locale) or str(value.get("value")),
                        str(value.get("temporal_reference") or "–"),
                        str(value.get("unit") or indicator.get("unit") or "–"),
                    ]
                )
            if not table_rows:
                continue
            cluster_key = f"qol_cluster_{cluster.get('key')}"
            cluster_label = text.get(cluster_key) or str(cluster.get("label") or cluster.get("key") or "")
            qol_blocks.append({"type": "note", "text": f"{cluster_label} · {latest_edition}"})
            qol_blocks.append(
                {
                    "type": "table",
                    "columns": [
                        {"title": text["f_qol_indicator"], "align": "left", "width": "1fr"},
                        {"title": text["f_qol_value"], "align": "right", "width": "22mm"},
                        {"title": text["f_qol_period"], "align": "left", "width": "30mm"},
                        {"title": text["f_qol_unit"], "align": "left", "width": "24mm"},
                    ],
                    "rows": table_rows,
                }
            )
        if qol_blocks:
            qol_blocks.append({"type": "note", "text": text["quality_of_life_note"]})
            register.append(
                {
                    "title": text["sec_quality_of_life"],
                    **_provenance(
                        quality_of_life.get("source"),
                        quality_of_life,
                        spatial_resolution="province (NUTS3)",
                        match_method="municipality NUTS3 code",
                        data_vintage=latest_edition,
                    ),
                }
            )
    if not qol_blocks:
        qol_blocks.append({"type": "unavailable", "text": text["unavailable"]})
    sections.append({"id": "quality_of_life", "title": text["sec_quality_of_life"], "blocks": qol_blocks})

    # --- income
    income = inputs.get("income") or {}
    i_blocks: list[dict[str, Any]] = []
    if income:
        i_blocks.append(
            _kv(
                [
                    [text["f_income_year"], str(income.get("year") or "") or None],
                    [text["f_taxpayers"], _fmt(income.get("taxpayers"), locale, 0)],
                    [text["f_mean_income"], _fmt(income.get("mean_taxable_income_eur"), locale, 0, "€")],
                ]
            )
        )
        averages = income.get("income_reference_averages") or {}
        order = (
            ("municipality", text["income_municipality"]),
            ("province", text["income_province"]),
            ("region", text["income_region"]),
            ("nation", text["income_nation"]),
        )
        def average_label(key: str, label: str) -> str:
            name = str((averages.get(key) or {}).get("name") or "")
            if key == "nation" or not name or name.casefold() == label.casefold():
                return label if key == "nation" else (name.title() if name.isupper() else name) or label
            return f"{label} · {name.title() if name.isupper() else name}"

        avg_rows = [
            (average_label(key, label), _number((averages.get(key) or {}).get("mean_taxable_income_eur")))
            for key, label in order
            if averages.get(key)
        ]
        chart = svg.bar_chart_svg(avg_rows, 520.0, value_format=lambda v: format_number(v, locale, 0), highlight=0)
        if chart:
            files["chart_income_avg.svg"] = chart.encode()
            i_blocks.append({"type": "image", "file": "chart_income_avg.svg", "caption": text["chart_income_avg"]})
        dist = [(bracket_label(r.get("bracket")), _number(r.get("pct"))) for r in income.get("income_distribution") or []]
        dist_svg = svg.bar_chart_svg(dist, 520.0, value_format=lambda v: f"{format_number(v, locale, 1)} %")
        if dist_svg:
            files["chart_income_dist.svg"] = dist_svg.encode()
            i_blocks.append({"type": "image", "file": "chart_income_dist.svg", "caption": text["chart_income_dist"]})
        i_blocks.append({"type": "note", "text": text["income_note"]})
        register.append({"title": text["sec_income"], **_provenance(income.get("source"), income)})
    else:
        i_blocks.append({"type": "unavailable", "text": text["unavailable"]})
    sections.append({"id": "income", "title": text["sec_income"], "blocks": i_blocks})

    # --- municipality-wide solar aggregates; never frame them as parcel/roof estimates
    solar = inputs.get("solar") or {}
    solar_data = solar.get("data") if isinstance(solar.get("data"), dict) else {}
    s_blocks: list[dict[str, Any]] = []
    if solar.get("available") is True and solar_data:
        s_blocks.append(
            _kv(
                [
                    [text["f_pv_high"], _pct(solar_data.get("pv_high_viability_pct"), locale)],
                    [text["f_pv_medium"], _pct(solar_data.get("pv_medium_viability_pct"), locale)],
                    [text["f_pv_low"], _pct(solar_data.get("pv_low_viability_pct"), locale)],
                    [text["f_pv_not_eligible"], _pct(solar_data.get("pv_not_eligible_pct"), locale)],
                    [text["f_pv_per_resident"], _fmt(solar_data.get("pv_pvout_per_capita_kwh"), locale, 0, "kWh/anno" if locale == "it" else "kWh/year")],
                    [text["f_pv_buildings"], _fmt(solar_data.get("pv_n_buildings"), locale, 0)],
                    [text["f_pv_capacity"], _fmt_scaled(solar_data.get("pv_kwp_max_total"), locale, "kWp", "MWp", "GWp")],
                    [text["f_pv_output_pessimistic"], _fmt_scaled(solar_data.get("pv_pvout_pessimistic_kwh_year_total"), locale, "kWh/anno" if locale == "it" else "kWh/year", "MWh/anno" if locale == "it" else "MWh/year", "GWh/anno" if locale == "it" else "GWh/year")],
                    [text["f_pv_output_modern"], _fmt_scaled(solar_data.get("pv_pvout_modern_kwh_year_total"), locale, "kWh/anno" if locale == "it" else "kWh/year", "MWh/anno" if locale == "it" else "MWh/year", "GWh/anno" if locale == "it" else "GWh/year")],
                ]
            )
        )
        s_blocks.append({"type": "note", "text": text["solar_scope_note"]})
        register.append({"title": text["sec_solar"], **_provenance(solar.get("source"), solar)})
    else:
        s_blocks.append({"type": "unavailable", "text": text["unavailable"]})
        s_blocks.append({"type": "note", "text": text["solar_scope_note"]})
    sections.append({"id": "solar", "title": text["sec_solar"], "blocks": s_blocks})

    # --- optional user-input PVGIS scenario; never infer capacity from parcel area
    solar_scenario_result = inputs.get("solar_scenario")
    if solar_scenario_result is not None:
        scenario_blocks: list[dict[str, Any]] = []
        if solar_scenario_result.get("available") is True:
            scenario = solar_scenario_result.get("scenario") or {}
            production = solar_scenario_result.get("production") or {}
            economics = solar_scenario_result.get("economics") or {}
            scenario_blocks.append(
                _kv(
                    [
                        [text["f_scenario_system"], _fmt(scenario.get("system_kwp"), locale, 1, "kWp")],
                        [text["f_scenario_yield"], _fmt(production.get("annual_yield_kwh_per_kwp"), locale, 0, "kWh/kWp/year")],
                        [text["f_scenario_generation"], _fmt(economics.get("first_year_generation_kwh"), locale, 0, "kWh/year")],
                        [text["f_scenario_capex"], _fmt(economics.get("installation_cost_eur"), locale, 0, "€")],
                        [text["f_scenario_npv"], _fmt(economics.get("npv_eur"), locale, 0, "€")],
                        [text["f_scenario_lcoe"], _fmt(economics.get("lcoe_eur_per_kwh"), locale, 3, "€/kWh")],
                        [text["f_scenario_payback"], _fmt(economics.get("simple_payback_years"), locale, 1, " years") or text["not_reported"]],
                        [text["f_scenario_discounted_payback"], _fmt(economics.get("discounted_payback_years"), locale, 1, " years") or text["not_reported"]],
                    ]
                )
            )
            scenario_blocks.append(
                _kv(
                    [
                        [text["f_scenario_install_cost"], _fmt(scenario.get("installation_cost_eur_per_kwp"), locale, 0, "€/kWp")],
                        [text["f_scenario_electricity_price"], _fmt(scenario.get("electricity_price_eur_per_kwh"), locale, 3, "€/kWh")],
                        [text["f_scenario_export_price"], _fmt(scenario.get("export_price_eur_per_kwh"), locale, 3, "€/kWh")],
                        [text["f_scenario_self_consumption"], _pct(scenario.get("self_consumption_pct"), locale)],
                        [text["f_scenario_maintenance"], _fmt(scenario.get("annual_maintenance_cost_eur_per_kwp"), locale, 0, "€/kWp/year")],
                        [text["f_scenario_degradation"], _pct(scenario.get("annual_degradation_pct"), locale, 2)],
                        [text["f_scenario_discount"], _pct(scenario.get("discount_rate_pct"), locale, 1)],
                        [text["f_scenario_lifetime"], _fmt(scenario.get("lifetime_years"), locale, 0, " years")],
                    ]
                )
            )
            cash_flows = economics.get("cash_flows") or []
            chart = svg.cash_flow_chart_svg(
                cash_flows,
                value_format=lambda value: format_number(value, locale, 0),
            )
            if chart:
                files["chart_solar_cash_flow.svg"] = chart.encode()
                scenario_blocks.append(
                    {
                        "type": "image",
                        "file": "chart_solar_cash_flow.svg",
                        "caption": text["f_scenario_cash_flow"],
                    }
                )
            if cash_flows:
                scenario_blocks.append(
                    {
                        "type": "table",
                        "columns": [
                            {"title": text["f_scenario_year"], "align": "right", "width": "14mm"},
                            {"title": text["f_scenario_generation_short"], "align": "right", "width": "31mm"},
                            {"title": text["f_scenario_revenue"], "align": "right", "width": "27mm"},
                            {"title": text["f_scenario_cash_flow"], "align": "right", "width": "29mm"},
                            {"title": text["f_scenario_cumulative"], "align": "right", "width": "32mm"},
                        ],
                        "rows": [
                            [
                                str(row.get("year", "")),
                                _fmt(row.get("generation_kwh"), locale, 0) or "–",
                                _fmt(row.get("revenue_eur"), locale, 0, "€") or "–",
                                _fmt(row.get("cash_flow_eur"), locale, 0, "€") or "–",
                                _fmt(row.get("cumulative_cash_flow_eur"), locale, 0, "€") or "–",
                            ]
                            for row in cash_flows
                        ],
                    }
                )
            register.append(
                {
                    "title": text["sec_solar_scenario"],
                    **_provenance(
                        solar_scenario_result.get("source"),
                        solar_scenario_result,
                        match_method="cadastral municipality code",
                        spatial_resolution="municipality",
                    ),
                }
            )
        else:
            reason = solar_scenario_result.get("reason")
            message_key = "solar_scenario_unavailable" if reason == "municipal_solar_unavailable" else "unavailable"
            scenario_blocks.append({"type": "unavailable", "text": text[message_key]})
        if solar_scenario_result.get("available") is True:
            scenario_blocks.append({"type": "note", "text": text["solar_scenario_note"]})
        sections.append(
            {"id": "solar_scenario", "title": text["sec_solar_scenario"], "blocks": scenario_blocks}
        )

    # --- per-building rooftop screening; never infer roof planes from footprints
    rooftop = inputs.get("building_rooftop")
    if rooftop is not None:
        rooftop_data = rooftop.get("data") if isinstance(rooftop.get("data"), dict) else {}
        rooftop_buildings = rooftop_data.get("buildings") or []
        roof_blocks: list[dict[str, Any]] = []
        if rooftop.get("available") is True and rooftop_buildings:
            table_rows = []
            for building in rooftop_buildings:
                if building.get("available") is not True:
                    building_id = building.get("building_id") or building.get("id")
                    roof_blocks.append({
                        "type": "note",
                        "text": f"{building_id}: {text['rooftop_building_unavailable']}" if building_id else text["rooftop_building_unavailable"],
                    })
                    continue
                economics = building.get("economics") or {}
                capacity = building.get("capacity_range_kwp") or building.get("capacity_kwp") or {}
                production = building.get("annual_yield_range_kwh") or building.get("annual_production_kwh") or {}
                lcoe = economics.get("lcoe_eur_per_kwh") or {}
                payback = economics.get("simple_payback_years") or {}
                table_rows.append([
                    str(building.get("building_id") or building.get("id") or "–"),
                    _fmt(building.get("footprint_area_sqm"), locale, 1, "m²") or "–",
                    _range_unit(capacity.get("min"), capacity.get("max"), locale, 1, "kWp") or "–",
                    _range_unit(production.get("min"), production.get("max"), locale, 0, "kWh/year") or "–",
                    _range_unit((economics.get("installation_cost_eur") or {}).get("min"), (economics.get("installation_cost_eur") or {}).get("max"), locale, 0, "€") or "–",
                    _range_unit((economics.get("npv_eur") or {}).get("min"), (economics.get("npv_eur") or {}).get("max"), locale, 0, "€") or "–",
                    _range_unit(lcoe.get("min"), lcoe.get("max"), locale, 3, "€/kWh") or "–",
                    _range_unit(payback.get("min"), payback.get("max"), locale, 1, "years") or "–",
                ])
                cash_flows_low = economics.get("cash_flows_low") or []
                cash_flows_high = economics.get("cash_flows_high") or []
                chart = svg.cash_flow_cumulative_band_svg(
                    cash_flows_low,
                    cash_flows_high,
                    label=text["f_scenario_cumulative"],
                    value_format=lambda value: format_number(value, locale, 0),
                )
                if chart:
                    file_name = f"chart_rooftop_{len(table_rows)}.svg"
                    files[file_name] = chart.encode()
                    roof_blocks.append({
                        "type": "image",
                        "file": file_name,
                        "caption": f"{text['f_roof_building']} {building.get('building_id') or building.get('id')} · {text['f_scenario_cumulative']}",
                    })
            if table_rows:
                roof_blocks.insert(0, {
                    "type": "table",
                    "columns": [
                        {"title": text["f_roof_building"], "align": "left", "width": "20mm"},
                        {"title": text["f_roof_area"], "align": "right", "width": "22mm"},
                        {"title": text["f_roof_capacity"], "align": "right", "width": "23mm"},
                        {"title": text["f_roof_production"], "align": "right", "width": "28mm"},
                        {"title": text["f_roof_capex"], "align": "right", "width": "21mm"},
                        {"title": text["f_roof_npv"], "align": "right", "width": "21mm"},
                        {"title": text["f_roof_lcoe"], "align": "right", "width": "19mm"},
                        {"title": text["f_roof_payback"], "align": "right", "width": "18mm"},
                    ],
                    "rows": table_rows,
                })
            total = rooftop_data.get("total") or {}
            total_economics = total.get("economics") or {}
            roof_blocks.insert(0, _kv([
                [text["f_roof_count"], _fmt(rooftop_data.get("building_count"), locale, 0)],
                [text["f_roof_included"], _fmt(rooftop_data.get("included_building_count"), locale, 0)],
                [text["f_roof_unavailable"], _fmt(rooftop_data.get("unavailable_building_count"), locale, 0)],
                [text["f_roof_capacity"], _range_unit((total.get("capacity_kwp") or {}).get("min"), (total.get("capacity_kwp") or {}).get("max"), locale, 1, "kWp")],
                [text["f_roof_production"], _range_unit((total.get("annual_production_kwh") or {}).get("min"), (total.get("annual_production_kwh") or {}).get("max"), locale, 0, "kWh/year")],
                [text["f_roof_capex"], _range_unit((total_economics.get("installation_cost_eur") or {}).get("min"), (total_economics.get("installation_cost_eur") or {}).get("max"), locale, 0, "€")],
                [text["f_roof_npv"], _range_unit((total_economics.get("npv_eur") or {}).get("min"), (total_economics.get("npv_eur") or {}).get("max"), locale, 0, "€")],
                [text["f_roof_lcoe"], _range_unit((total_economics.get("lcoe_eur_per_kwh") or {}).get("min"), (total_economics.get("lcoe_eur_per_kwh") or {}).get("max"), locale, 3, "€/kWh")],
                [text["f_roof_payback"], _range_unit((total_economics.get("simple_payback_years") or {}).get("min"), (total_economics.get("simple_payback_years") or {}).get("max"), locale, 1, "years")],
            ]))
            total_chart = svg.cash_flow_cumulative_band_svg(
                total_economics.get("cash_flows_low") or [],
                total_economics.get("cash_flows_high") or [],
                label=text["f_scenario_cumulative"],
                value_format=lambda value: format_number(value, locale, 0),
            )
            if total_chart:
                files["chart_rooftop_total.svg"] = total_chart.encode()
                roof_blocks.append({"type": "image", "file": "chart_rooftop_total.svg", "caption": text["f_scenario_cumulative"]})
            assumptions = rooftop.get("assumptions") or {}
            orientation_names = {
                "east": text["f_roof_east"],
                "south": text["f_roof_south"],
                "west": text["f_roof_west"],
            }
            orientation_scenarios = []
            for scenario in assumptions.get("orientation_scenarios") or []:
                if not isinstance(scenario, dict):
                    continue
                orientation = orientation_names.get(str(scenario.get("orientation") or ""))
                try:
                    aspect = float(scenario["aspect_degrees"])
                except (KeyError, TypeError, ValueError):
                    continue
                if orientation:
                    orientation_scenarios.append(
                        f"{orientation} ({format_number(aspect, locale, 0)}°)"
                    )
            technology = assumptions.get("technology")
            technology_label = (
                text["f_roof_crystalline"] if technology == "crystSi" else str(technology or "")
            )
            roof_blocks.append({"type": "note", "text": text["rooftop_screening_note"]})
            roof_blocks.append(_kv([
                [text["f_roof_capacity"], f"{assumptions.get('usable_area_fraction')} × {assumptions.get('module_power_kwp_per_sqm')} kWp/m²" if assumptions else None],
                [text["f_roof_orientation_scenarios"], "; ".join(orientation_scenarios) or None],
                [text["f_roof_tilt"], _fmt(assumptions.get("tilt_degrees"), locale, 0, "°") if assumptions else None],
                [text["f_roof_losses"], _pct(assumptions.get("loss_percent"), locale) if assumptions else None],
                [text["f_roof_technology"], technology_label or None],
                [text["f_scenario_install_cost"], _fmt(assumptions.get("installation_cost_eur_per_kwp"), locale, 0, "€/kWp") if assumptions else None],
                [text["f_scenario_electricity_price"], _fmt(assumptions.get("electricity_price_eur_per_kwh"), locale, 3, "€/kWh") if assumptions else None],
                [text["f_scenario_export_price"], _fmt(assumptions.get("export_price_eur_per_kwh"), locale, 3, "€/kWh") if assumptions else None],
                [text["f_scenario_self_consumption"], _pct(assumptions.get("self_consumption_pct"), locale) if assumptions else None],
                [text["f_scenario_maintenance"], _fmt(assumptions.get("annual_maintenance_cost_eur_per_kwp"), locale, 0, "€/kWp/year") if assumptions else None],
                [text["f_scenario_degradation"], _pct(assumptions.get("annual_degradation_pct"), locale, 2) if assumptions else None],
                [text["f_scenario_discount"], _pct(assumptions.get("discount_rate_pct"), locale, 1) if assumptions else None],
                [text["f_scenario_lifetime"], _fmt(assumptions.get("lifetime_years"), locale, 0, " years") if assumptions else None],
                [text["f_scenario_assumption_source"], text["rooftop_assumption_source"] if assumptions else None],
                [text["f_scenario_assumption_version"], assumptions.get("economic_assumption_set_version") if assumptions else None],
                [text["f_scenario_assumption_date"], assumptions.get("economic_assumption_reference_date") if assumptions else None],
                [text["f_scenario_replacement"], text["rooftop_replacement_assumption"] if assumptions else None],
            ]))
            if rooftop_data.get("truncated"):
                roof_blocks.append({"type": "note", "text": text["rooftop_truncated_note"]})
            register.append({
                "title": text["sec_rooftop"],
                **_provenance(
                    rooftop.get("source"),
                    rooftop,
                    model_version=rooftop.get("model_version"),
                    spatial_resolution="mapped OSM building footprint; PVGIS point on source geometry",
                ),
            })
        else:
            roof_blocks.append({"type": "unavailable", "text": text["unavailable"]})
        sections.append({"id": "building_rooftop", "title": text["sec_rooftop"], "blocks": roof_blocks})

    # --- annual VIIRS night radiance
    nightlights = inputs.get("nightlights") or {}
    n_blocks: list[dict[str, Any]] = []
    register.append({"title": text["sec_nightlights"], **_provenance(nightlights.get("source"), nightlights)})
    if nightlights.get("available") and nightlights.get("matched"):
        method_key = (
            "nightlights_point_method"
            if nightlights.get("match_method") == "representative_point_pixel"
            else "nightlights_mean_method"
        )
        n_blocks.append(
            _kv(
                [
                    [text["f_nightlights_radiance"], _fmt(nightlights.get("intensity_nw_cm2_sr"), locale, 4, "nW/(cm² sr)")],
                    [text["f_nightlights_year"], str(nightlights.get("data_vintage") or "") or None],
                    [text["f_nightlights_pixels"], _fmt(nightlights.get("valid_pixel_count"), locale, 0)],
                    [text["f_nightlights_method"], text[method_key]],
                ]
            )
        )
        n_blocks.append({"type": "note", "text": text["nightlights_note"]})
    elif nightlights.get("available"):
        n_blocks.append({"type": "unavailable", "text": text["nightlights_unmatched"]})
        n_blocks.append({"type": "note", "text": text["nightlights_note"]})
    else:
        n_blocks.append({"type": "unavailable", "text": text["unavailable"]})
    sections.append({"id": "nightlights", "title": text["sec_nightlights"], "blocks": n_blocks})

    # --- OMI
    zone = inputs.get("omi_zone") or {}
    o_blocks: list[dict[str, Any]] = []
    if confirmed_valuation.get("confirmed") is True:
        confirmed_min = _number(confirmed_valuation.get("sale_min_eur"))
        confirmed_max = _number(confirmed_valuation.get("sale_max_eur"))
        annual_rent = confirmed_valuation.get("annual_rent") or {}
        rent_min = _number(annual_rent.get("min_eur"))
        rent_max = _number(annual_rent.get("max_eur"))
        gross_min = rent_min / confirmed_max * 100 if rent_min is not None and confirmed_max else None
        gross_max = rent_max / confirmed_min * 100 if rent_max is not None and confirmed_min else None
        valuation_rows = [
            [text["f_confirmed_surface"], _fmt(confirmed_valuation.get("surface_sqm"), locale, 1, "m²")],
            [text["f_confirmed_basis"], confirmed_valuation.get("surface_basis")],
            [text["f_confirmed_type"], confirmed_valuation.get("property_type")],
            [text["f_confirmed_zone"], confirmed_valuation.get("zone")],
            [text["f_confirmed_state"], confirmed_valuation.get("conservation_state")],
            [text["f_confirmed_total"], _range_unit(confirmed_min, confirmed_max, locale, 0, "€")],
            [text["f_confirmed_rent"], _range_unit(rent_min, rent_max, locale, 0, "€/year")],
            [text["f_confirmed_yield"], _range_unit(gross_min, gross_max, locale, 2, "%")],
        ]
        accessories = confirmed_valuation.get("accessory_areas_sqm") or {}
        recorded_only = confirmed_valuation.get("recorded_only") or {}
        for key, label_key in (
            ("balcony_sqm", "f_recorded_balcony"), ("terrace_sqm", "f_recorded_terrace"),
            ("garden_sqm", "f_recorded_garden"), ("cellar_sqm", "f_recorded_cellar"),
            ("attic_sqm", "f_recorded_attic"),
        ):
            if accessories.get(key) not in (None, ""):
                valuation_rows.append([text[label_key], _fmt(accessories[key], locale, 1, "m²")])
        if recorded_only.get("floor") not in (None, ""):
            valuation_rows.append([text["f_recorded_floor"], str(recorded_only["floor"])])
        if recorded_only.get("lift") in {"yes", "no"}:
            valuation_rows.append([text["f_recorded_lift"], text["yes"] if recorded_only["lift"] == "yes" else text["no"]])
        o_blocks.append(_kv(valuation_rows))
        o_blocks.append({"type": "note", "text": text["confirmed_valuation_note"]})
        if accessories or recorded_only:
            o_blocks.append({"type": "note", "text": text["recorded_valuation_inputs_note"]})
    if zone.get("matched") and zone.get("zone"):
        o_blocks.append(
            _kv([[text["f_zone"], f"{zone['zone']}" + (f" · {zone['description']}" if zone.get("description") else "")]])
        )
        if zone.get("boundary_vintage"):
            o_blocks.append({
                "type": "note",
                "text": text["omi_boundary_note"].format(vintage=zone["boundary_vintage"]),
            })
        table_rows = []
        range_rows = []
        for q in quotes[:16]:
            metrics = q.get("derived_metrics") or {}
            table_rows.append(
                [
                    str(q.get("tipologia") or ""),
                    str(q.get("stato_conservazione") or ""),
                    _range(q.get("prezzo_min"), q.get("prezzo_max"), locale) or "–",
                    _range(q.get("locazione_min"), q.get("locazione_max"), locale, 1) or "–",
                    _pct(metrics.get("gross_rental_yield_pct"), locale, 2) or "–",
                    _pct(metrics.get("zone_percentile_pct"), locale, 0) or "–",
                ]
            )
            range_rows.append((str(q.get("tipologia") or ""), _number(q.get("prezzo_min")), _number(q.get("prezzo_max"))))
        if table_rows:
            o_blocks.append(
                {
                    "type": "table",
                    "columns": [
                        {"title": text["f_type"], "align": "left", "width": "1fr"},
                        {"title": text["f_state"], "align": "left", "width": "16mm"},
                        {"title": text["f_sale"], "align": "right", "width": "30mm"},
                        {"title": text["f_rent"], "align": "right", "width": "28mm"},
                        {"title": text["f_yield"], "align": "right", "width": "18mm"},
                        {"title": text["f_percentile"], "align": "right", "width": "20mm"},
                    ],
                    "rows": table_rows,
                }
            )
            chart = svg.range_bar_chart_svg(range_rows, 520.0, value_format=lambda v: format_number(v, locale, 0)) if len(range_rows) > 1 else None
            if chart:
                files["chart_omi_range.svg"] = chart.encode()
                o_blocks.append({"type": "image", "file": "chart_omi_range.svg", "caption": text["chart_omi_range"]})
        points = _history_points(inputs.get("omi_history"), (picked or {}).get("stato_conservazione"))
        history_chart = svg.band_line_chart_svg(points, 520.0, 150.0, value_format=lambda v: format_number(v, locale, 0))
        if history_chart:
            files["chart_omi_history.svg"] = history_chart.encode()
            o_blocks.append({"type": "image", "file": "chart_omi_history.svg", "caption": text["chart_omi_history"]})
            o_blocks.append(
                {
                    "type": "table",
                    "columns": [
                        {"title": text["f_semester"], "align": "left", "width": "1fr"},
                        {"title": text["f_sale"], "align": "right", "width": "40mm"},
                        {"title": text["f_rent"], "align": "right", "width": "40mm"},
                    ],
                    "rows": [
                        [
                            p["label"],
                            _range(p["min"], p["max"], locale) or "–",
                            _range(p["rent_min"], p["rent_max"], locale, 1) or "–",
                        ]
                        for p in reversed(points[-12:])
                    ],
                }
            )
        if not history_chart:
            o_blocks.append({"type": "note", "text": text["history_none"]})
        o_blocks.append({"type": "note", "text": text["zone_note"]})
        register.append({"title": text["sec_omi"], **_provenance((inputs.get("omi_quotes") or {}).get("source") or zone.get("source"), inputs.get("omi_quotes"), model_version=(inputs.get("omi_quotes") or {}).get("derived_metrics_model"))})
        if zone.get("boundary_source"):
            register.append({
                "title": text["omi_boundary_title"],
                **_provenance(zone["boundary_source"], {
                    "data_vintage": zone.get("boundary_vintage"),
                    "match_method": zone.get("match_method"),
                    "spatial_resolution": zone.get("spatial_resolution"),
                }),
            })
    else:
        o_blocks.append({"type": "unavailable", "text": text["unavailable"]})
    sections.append({"id": "omi", "title": text["sec_omi"], "blocks": o_blocks})

    # --- source register
    sources = []
    seen: set[tuple[str, str]] = set()
    versions: list[str] = []
    for item in register:
        key = (str(item.get("source")), str(sorted((item.get("metadata") or {}).items())))
        if key in seen:
            continue
        seen.add(key)
        sources.append({"title": item["title"], "rows": source_register_rows(item.get("source"), item.get("metadata") or {}, locale)})
        meta = item.get("metadata") or {}
        version = "/".join(str(v) for v in (meta.get("dataset_version") or meta.get("data_vintage"), meta.get("model_version")) if v)
        if version:
            versions.append(f"{item['title']}={version}")

    personal: list[dict[str, Any]] = []
    if saved:
        tags = ", ".join(saved.get("tags") or [])
        personal.append(
            _kv(
                [
                    [text["f_label"], saved.get("label")],
                    [text["f_status"], saved.get("status_label") or saved.get("status")],
                    [text["f_priority"], str(saved["priority"]) if saved.get("priority") is not None else None],
                    [text["f_favorite"], text["yes"] if saved.get("is_favorite") else text["no"]],
                    [text["f_tags"], tags or None],
                    [text["f_notes"], saved.get("notes")],
                ]
            )
        )

    qr = svg.qr_svg(page_url) if page_url else None
    if qr:
        files["qr.svg"] = qr.encode()

    document_limits: list[str] = []
    if document_type:
        from land_registry.documents.registry import get_document_type

        spec = get_document_type(document_type)
        if spec is not None:
            english = locale == "en"
            sections = [section for section in sections if section["id"] in spec.sections]
            text = dict(text)
            text["doc_title"] = spec.title_en if english else spec.title_it
            text["purpose_title"] = "Purpose and limits" if english else "Finalità e limiti"
            text["purpose_text"] = spec.purpose_en if english else spec.purpose_it
            document_limits = [spec.limits_en if english else spec.limits_it]
            if document_type in {"identita-particella", "rischio-sito", "stima-valore", "fotovoltaico"}:
                allowed_kpis = {
                    "identita-particella": {"area", "buildings", "perimeter"},
                    "rischio-sito": {"area", "seismic"},
                    "stima-valore": {"area", "omi_price", "f_confirmed_total"},
                    "fotovoltaico": {"area", "buildings"},
                }[document_type]
                kpis = [item for item in kpis if item["label"] in {text[key] for key in allowed_kpis}]

    contents = [s["title"] for s in sections] + [text["sec_sources"]] + ([text["sec_personal"]] if personal else [])
    variables = {
        "locale": locale,
        "text": text,
        "report": {
            "id": report_id,
            "date": now.strftime("%d/%m/%Y" if locale == "it" else "%Y-%m-%d"),
            "timestamp": now.strftime("%Y-%m-%d %H:%M UTC"),
            "url": page_url or "",
        },
        "parcel": {
            "reference": reference,
            "municipality": comune_display,
            "province": province_code,
            "sheet": str(sheet),
            "parcel": str(parcel_no),
            "subline": " · ".join(
                part
                for part in (
                    f"{text['f_sheet']} {sheet}" if sheet else "",
                    f"{text['f_parcel']} {parcel_no}" if parcel_no else "",
                    region_display,
                )
                if part
            ),
        },
        "kpis": kpis,
        "chips": chips,
        "contents": contents,
        "has_cover_map": bool(cover_map),
        "has_qr": bool(qr),
        "not_replace_items": text["not_replace_items"].split("|") + document_limits,
        "sections": sections,
        "sources": sources,
        "versions": "; ".join(versions) if versions else text["r_no_versions"],
        "personal": personal,
    }
    return variables, files


# -- rendering ------------------------------------------------------------------------------------------------------

_engine: Any = None


def _get_engine() -> Any:
    global _engine
    if _engine is None:
        from aecs4u_documents import DocumentEngine

        _engine = DocumentEngine(extra_templates_dir=TEMPLATES_DIR)
    return _engine


def new_report_id() -> str:
    return f"PR-{uuid.uuid4().hex[:12].upper()}"


async def render_dossier_pdf(variables: dict[str, Any], files: dict[str, bytes]) -> bytes:
    """Compile the Typst template to PDF bytes."""
    return await _get_engine().render(TEMPLATE_NAME, variables, extra_files=files)


def map_url(base_url: str, reference: str) -> str:
    return f"{base_url.rstrip('/')}/map?parcel={quote(reference, safe='')}"


__all__ = [
    "TEMPLATES_DIR",
    "bracket_label",
    "build_dossier",
    "format_number",
    "gather_inputs",
    "labels",
    "map_url",
    "new_report_id",
    "profile_matches_parcel",
    "render_dossier_pdf",
    "source_register_rows",
]
