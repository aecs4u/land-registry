"""Purpose-specific parcel documents and their input contracts."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class DocumentTypeSpec:
    id: str
    title_it: str
    title_en: str
    purpose_it: str
    purpose_en: str
    limits_it: str
    limits_en: str
    sections: tuple[str, ...]
    required_inputs: tuple[str, ...] = ()
    audience_it: str = "Proprietari e professionisti"
    audience_en: str = "Owners and professionals"
    page_range: str = "4–8 pages"
    available: bool = True
    availability_reason_it: str = ""
    availability_reason_en: str = ""

    def as_dict(self, locale: str = "it") -> dict[str, Any]:
        english = locale.lower().startswith("en")
        return {
            "id": self.id,
            "title": self.title_en if english else self.title_it,
            "purpose": self.purpose_en if english else self.purpose_it,
            "limits": self.limits_en if english else self.limits_it,
            "audience": self.audience_en if english else self.audience_it,
            "page_range": self.page_range,
            "required_inputs": list(self.required_inputs),
            "sections": list(self.sections),
            "available": self.available,
            "availability_reason": (
                self.availability_reason_en if english else self.availability_reason_it
            ) or None,
        }


DOCUMENT_TYPES: tuple[DocumentTypeSpec, ...] = (
    DocumentTypeSpec(
        "identita-particella", "Identità della particella", "Parcel identity",
        "Identifica la particella catastale e riassume i dati territoriali associati.",
        "Identifies the cadastral parcel and summarises its linked territorial data.",
        "Non è una visura catastale ufficiale e i confini sono indicativi.",
        "This is not an official cadastral extract and parcel boundaries are indicative.",
        ("map", "cadastre", "location", "buildings", "anncsu_addresses"),
        audience_it="Proprietari e tecnici", audience_en="Owners and property professionals", page_range="4–6 pages",
    ),
    DocumentTypeSpec(
        "rischio-sito", "Rischi del sito", "Site risks",
        "Raccoglie i dati disponibili su pericoli, vincoli e terreno.",
        "Collects available hazard, protection and terrain evidence.",
        "La copertura varia per fonte; l'assenza di un record non equivale a rischio nullo.",
        "Coverage varies by source; a missing record does not mean zero risk.",
        ("cadastre", "location", "risks", "terrain", "land_cover", "nightlights"),
        audience_it="Proprietari e tecnici", audience_en="Owners and property professionals", page_range="5–8 pages",
    ),
    DocumentTypeSpec(
        "stima-valore", "Stima indicativa OMI", "Indicative OMI estimate",
        "Calcola un intervallo indicativo da una superficie, base e tipologia confermate.",
        "Calculates an indicative range from a confirmed surface, basis and property type.",
        "Le quotazioni OMI sono riferimenti di mercato e non una perizia.",
        "OMI quotations are market references, not an appraisal.",
        ("cadastre", "location", "omi"),
        ("surface_sqm", "surface_basis", "property_type", "zone", "conservation_state", "confirmed"),
        audience_it="Proprietari, acquirenti e professionisti", audience_en="Owners, buyers and property professionals", page_range="3–5 pages",
    ),
    DocumentTypeSpec(
        "fotovoltaico", "Screening fotovoltaico", "Photovoltaic screening",
        "Mostra uno scenario preliminare basato su impronte e ipotesi dichiarate.",
        "Shows a preliminary scenario based on footprints and stated assumptions.",
        "Non è un progetto d'impianto né una verifica di obblighi normativi.",
        "This is not an installation design or a determination of legal obligations.",
        ("cadastre", "location", "building_rooftop"),
        ("building_id",),
        audience_it="Proprietari e tecnici energetici", audience_en="Owners and energy professionals", page_range="3–6 pages",
    ),
    DocumentTypeSpec(
        "dossier-acquisto", "Dossier acquisto", "Purchase dossier",
        "Riunisce identità catastale, contesto, rischi e riferimenti OMI.",
        "Brings together cadastral identity, context, risks and OMI references.",
        "Non contiene un prezzo dichiarato e non sostituisce verifiche professionali.",
        "It contains no declared price and does not replace professional checks.",
        ("cadastre", "location", "buildings", "risks", "terrain", "land_cover", "population", "income", "omi"),
        audience_it="Acquirenti e professionisti immobiliari", audience_en="Buyers and real-estate professionals", page_range="6–10 pages",
    ),
    DocumentTypeSpec(
        "valore-ricostruzione", "Valore di ricostruzione", "Reconstruction value",
        "Stima un costo di ricostruzione da superfici e costi unitari documentati.",
        "Estimates a reconstruction cost from documented areas and unit costs.",
        "Non è disponibile finché non sono scelti e verificati una fonte dei costi, il relativo riuso e il metodo di calcolo.",
        "Unavailable until a cost source, reuse terms and calculation method have been selected and reviewed.",
        ("cadastre", "buildings", "reconstruction_cost"),
        audience_it="Proprietari, tecnici e professionisti assicurativi",
        audience_en="Owners, property professionals and insurance professionals",
        page_range="3–5 pages",
        available=False,
        availability_reason_it="In attesa della scelta e verifica della fonte dei costi di ricostruzione e del relativo riuso.",
        availability_reason_en="Waiting for a selected and reviewed reconstruction-cost source and reuse terms.",
    ),
    DocumentTypeSpec(
        "rischio-assicurativo", "Esposizione assicurativa", "Insurance exposure",
        "Riunisce evidenze di pericolo e ipotesi documentate sul valore di ricostruzione.",
        "Combines hazard evidence with documented reconstruction-value assumptions.",
        "Non è una polizza, una valutazione assicurativa o una consulenza legale. Applicabilità, esclusioni e scadenze richiedono verifica ufficiale.",
        "This is not an insurance policy, insurance valuation or legal advice. Applicability, exemptions and deadlines require official review.",
        ("cadastre", "risks", "reconstruction_cost"),
        audience_it="Imprese, proprietari e professionisti assicurativi",
        audience_en="Businesses, owners and insurance professionals",
        page_range="4–7 pages",
        available=False,
        availability_reason_it="In attesa della verifica legale, della fonte dei costi e dei criteri di applicabilità.",
        availability_reason_en="Waiting for legal review, a reconstruction-cost source and verified applicability criteria.",
    ),
)

_BY_ID = {item.id: item for item in DOCUMENT_TYPES}

# Q7's 30-day archive, 90-day resolved-alert and PDF+manifest policies are
# approved. Keep archive creation fail-closed until the deployed database and
# object-store backup lifecycle and scheduled purge have been verified.
DOCUMENT_ARCHIVE_ENABLED = False
DOCUMENT_ARCHIVE_DISABLED_REASON = {
    "it": "Archiviazione sospesa finché non sono verificate la cancellazione a 30 giorni e la scadenza dei backup.",
    "en": "Archiving is paused until 30-day deletion and backup expiry are verified.",
}


def get_document_type(type_id: str) -> DocumentTypeSpec | None:
    return _BY_ID.get(type_id)


def missing_inputs(type_id: str, inputs: dict[str, Any]) -> list[str]:
    spec = get_document_type(type_id)
    if spec is None:
        return []
    missing = [key for key in spec.required_inputs if inputs.get(key) in (None, "")]
    if "confirmed" in spec.required_inputs and inputs.get("confirmed") is not True:
        missing.append("confirmed")
    if "surface_sqm" in inputs:
        try:
            surface = float(inputs["surface_sqm"])
            if not math.isfinite(surface) or surface <= 0 or surface > 10_000_000:
                missing.append("surface_sqm")
        except (TypeError, ValueError):
            missing.append("surface_sqm")
    if type_id == "stima-valore" and inputs.get("surface_basis") not in {"commercial", "net", "gross"}:
        missing.append("surface_basis")
    return list(dict.fromkeys(missing))


def missing_input_message(type_id: str, missing: list[str], locale: str = "it") -> str:
    english = locale.lower().startswith("en")
    labels = {
        "surface_sqm": "commercial surface" if english else "superficie",
        "surface_basis": "surface basis" if english else "base della superficie",
        "property_type": "property type" if english else "tipologia",
        "building_id": "building" if english else "edificio",
        "zone": "OMI zone" if english else "zona OMI",
        "conservation_state": "conservation state" if english else "stato di conservazione",
        "confirmed": "explicit confirmation" if english else "conferma esplicita",
    }
    names = ", ".join(labels.get(name, name) for name in missing)
    return (
        f"Missing required inputs: {names}." if english
        else f"Dati richiesti mancanti: {names}."
    )


__all__ = ["DOCUMENT_TYPES", "DocumentTypeSpec", "get_document_type", "missing_input_message", "missing_inputs"]
