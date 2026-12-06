# Zornade parcel reports — Palermo, Foglio 15, Particella 642

Parcel `G273_001500.642`, Via Grazia Deledda 21 (also Via Vitaliano Brancati 34/36), Palermo (PA).
Source: https://app.zornade.com/?lat=38.178966&lng=13.302248&zoom=19&parcel=67093872
All reports generated 6 Dec 2026, reference `ZRN-67093872` (document refs `ZRD-SCH-20261206-67093872`).

Files are in `/mnt/mobile/downloads/` (`zornade_67093872_*.pdf`, plus the court appraisal
`15147855_perizia.pdf`). This summary was written by reading the extracted text of all seven
PDFs and an OCR pass over the court appraisal (see the last section for OCR caveats).

Zornade lists **7 reports** for this parcel (not 9). Every report shares one template:
cover with 3 headline numbers, numbered chapters, a "Fonti" line per chapter, a limits page
and a data fingerprint ("Impronta dei dati"). Figures are frozen at the generation date.

## 1. Overview

| # | File suffix | Report | Pages | Headline numbers |
|---|---|---|---|---|
| 1 | `dati-catastali` | Dati catastali della particella ("Scheda della particella") | 8 | OMI 1,150–1,500 €/m²; 1 of 4 hazards present (seismic); cadastral income n/a |
| 2 | `dossier-immobile` | Dossier immobile | 10 | Asking 295,000 € = 523 €/m² vs zone 1,325 €/m² (−60.5 %); gross rental yield 3.8 %; expected annual loss n/a |
| 3 | `rischio-sito` | Zona sismica e rischio del sito | 9 | PGA at site 0.188 g; flood: outside mapped area; subsidence not distinguishable from zero |
| 4 | `rischio-assicurativo` | Relazione di rischio per l'assicurazione | 10 | Rebuild value 578,100 € (1,025 €/m² × 564 m²); no expected loss in euros |
| 5 | `valore-ricostruzione` | Stima del valore di ricostruzione | 5 | 578,100 €; ±10 % area = ±57,400 € |
| 6 | `stima-valore` | Valore OMI e stima del valore | 5 | 750,000 € (649,000–846,000 €); 1,330 €/m²; yield 3.8 % |
| 7 | `fotovoltaico` | Simulatore fotovoltaico del tetto | 5 | 28.7 kWp, 42,021 kWh/yr; NPV 20 yr 49,874 €; payback 7.4 yr |

## 2. Report-by-report contents

### 1. Dati catastali (8 pp.)
Chapters: summary, cadastral identification, site, buildings and energy, site hazards, services
and liveability, zone value, demographic/income context, surroundings, limits.
- Identity: parcel 642, sheet 15, area 2,192.5 m², 3 registered addresses (main: Via Deledda 21;
  Via Brancati 34 and 36). Category, class, sub, cadastral income, build year, floors: *non disponibile*.
- Site: CORINE 112 "tessuto urbano discontinuo"; Urban Atlas 11240 (very low density); elevation 37.9–39.3 m,
  slope 1°, aspect N.
- Buildings: 2 residential, footprint 563.7 m² (25.7 % coverage); PV 28.7 kWp, suitability high.
- Hazards: seismic zone 2, PGA 0.16 g; no flood or landslide area; subsidence −0.6 mm/yr.
- Services: only 30 OSM places within 1 km, so counts are deliberately not printed.
- Zone: OMI E5, 1,150–1,500 €/m². Census section: 162 residents, 63 households, 64 dwellings
  (2 vacant); municipal mean income 23,119 €; night-light "very bright".
- Surroundings: no heritage constraints or mapped places inside the parcel.

### 2. Dossier immobile (10 pp.)
A buyer's due-diligence file. Chapters: summary, identity, price vs zone, 10-year OMI series,
site risk, energy, context, **8 questions for the seller**, limits.
- Compares the *declared* asking price (295,000 €, 564 m²) with the OMI zone average.
- OMI band flat at 1,150–1,500 €/m² for the last six semesters (2023 S2 – 2026 S1).
- Expected annual loss not computed ("catena del rischio incompleta"); energy class unknown (no APE).
- Lists five checks no public data can cover: building/planning compliance, mortgages and liens,
  condominium costs, energy certificate, chain of title.
- Questions raised include whether the cadastral plan matches reality, which building permits and
  any amnesty (condono) exist, structural/seismic works, liens, lease status, roof constraints.

### 3. Zona sismica e rischio del sito (9 pp.)
Chapters: risk summary, location, reference seismic hazard, local amplification, hydrogeological risk,
subsidence, exposure, expected loss, limits.
- Commune zone 2; PGA on rigid soil 0.157 g (NTC grid node 674 m away); Vs30 680 m/s, subsoil
  class B, topography T1 → amplification S = 1.20 → **0.188 g at site**.
- No ISPRA flood or landslide polygon intersects the parcel.
- EGMS subsidence −0.3 mm/yr (2020–2025), within noise.
- No euro expected loss: the continental model computes no flood depth here, so the damage chain
  cannot close; chapter 08 lists what is missing.

### 4. Relazione di rischio per l'assicurazione (10 pp.)
Same technical chapters as report 3, with an opening chapter 00 built around the declarable amount.
- Rebuild value **578,100 €** (564 m² declared × 1,025 €/m²) as the figure to declare on a
  catastrophe policy (criterion of D.L. 39/2025 art. 3-bis and ANIA guidelines).
- Warns that under-insurance is paid proportionally (Civil Code art. 1907): an 80 % sum insured turns
  a 100,000 € loss into 80,000 €.
- Hazard classes only; no expected loss in euros (same gap as report 3).

### 5. Stima del valore di ricostruzione (5 pp.)
- Method: JRC maximum damage 739 €/m² (2010 prices) × ISTAT construction-cost index 1.3876
  (Sept 2026) = 1,025 €/m²; × 564 m² gross = 578,100 €.
- The 564 m² is the user-declared area (also equal to the building footprint). Height/floors are
  known for only 8.3 % / 2.3 % of buildings, so volume is not inferred.
- Sensitivity: 508 m² → 520,700 €; 620 m² → 635,500 €.
- Explicitly not a bill of quantities, appraisal or asseveration; not market or cadastral value.
- Compared with market value in the closing chapter.

### 6. Valore OMI e stima del valore (5 pp.)
- Inputs (declared): apartment, normal condition, 564 m² deduced from the footprint.
- OMI zone E5 (Cardillo–Lanza di Scalea–Olimpo), semester 2025 S2, "Abitazioni civili" normale
  1,150–1,500 €/m², central 1,330 €/m² → **750,000 €** (649,000–846,000 €). No coefficients applied.
- Other typologies in zone: villas 1,550–2,300; economy homes 770–1,100; garages 930–1,300 €/m².
- Rent 4 €/m²/month (≈28,100 €/yr), gross yield 3.8 %. Zone changes: 0 % over 1, 3, 10 years; +8.2 % over 5.
- Zone E5 is at percentile 58 of 49 zones in Palermo (median 1,275 €/m²).

### 7. Simulatore fotovoltaico del tetto (5 pp.)
- Directive (EU) 2024/1275 art. 10 calendar (2026–2029); Italy missed the 29 May 2026 transposition
  date, so no obligation binds private owners yet.
- 28.7 kWp on 18° pitch, 1,466 kWh/kWp; 42,021 kWh/yr (modern module) / 41,395 kWh/yr (prudent).
- Capex 43,004 €, NPV(20 yr, 4 % real) 49,874 €, simple payback 7.4 yr, LCOE 0.094 €/kWh.
- Model, not a survey: no shading, chimneys or heritage constraints considered.

## 3. Observations and inconsistencies

- **Surface drives everything.** Reports 2, 4, 5 and 6 use 564 m², the footprint of the OSM buildings,
  while the court appraisal measures ~1,378 m² commercial surface (see §4). Zornade's valuation and
  rebuild value are therefore proportionally low for this property.
- **Property type.** Report 6 values an "apartment" at the civil-housing rate; the villa band
  (1,550–2,300 €/m²) would be more appropriate for a detached villino.
- **Hazard numbers differ between documents.** The map panel and report 1 show PGA 0.16 g and
  subsidence −0.6 mm/yr; reports 3/4 show 0.157 g rock, 0.188 g at site and −0.3 mm/yr.
- **Asking price.** The 295,000 € in report 2 is a user-entered input, not a market observation.
- **Missing data in all reports:** cadastral category/income, build year, floors, energy class.

## 4. Court appraisal — `15147855_perizia.pdf`

Tribunale di Palermo, Sez. VI Civile – Esecuzioni Immobiliari, R.Gen.Es. **3082/2022**,
CTU report by an engineer appointed by the judge (parties anonymised as "Soggetto A c/ Soggetto B").
128 pages: annex 1 of 3 (photographs and inspection minutes) bound together with the 67-page
general report (pages ~2–70 of the PDF). The PDF text layer is only a repeated header, so the
content below comes from OCR (Italian, 130 dpi); figures were read from OCR and should be
checked against the scan before quoting.

- **Task:** update the value of a villa at Via Vitaliano Brancati 36 (Cardillo), foglio 15, parcel 642
  subs 6, 7, 9, 10, 13, 14 with land subs 11–12, for a judicial division and sale. Oath 15 Apr 2024;
  site visits 24 Jul, 26 Aug and 15 Oct 2024.
- **Property:** two-storey villino plus basement (cat. A/7), garden, ~159 m² pool, covered porch, garage
  (C/6), technical rooms; land ~2,159 m² in cadastre. One single lot ("Lotto A").
- **Planning status:** built under permit n. 3155 of 29 Dec 1978 but *in difformity*; two amnesty
  applications filed 28 Jan 1986 (prot. 1764 and 1762) with fees paid; the original permit file was not found.
  Additional unauthorised works since: internal layout changes, merged three levels, new terrace, enlarged
  technical room, pool with changing rooms, equipped porch, external stairs. Estimated regularisation cost
  (fees, urbanisation, technical) **≈ 95,000 €**.
- **Surface:** covered area 889.9 m² (279.1+318.9+291.9) → weighted commercial surface **1,377.75 m²**
  (pool at 80 %, garden at 10 % …); a second, narrower computation gives 1,210.41 m².
- **Valuation:**
  - Comparison method: 1,377.75 m² × 1,450 €/m² (range 1,150–1,750 from OMI, Borsino, agencies) ≈ **1,997,000 €**.
  - Income method: 4.50 €/m²/month on 1,210.41 m² ≈ 5,450 €/month → 65,400 €/yr × 0.85 / 3.5 % ≈ **1,590,000 €**.
  - Mean 1,793,500 € − 95,000 € regularisation = 1,698,500 €.
  - Minus 15 % forced-sale discount ⇒ **≈ 1,443,725 €** (indicative auction value).

### How it compares with Zornade

| Measure | Zornade | Court appraisal |
|---|---|---|
| Surface used | 564 m² (footprint, declared) | 1,377.75 m² commercial (889.9 m² covered) |
| Unit price | 1,330 €/m² (OMI civil housing) | 1,450 €/m² (villa market mix) |
| Value | 750,000 € (649–846 k€) | 1,793,500 € market; 1,443,725 € after abuses and forced-sale discount |
| Rebuild value | 578,100 € | not computed |
| Planning compliance | "not verified" (listed as a check to do) | amnesty pending, extra unauthorised works, ≈ 95 k€ to regularise |

Zornade's own "limits" pages flag exactly the gaps the CTU report fills (building compliance, liens,
declared surface); the asking price used in the dossier (295,000 €) is far below both estimates.

## 5. Caveats

- Zornade PDFs were read via `pdftotext`; charts and maps were not inspected visually.
- The appraisal was OCR'd, so numbers (parcel subs, amounts) may contain OCR errors; annexes
  (photos, floor plans, inspection minutes) were not read in detail.
- Nothing here is legal, tax or valuation advice; both document types say so themselves.
