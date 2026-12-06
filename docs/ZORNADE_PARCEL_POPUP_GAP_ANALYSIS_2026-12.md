# Parcel panel gap analysis: land-registry `/map` vs. Zornade (December 2026)

*Zornade observation date: 2026-12-04. Land-registry baseline: commit
`463e477` (`origin/main`), reviewed 2026-12-05 before implementation on
`feature/zornade-parcel-popup-gaps`. The gap matrix records that baseline;
§6 is the implementation plan and rollout gate. This is not a deployment
verification.*

The broader history (July–October 2026) is in
[ZORNADE_GAP_ANALYSIS.md](ZORNADE_GAP_ANALYSIS.md). This document covers only
what Zornade has added or changed since then and what the panel still lacks.

## 0. Ground rules for this plan

- **No Zornade data.** The Zornade-sourced datasets were deprecated on
  2026-10-21 (see [CANONICAL_MAP_LAYERS.md](CANONICAL_MAP_LAYERS.md)). Every
  feature below must use an authoritative or open primary source, never
  Zornade's API or numbers. The comparison is about **product features and
  presentation**, not about data to copy.
- **Evidence first,** as in [PARCEL_DOSSIER.md](PARCEL_DOSSIER.md):
  - missing data is "not available", never 0;
  - municipal or zone values are labelled with their scope;
  - each sourced value carries its source, reference period and available
    dataset/model version; never imply that a source version exists when it
    does not.
- **Copy and tests:**
  - every new user-facing string needs Italian and English catalog entries;
    use the map catalog contract tests for the relevant UI surface;
  - section renderers stay DOM-free so they can be tested under Node (see the
    header of `land_registry/static/parcel-panel.js`).

## 1. Evidence

| Source | What it shows |
|---|---|
| Zornade pop-up transcripts, 2026-12-04 (not in the repo) | UI and displayed-value observations for two parcels: **Palermo G273 foglio 9 particella 1452** (urban, 3 buildings) and **Ravenna H199 sezione C foglio 101 particella 2** (rural, 1 building, cultural-heritage record nearby). Seven PDFs per parcel were inspected for type and length only, not for factual or legal accuracy. |
| `land_registry/templates/map_v2.html` | Header actions, stat strip, section navigation and footer actions |
| `land_registry/static/parcel-panel.js` | Six navigation anchors and the current section registry |
| `land_registry/static/parcel-panel-core.js` | Shared renderers and pure helpers, including census, risk and OMI |
| `docs/PARCEL_DOSSIER.md`, `land_registry/parcel_dossier.py`, `land_registry/routers/parcel_dossier.py` | Existing Typst dossier, endpoint and documented limitations |

**Evidence limits.** The Zornade transcripts and PDFs are not included here,
so another reviewer cannot independently reproduce their contents. Findings
F1–F6 are observations from two sample parcels, not a population-wide audit;
F3 is a signal to investigate, not proof of a hard-coded value. Land-registry
comparisons describe source wiring and UI in the reviewed local checkout,
which was dirty during review. They do not establish live data availability,
national coverage, production behavior or document correctness. Recheck
coverage and behavior on the target host before turning a “Parity” or “Ahead”
rating into an acceptance claim.

### 1.1 How Zornade's pop-up is organised now

- **Tabs are anchors, not views.** Documenti, Valore, Immobile, Energia,
  Territorio and Contesto scroll one continuous panel; each tab has a
  description tooltip. Sections load lazily as they come into view.
- **Header:** five figures (area, buildings, risk score 0–100, €/m², number of
  documents ready). Two of them have tooltips explaining how they are computed.
- **Documents first.** A "Documenti" tab lists seven generable PDFs and two
  announced ones, plus an archive of the PDFs already generated for the parcel.
  Sections whose figures appear in a generated PDF show a "Dal documento"
  badge with the figure frozen at generation date.
- **Valuation is a form with a headline result.** It shows a value and a range
  immediately, using defaults: the building footprint as the floor area,
  "apartment" and "normal condition". Three optional sub-forms are mostly
  "recorded, not applied".
- **Per-building rooftop solar:** roof orientation and tilt, a 20-year cash-flow
  chart, a potential class per building, and a simulator with household habits.
- **Context:** modelled population, income (Gini, price-to-income ratio, bracket
  distribution), night lights, ISTAT demographics (sex, age pyramid,
  education, household size), ANNCSU addresses, points of interest and **MiC
  cultural-heritage records** ("Vincoli culturali").
- **Header menu ⋮:** Save · Share link · two shortcut documents · "Genera e
  invia a un cliente" · Close.

### 1.2 How the land-registry panel is organised now

- **Header:** title, subtitle, Expand, Favourite ☆, Copy link, Download PDF
  (the Typst dossier) and Close.
- **Stat strip:** Area · Sheet · OMI total range (from SISTER buildings) · Flood/landslide
  (municipal) · OSM footprints · Risk context meter (municipal). Each cell
  states its scope. The SISTER total is computed automatically when unit data
  support it; the card warns the user to confirm the recorded/proxy surface and
  OMI basis, but the current total and header cell can appear before that
  confirmation.
- **Navigation:** six anchor buttons scroll through one continuous panel.
  Sections load lazily, and the active tab or section is reflected in the URL
  hash (`#valore`, `#immobile` or `#sezione-…`). These are not separate tab
  panels.

  | Tab | Sections |
  |---|---|
  | Value | Cadastre, Main address, OMI valuation, PVP auctions |
  | Property | Buildings (SISTER), Cadastral OpenData, OSM building footprints, ANNCSU addresses |
  | Territory | Environmental risks, Parcel-scale hazards, Protection constraints, Terrain, Land cover, Demanio concessions, Ground movement (EGMS), Criticality bulletin, Active fires |
  | Context | Municipality, Income, Night lights, Census 2021, Safety, Demographic indicators, Quality of life, POIs |
  | Energy | Municipal solar potential, PV cash-flow scenario |
  | Data | Data coverage |

- **Footer:** Purchase cadastral query · Save parcel · Find adjacent parcels ·
  SISTER building records · Open attribute table · Clear selection.

## 2. Gap matrix

Legend: **Ahead** (land-registry has a materially stronger disclosed feature
in the reviewed implementation) · **Parity** (similar user-facing feature,
with any coverage caveat stated) · **Gap** (observed Zornade feature absent
here) · **Partial** (some of the feature exists) · **Different measure** (the
features are not directly comparable) · **Deferred** (not committed until
inputs or ownership are defined) · **Don't copy** (the observed implementation
has a specific evidence or safety problem). These are product-comparison
judgments, not data-quality or nationwide-coverage ratings.

### 2.1 Documents and reports

| # | Zornade feature | land-registry today | Status |
|---|---|---|---|
| D1 | Catalogue of 7 purpose-specific PDFs: cadastral identity, site/seismic risk, insurance catastrophe report, rebuild value, buyer dossier, rooftop PV/EPBD, OMI valuation | One general Typst dossier (7–8 pages) with an optional PV scenario | **Gap** |
| D2 | A separate page per document type, listing purpose, pages, data needed, limits and a sample PDF | None | **Gap** |
| D3 | Per-user archive of generated PDFs, with a reference number and the key figures stored with each one | `X-Report-ID` header; nothing is stored | **Gap** |
| D4 | "Dal documento" badges: a figure frozen at generation date, shown next to the live one | None | **Gap** |
| D5 | Send by email, and "Genera e invia a un cliente" | None | **Gap** (needs a product decision) |
| D6 | White-label licence (reported €490/yr to remove attribution, €900 for own branding) | Not applicable | Product decision, not a feature gap; verify the offer before any current pricing comparison |
| D7 | "Coming soon" entries: document file checklist, document consistency check | None | **Deferred** until the checklist and validation rules have owners and authoritative sources |
| D8 | Monthly free quota (20 documents) | Rate limits only | Product decision |

### 2.2 Value tab

| # | Zornade feature | land-registry today | Status |
|---|---|---|---|
| V1 | Headline value and range shown at once, using defaults (footprint as floor area, apartment, normal condition) | The manual OMI estimator waits for a quote and surface; the SISTER path can show a total based on inferred category and recorded/proxy area before confirmation | **Don't copy** the Zornade default; gate the existing SISTER total on explicit confirmation (F1) |
| V2 | Gross/net surface switch (net × 1.15) with tooltips | Single "surface used" input | **Gap** (small); do not adopt the 1.15 conversion without a method applicable to the selected surface basis |
| V3 | Condition coefficient (excellent/normal/to renovate), and floor/lift adjustment ("a high floor without a lift is worth less") | Condition is part of the OMI quote selection only; no floor/lift factor | **Gap** |
| V4 | Outdoor spaces (balcony, terrace, garden) and cellar/attic, weighted into the surface (cellar 50 % if connected, 25 % if not) | None | **Gap** |
| V5 | Recorded-only fields: year built, renovation, energy class, systems, exposure, condo fees, occupancy, constraint | None (V5 was deferred on 2026-10-17) | Low value: Zornade does not apply them either |
| V6 | Declared price (deed or asking) replaces the headline and is kept in history | None (V10 was deferred on 2026-10-17) | **Gap**, needs a decision; it also feeds the buyer dossier |
| V7 | Rent estimate for the property in € per year, with gross yield | Gross yield and rent per m² by quote; no total in € | **Partial** |
| V8 | Price change over 6 months / 1 / 3 / 5 / 10 years and percentile within the comune | Trend deltas for the same horizons with an explicit formula; percentile with the number of comparable zones | **Ahead** (formula and periods are disclosed) |
| V9 | Chart of 22 semesters (min–max band, mean sale price, mean rent) | Sale-price history chart, up to 24 semesters | **Partial** (the rent line is missing) |
| V10 | Zone quotes table with yield per type and min–max spread change | Full quotes table with yield and percentile | **Parity** |
| V11 | Header €/m² is the mean of residential types, explained in a tooltip | Strip cell shows a total SISTER-unit estimate range, in euros, not €/m² | **Different measure**; do not describe these as parity |
| V12 | PVP auctions | Parcel match and nearby sales with a radius and map toggle | **Ahead** (Zornade has nothing) |

### 2.3 Property tab

| # | Zornade feature | land-registry today | Status |
|---|---|---|---|
| P1 | Cadastral identity (INSPIRE id, sheet, section, area) | Same, plus SISTER units and Cadastral OpenData | **Ahead** |
| P2 | Buildings from OSM: count, footprint, coverage, residential share | OSM footprint coverage card | **Partial** (residential/other split is missing) |
| P3 | ANNCSU address list: all civic numbers on the parcel | Geocoded ANNCSU access points matched to parcel geometry | **Partial**; un-geocoded addresses and regional/municipal coverage gaps prevent an “all addresses” claim |

### 2.4 Energy tab

| # | Zornade feature | land-registry today | Status |
|---|---|---|---|
| E1 | Rooftop PV per building: maximum kWp from the footprint, roof azimuth and tilt, PVGIS production (modern and conservative), potential class, CAPEX/NPV/LCOE/payback, 20-year cash-flow chart | Municipal aggregate, plus a scenario where the user supplies the system size | **Gap** (largest content gap) |
| E2 | Custom simulator: kWp, segment, household consumption, habits (recorded only) | Scenario form with 9 financial inputs, recomputed server-side for the PDF | **Parity/Ahead** on inputs; the habits are recorded only in Zornade too |
| E3 | Rooftop PV and EPBD obligation document | None | **Gap** (part of D1) |

### 2.5 Territory tab

| # | Zornade feature | land-registry today | Status |
|---|---|---|---|
| T1 | CORINE land cover | CORINE card with class shares | **Parity** |
| T2 | Urban Atlas 2021 land use and artificial-surface classes | None | **Gap** (small); no separate soil-sealing percentage is inferred from land-cover classes |
| T3 | Terrain: elevation, slope, aspect, roughness | Terrain card | **Parity** (coverage depends on the host) |
| T4 | Risks: seismic zone and PGA, PAI flood class, EGMS subsidence, composite score | Same, plus parcel-scale ISPRA polygons, coastal change, SITAP protection, DPC bulletin, FIRMS fires | **Ahead** |
| T5 | One risk score in the header (0–100) with a low/high label | Risk context meter, labelled as municipal | **Parity**; land-registry discloses the scope |

### 2.6 Context tab

| # | Zornade feature | land-registry today | Status |
|---|---|---|---|
| C1 | Modelled parcel population (WorldPop dasymetric) with confidence | ISTAT census-section residents and density matched by parcel centroid; no WorldPop parcel aggregate | **Gap** for the parcel-level model and confidence; the census-section figure is a different, explicitly scoped measure |
| C2 | Income: mean, Gini, price-to-income ratio, brackets, estimated median | Income card with grouped Gini, brackets, value-to-income comparison | **Partial** (no estimated median) |
| C3 | Night lights (VIIRS) | Night-lights card | **Parity** |
| C4 | Demographics: sex, age pyramid, education levels, household-size distribution | Census **section** (finer than Zornade's municipal figures): residents, households, dwellings, employment, tertiary education, foreign share, vacancy, mean household size; 5-year age groups by sex | **Ahead** on resolution; **Gap** on the full education distribution and household-size distribution |
| C5 | MiC cultural-heritage records near the parcel (name, type, ICCD code) | `cultural_heritage` is a coverage block only; records are not loaded | **Gap** (high value for constrained properties) |
| C6 | POIs on the parcel (Foursquare) | POIs within 1 km | **Partial**; the radius and provider differ, so parcel-level equivalence is not established |

### 2.7 Panel-wide UX

| # | Zornade feature | land-registry today | Status |
|---|---|---|---|
| U1 | "Save this parcel to get fire and criticality alerts" | Favourites plus shortlist filters by active hazard; no notification | **Gap** (alerts) |
| U2 | "How it is computed" tooltip on most metrics | Per-section source/version/method metadata and notes | **Ahead** on provenance; **Gap** on per-metric help |
| U3 | Description tooltip on each tab | None | **Gap** (trivial) |
| U4 | Document count in the header and in a tab badge | None (depends on D1/D3) | **Gap** |
| U5 | Continuous scroll with anchor tabs | Continuous scroll with anchor navigation, lazy sections and URL hashes | **Parity**; optional print-friendly “show all” is a separate enhancement |
| U6 | ⋮ menu with shortcuts to the most-used documents | Separate header and footer buttons | **Gap** (small; follows D1) |
| U7 | Data coverage tab | Present | **Ahead** (Zornade has none) |
| U8 | Purchase cadastral query, SISTER records, adjacency, attribute table | Present | **Ahead** |

## 3. Zornade findings not to copy

These come from the two parcels examined. They are the reasons behind the
"Don't copy" ratings and should become acceptance tests for our versions.

- **F1. The observed default valuation can be badly wrong.**
  - The footprint of *all* buildings becomes the floor area of *one*
    apartment.
  - Ravenna: 493 m² across 5 civic numbers and a medical practice → €666,000.
  - Palermo: three buildings combined into 262 m² → €348,000.
  - The transcripts associate these same totals with the document flow, but
    the PDF contents were not reviewed; treat document-level accuracy as
    unverified.
  - Rule for us: never show a total property estimate without a
    user-confirmed valuation basis and type. A footprint suggestion must say
    it is building footprint area, not floor or commercial surface.
- **F2. Labels do not say the period or the scope.**
  - Price changes are computed up to the 2026/1 point while the label says
    "semester 2025/2".
  - The series has 21 points but is labelled "22 semesters".
  - Sex and demographic indicators are municipal but appear next to local
    values, without saying so.
  - Rule: show the reference period where applicable and the spatial scope for
    every figure. Keep the underlying comparison period explicit in trend
    labels and exports.
- **F3. An unexplained repeated estimate.** The estimated median income is
  €20,500 for both Palermo and Ravenna. This warrants checking the method,
  inputs and rounding; two observations do not establish that the value is
  wrong or hard-coded.
- **F4. A cultural-heritage record is shown as "nearby" without its distance or
  whether it overlaps the parcel,** even when the record may be the building
  itself (Villa Ginanni-Corradini, Ravenna). Rule: show the relation
  (contains / intersects / distance), distance method and source geometry
  type/precision.
- **F5. The age pyramid is synthetic.** The male and female bars are the same
  distribution scaled by the sex ratio (constant ratio 1.045 and 1.100). The
  tooltip promises bands up to 85+, but the chart stops at 70+. Ours uses real
  5-year groups by sex and must stay that way.
- **F6. Formatting defects:** "++8,0%", municipal population "157,233.81",
  "percentile 58 su 49 zone".

## 4. Feature plan

Work packages can ship separately once their source, privacy and product gates
are met. Effort is an order-of-magnitude estimate in developer-days for one
person familiar with the codebase; it excludes upstream data acquisition,
licensing negotiations, external-provider changes, legal review and production
operations. Priority: **P1** = next, **P2** = after that, **P3** = when
capacity allows. Re-estimate after the first technical spike for each package.

### WP1. Document catalogue and archive (D1–D4, U4, U6). Priority P1, about 12–15 days

**Goal:** turn the single dossier into a catalogue of purpose-specific
documents. Each document is built from the same blocks, stored, numbered and
retrievable.

1. **Document type registry** (`land_registry/documents/registry.py`, new).
   - Each type declares: id, title, purpose, audience, the blocks it includes,
     the inputs it needs (with validation), page range and its limits text.
   - First types:

     | Type | Content |
     |---|---|
     | `identita-particella` | Today's dossier, without the valuation and PV scenario |
     | `rischio-sito` | Risks, constraints, terrain, EGMS, bulletin |
     | `stima-valore` | OMI estimator result plus history, with the user's inputs (WP2) |
     | `fotovoltaico` | The per-building rooftop estimate (WP3) or today's scenario |
     | `dossier-acquisto` | Parcel and OMI evidence; add an asking-price comparison only if Q1 is approved and the user supplies that price |

   - Later types:

     | Type | Content |
     |---|---|
     | `valore-ricostruzione` | Rebuild cost: footprint × floors × a cost per m² from a cited source (for example ISTAT construction-cost index × a regional base cost). The source and licence must be chosen first. |
     | `rischio-assicurativo` | Business-asset exposure and documented reconstruction-value assumptions. Treat the legal framework in [L. 213/2023](https://www.normattiva.it/eli/stato/LEGGE/2023/12/30/213/CONSOLIDATED), art. 1, commi 101–111, as subsequently amended; confirm applicability, deadlines and exclusions from official sources, including the [2025 coordinated amendments](https://www.normattiva.it/eli/id/2025/05/30/25A03157/CONSOLIDATED/), and do not present the report as insurance or legal advice. |

2. **Reuse `build_dossier` blocks.** `parcel_dossier.py` already describes
   sections as `kv` / `table` / `image` / `note` / `unavailable` blocks. Each
   document type selects blocks plus a cover and a limits page; the Typst
   template stays layout-only.
3. **Archive.**
   - New table `parcel_document` (PostgreSQL, user-scoped): id, user, national
     reference, type, inputs (JSON), snapshot of key figures (JSON), dataset
     versions, report id, storage key, size, created_at.
   - PDFs are stored through `aecs4u-storage` (`storage.py`). Apply the
     approved Q7 retention, deletion, backup-expiry and export contract in §5;
     verify the configured provider and restore procedure before launch.
     Reports may contain user-provided or parcel-linked information.
   - Reference numbers must be unique per document, not per parcel; Zornade
     reuses `ZRN-<fid>` for all seven.
   - Persist enough immutable build metadata to explain a stored PDF later:
     validated inputs, source/dataset versions actually used, renderer/template
     version and a content hash. Do not claim a snapshot is reproducible if
     source data were not snapshotted.
   - Make generation idempotent on client retry so a timeout does not create
     duplicate archive entries or quota charges.
4. **API:**

   | Method | Path | Purpose |
   |---|---|---|
   | `GET` | `/api/v1/documents/types` | Catalogue, with the inputs each type needs |
   | `POST` | `/api/v1/documents/{type}/{reference}` | Generate; returns the archive entry |
   | `GET` | `/api/v1/documents?parcel_reference=` | User-scoped archive list, optionally filtered to one parcel |
   | `GET` | `/api/v1/documents/{id}/pdf` | Download |
   | `DELETE` | `/api/v1/documents/{id}` | Delete from the archive |

   Keep `GET /api/v1/enrichment/parcel/dossier/{ref}` as an alias of
   `identita-particella`.
5. **Panel.**
   - A "Documents (n)" entry in the header ⋮ menu and a Documents section,
     listing the types with their required inputs.
   - Types whose inputs are missing show what is missing (for example "needs
     a confirmed surface") instead of failing.
   - The archive is listed with the snapshot figures. Sections whose figures
     are in a stored document show a "from document dd/mm/yyyy" badge, with
     the live value next to it and a difference marker when they differ.
6. **Landing pages** (`/documents/{type}`) with purpose, limits, required
   inputs and a sample PDF rendered from a fixture parcel.

**Acceptance:**
- each available type renders in Italian and English from deterministic
  fixtures for both review cases; parcel-specific missing inputs produce the
  documented unavailable/blocked state rather than a fabricated example;
- missing inputs block generation with a specific message;
- the archive survives a restart;
- snapshot badges appear only when a stored document exists;
- authorization tests prove one user cannot list, download or delete another
  user's reports; tests also cover the registry, validation, retention and
  archive endpoints.

### WP2. Valuation completeness (V2–V4, V6, V7, V9). Priority P1, about 6–8 days

Keep the rule from F1: no value without a confirmed surface and type.

1. **Surface basis.** Make the entered basis explicit (for example, measured
   commercial surface or a separately labelled net/gross measurement). Do not
   silently convert net area by × 1.15. [DPR 138/1998, Allegato C](https://www.normattiva.it/eli/id/1998/05/12/098G0190/ORIGINAL)
   concerns cadastral-surface calculation; verify that any cited rule actually
   applies to the chosen valuation basis before using its weights. Record the
   basis and conversion, if any, in the tooltip and PDF.
2. **Pertinenze.**
   - Add inputs for balcony, terrace, garden, cellar and attic.
   - Only apply weighted areas after confirming the applicable measurement
     standard and its ratios. Do not assume cadastral-surface coefficients are
     automatically suitable for an OMI-based value estimate.
3. **Condition and floor.**
   - Apply the condition through the OMI state (the quotes are per state).
   - Add a floor/lift adjustment only if a published, citable coefficient set
     is adopted; otherwise record the input without applying it and say so.
     Zornade does the same for most fields.
4. **Footprint suggestion.**
   - Offer "use building footprint (n m²)" as an explicit button.
   - Never pre-fill silently. Warn when the parcel has more than one building
     or more than one civic number.
   - Apply the same explicit-confirmation gate to SISTER auto-estimates:
     confirm each unit's category/quote and surface basis before including it
     in a parcel total. Automatically inferred or proxy surfaces must not
     reach the stat strip before confirmation; report omitted units clearly.
5. **Declared price (decision needed, see §5).**
   - Deed or asking price and year, stored with the user's saved parcel only
     if the product decision and retention/access rules permit it.
   - Show it next to the OMI band (inside / below / above), never instead of
     it.
6. **Rent and yield for the property.** Rent band × confirmed surface × 12,
   giving annual rent and gross yield, labelled before costs and taxes.
7. **Rent line in the history chart.**

**Acceptance:**
- the estimate changes as expected for each new input (unit tests on the
  pure functions in `parcel-panel-core.js`);
- every coefficient has a source note;
- recorded-only inputs do not silently change the estimate;
- no total estimated property value appears before the user confirms the
  surface basis and type; €/m² source quotes remain clearly labelled as
  market-reference data, not a property estimate.

### WP3. Per-building rooftop PV (E1, E3). Priority P2, about 8–10 days

1. **Data and method.**
   - OSM building footprints (already in PostGIS for provisioned regions),
     with source date and completeness caveat.
   - A footprint does not reveal the roof planes, pitch or azimuth. Do not
     present a minimum-rotated-rectangle bearing as observed roof orientation.
     Start with an explicitly labelled screening range or a user-selected
     roof assumption; use imagery/3D roof data only when its source, date and
     licence support that level of detail.
   - Derive a capacity range from a documented usable-area and module-layout
     method. Treat Zornade's 0.5–0.65 as a comparison observation, not an
     adopted coefficient.
2. **Yield.** Call PVGIS (JRC API) with declared coordinates, azimuth and tilt
   assumptions. The [JRC PVGIS API](https://joint-research-centre.ec.europa.eu/photovoltaic-geographical-information-system-pvgis/using-pvgis-5/api-non-interactive-service_en)
   uses `-90°` for east, `0°` for south and `90°` for west; these are screening
   scenarios, not observed roof planes. PVGIS 5.3 documents a rate limit of 30
   API calls per second per source IP and may return 529 when computation
   capacity is overloaded. Keep the application below that limit with a shared
   token bucket refilling at 20 calls per second (burst capacity five) and six
   distributed in-flight slots; handle 429 and 529 with a stale-cache fallback
   where possible. Cache by
   rounded coordinates, azimuth, tilt, API/model
   version and calculation parameters; apply timeouts, rate limits and stale
   cache behavior.
   The server already recomputes PVGIS for the dossier scenario
   (`solar_economics.py`).
3. **Economics.** Reuse the shared economics calculator. Show a screening
   capacity range, production, CAPEX, NPV, LCOE, payback and a 20-year
   cumulative cash-flow chart per building and in total. Cite and date the
   installation-cost, electricity-price, discount-rate, degradation and
   replacement assumptions.
4. **Labelling.** State that this is a screening scenario, not an installation
   design or maximum capacity. Show the roof and economic assumptions, source
   vintages, excluded shading/obstructions, uncertainty range and whether
   user-confirmed consumption/tariffs are used. Keep the municipal aggregate
   as a separate, collapsed context section.
5. **EPBD document** (`fotovoltaico` type in WP1). Add an Article 10 summary
   only after checking [Directive (EU) 2024/1275](https://eur-lex.europa.eu/eli/dir/2024/1275/oj/eng),
   applicable Italian transposition and implementing criteria at release time.
   Keep legal applicability, exemptions and the “as of” date visible; do not
   infer an obligation for a parcel from its rooftop estimate.

**Acceptance:**
- eligible footprints in the Palermo and Ravenna samples produce screening
  ranges with source coverage, assumptions and uncertainty shown; unsupported
  footprints remain unavailable;
- a PVGIS outage leaves the municipal section working and the building section
  "unavailable";
- cache entries are reused and invalidated when the model version or
  calculation parameters change.

### WP4. Missing context and territory layers (C1, C2, C4, C5, T2). Priority P2, about 6–9 days

1. **Modelled parcel population (C1).** Use the official [WorldPop API](https://api.worldpop.org/v3/documentation), which provides polygon counts from a versioned 100 m population grid and documents CC BY 4.0 reuse. Its anonymous limits are 60 requests per minute, 1,000 per day and three concurrent requests per source IP; reserve a smaller shared application budget and coordinate concurrency across service instances. Record the data year and dataset release with each result. A grid aggregate is a modelled area estimate, not an observation of occupants. The Global2 API response does not provide a parcel-level confidence interval. WorldPop's separate [WOPR API](https://apps.worldpop.org/woprVision/woprAPI.html) can return posterior population samples and derive credible intervals for country-specific releases, but Italy is not present in the current [WOPR country catalogue](https://wopr.worldpop.org/); it therefore cannot currently supply a compatible interval for Italian parcels. Show uncertainty as unavailable unless an applicable Italy source-backed interval becomes available. Do not invent a confidence score or allocate people to individual buildings without a reviewed method.

2. **Cultural heritage (C5).** First confirm an authoritative bulk source,
   reuse terms and geometry semantics. Only then load eligible MiC records
   (Vincoli in Rete / Carta del Rischio, with ICCD codes) into
   `spatial.protection_area` or a sibling table, following
   [PROTECTION_CONSTRAINTS_CONTRACT.md](PROTECTION_CONSTRAINTS_CONTRACT.md).
   - Show the relation to the parcel: contains / intersects / within *n* m.
   - Show the geometry precision: point vs polygon vs address-geocoded.
   - Keep the block unavailable until those gates are met; do not publish
     scraped or discovery-only records as complete or legally binding data.

   **Source review update (2026-12-05):** ICCD says Catalogo Generale records
   are queryable as ArCo linked data and downloadable under open terms, but
   its interoperability page names CC BY 4.0 while a representative geometry
   record is marked CC BY-SA 4.0. Treat the applicable licence as unresolved
   until the dataset/record terms are reconciled. ICCD also describes location
   as either georeferencing entered by a cataloguer or coordinates generated
   by the system; SIGECweb documents address geocoding when a record lacks
   georeferencing. This supports a possible **separate, non-exhaustive
   catalogue-context** view with explicit precision, not a binding or complete
   protection layer. Keep it unavailable until licensing, coverage and
   geometry-method handling are approved. Sources: [ICCD interoperability and
   reuse](https://iccd.cultura.gov.it/it/per-condividere/interoperabilita),
   [ICCD on catalog geolocation](https://iccd.cultura.gov.it/getFile.php?id=1946),
   [SIGECweb geocoding](https://iccd.cultura.gov.it/getFile.php?id=1933), and a
   [sample ArCo geometry record](https://dati.cultura.gov.it/lodview-arco/resource/Geometry/1000062002-geometry-point.html).
3. **Urban Atlas 2021 (T2).** Copernicus Land Monitoring Service, functional
   urban areas only. Add it as a second row in the Land cover card, with the
   sealing class, and state that it is unavailable outside the covered urban
   areas.
4. **Census distributions (C4).**
   - Add the full education-level distribution and the household-size
     distribution from the census-section data, if the section tables carry
     them.
   - Otherwise use the municipal figures with an explicit scope label.
5. **Estimated median income (C2).** Only estimate from IRPEF brackets if the
   distribution supports a defensible estimate; state the interpolation and
   reference year. If an open-ended bracket prevents identification, show a
   bound or “not available.” Investigate the repeated value in F3 without
   assuming it proves an implementation defect.

**Acceptance:**
- each new value shows its scope and source in the section metadata;
- WorldPop results show their model year, release, grid resolution and polygon method; the confidence interval is explicitly unavailable when the source does not provide one;
- the coverage tab lists the new blocks.

### WP5. Alerts for saved parcels (U1). Priority P2, about 5–7 days

1. A scheduled job (Cloud Run job or the existing worker) matches opted-in
   saved parcels against:
   - new FIRMS detections within a configurable radius (the default 25 km
     matches the panel);
   - new or materially changed DPC bulletin zones at orange or red.
2. Delivery:
   - an in-app notifications page (the `/notifications` route exists in
     `legal_pages.py` and must become a real page);
   - optional email, with opt-in, frequency limits and unsubscribe.
3. The panel save prompt explains the alert ("save to receive fire and
   criticality alerts"), and the shortlist shows the last alert per parcel.

**Acceptance:**
- no alert is created or sent without the relevant user preference;
- each alert links to the parcel, the source record and its time;
- duplicates are suppressed per parcel/source event and severity changes are
  distinguishable from repeated snapshots;
- stale source data and partial coverage are shown, never reported as “no
  hazard.”

### WP6. Panel UX polish (U2, U3, V2 tooltips, P2, F6). Priority P3, about 3–4 days

1. Description tooltip on each navigation anchor (mirroring the section list).
2. A "How is this computed?" tooltip or popover on header figures and key
   metrics: area, €/m², risk score, PIR/affordability, Gini, yield,
   percentile. Reuse the text already in section notes.
3. A residential/other split in the OSM building card.
4. An optional "Show all sections" / print view that expands the continuous
   section list. Keep the current anchor navigation.
5. Formatting checks against F6: no doubled signs, locale-correct separators,
   correct pluralisation.

### WP7. Sending documents to clients (D5). Priority P3, decision first

- Email a stored document (WP1) to an address the user enters, with a short
  message.
- Rate-limited and logged, with no tracking pixels.
- The professional branding licence (D6) and quotas (D8) are commercial
  decisions; they are out of scope for engineering until decided.

## 5. Decisions needed

| # | Question | Default if not decided |
|---|---|---|
| Q1 | Declared price (WP2.5): store it per user and use it in the buyer dossier? (Deferred on 2026-10-17.) | Do not collect or store a declared price; ship the buyer dossier with the OMI band only |
| Q2 | Floor/lift coefficient: adopt a published coefficient set, or record only? | Record only, with a note |
| Q3 | Rebuild-value and insurance documents: which cost source (licence and update cadence)? | Not built until a source is chosen |
| Q4 | Email delivery of documents and alerts (WP5/WP7): which provider, and the consent copy | In-app notifications only |
| Q5 | Document quotas and branding: free tier limits, paid tiers? | No quota beyond rate limits; land-registry branding only |
| Q6 | D7 checklist and document-consistency rules: which evidence is required, and who maintains the rules? | Defer both tools until their data sources and validation owner are agreed |
| Q7 | How long should archived PDFs, their figure snapshots and alert records be retained; when must backup copies expire; and what should a user export (PDF only or PDF plus metadata/input manifest)? | **Approved 2026-12-05:** archive files for 30 days; resolved alerts for 90 days after resolution; purge deleted data from backups within 30 days; export a PDF plus JSON manifest. Keep launch gated until the configured backup and restore lifecycle is verified. |

**Approved Q7 retention and export contract (2026-12-05):**

- Archive PDFs and their input/source snapshots expire 30 days after generation.
  Expired archives become unavailable immediately; a retryable purge removes
  the PDF object, archive row and linked canonical document metadata.
- An alert resolves when its owner explicitly resolves it or when its source
  reports fresh, complete coverage and no longer reports that event. Stale,
  partial or unknown feeds cannot auto-resolve an alert. Active alerts have no
  fixed age expiry; a resolved event and its in-app notification are retained
  for 90 days after `resolved_at`.
- User deletion and expiry remove active database and object-store copies.
  Provider backups and object versions must stop being restorable within 30
  days after deletion. Restore procedures must verify provider deletion records
  and apply them before restored user data is served. The selected database
  and storage provider settings still need operational readback before launch.
- A user export is a ZIP containing the archived PDF and `manifest.json`. The
  manifest includes the parcel reference, submitted inputs, available source
  dates, dataset/calculation versions, renderer version and template hash
  prefix. It excludes storage keys and other users' data. This convenience
  export is separate from any formal data-rights response.

These durations are operational policy, not periods prescribed by the GDPR:
it requires storage limitation and erasure without undue delay, while
portability applies under specified legal bases and to data within its scope
([GDPR Articles 5, 17 and 20](https://eur-lex.europa.eu/eli/reg/2016/679/oj/eng/)).
The EDPB's 2025 coordinated right-to-erasure review also calls out
backup-deletion procedures and retention periods as areas where controllers
need defined processes ([EDPB report](https://www.edpb.europa.eu/system/files/documents/2026-02/edpb_cef-report_2025_right-to-erasure_en.pdf)).
The storage adapter supports multiple providers but does not itself establish
backup expiry. Q7 is decided; the archive and alert launch gates now depend on
provider lifecycle, backup expiry and restore-replay evidence.

## 6. Development roadmap and delivery gates

The work packages above describe the feature scope. This section turns them
into implementation increments, with the prerequisites and evidence required
to ship each increment. Keep the estimates in §4 as person-days; they exclude
the source-acquisition, licensing, legal and operations work listed there.
These are scope estimates, not remaining-effort commitments: M0.1 must first
identify which changes already exist on the implementation branch and whether
they meet the acceptance evidence below. Re-estimate unfinished slices after
that review and the first technical spike for each package.

### 6.1 Before implementation: establish the baseline

1. Recheck the target branch, `HEAD`, working-tree diff and source versions.
   This review used a dirty checkout, including changes in map and statistics
   code; implementation must preserve unrelated changes and review any overlap
   before editing those files.
2. Trace the existing contracts before adding parallel ones:
   `parcel-panel.js` / `parcel-panel-core.js` for panel registration and pure
   calculations; `routers/enrichment.py` and `routers/parcel_dossier.py` for
   parcel enrichment and report endpoints; `parcel_dossier.py` for report
   assembly; and `solar_economics.py` for shared PV assumptions/calculation.
3. Confirm the production persistence and schema-change path, the configured
   `aecs4u-storage` adapter, the current user-auth dependency, and whether the
   chosen background-job runner is already deployed. The repository has both
   PostgreSQL and SQLite-backed saved-parcel paths; decide explicitly which
   environments must support the new archive and alert records before choosing
   their storage contract.
4. Resolve source gates for each data-bearing package. Record source owner,
   licence/reuse terms, geographic coverage, update cadence, stable identifiers
   and expected unavailable states. A source that fails these checks stays
   unavailable in the UI and is not represented by fixture or scraped data.
5. Apply the documented defaults for unresolved product questions in §5.
   Decisions that affect stored personal data, legal claims or paid services
   remain release blockers even when a code path can be prototyped.

**Exit:** a reviewed implementation baseline, named owners for source and
retention decisions, and fixture contracts for the Palermo and Ravenna review
parcels. The fixtures must encode only verified/reproducible values; transcript
observations that cannot be reproduced remain notes, not expected outputs.

#### M0 source-readiness register

Record one row per source and keep the evidence with the source catalog or the
package's implementation notes. A source is ready only when its reuse terms,
scope, vintage and failure behavior are known; a code adapter or a successful
local query alone does not satisfy this gate.

| Source or data family | Record before implementation | Gate if unresolved |
|---|---|---|
| OMI quotes and SISTER units | Source release, quote period, unit/category mapping, surface provenance and the confirmation state exposed to the user | Keep market quotes distinct from an estimate; do not include inferred or proxy unit surfaces in a parcel total. |
| OSM building footprints | Extract date, regional coverage, geometry quality and available tags | Keep residential/other classification unknown when tags do not support it; footprint area is not floor area or roof area. |
| WorldPop population grid | API/data release, data year, grid resolution, citation and reuse terms, polygon aggregation method, provider limits and any available uncertainty fields; check whether Italy has a compatible WOPR posterior release | Label counts as modelled estimates for the parcel polygon; enforce the shared per-IP request/concurrency budget; show confidence unavailable when the applicable Italy source supplies no parcel-level interval. The current WOPR catalogue has no Italy population release. |
| PVGIS and rooftop assumptions | API/model vintage, request parameters, coordinates, timeout/cache policy, usable-roof method and each economic assumption's source/date | Show an assumptions-based screening range or unavailable state; never present inferred roof orientation as measured. |
| Census, education and household distributions | Statistical unit, reference year, field/denominator definitions, coverage and suppression/missing-value rules | Label section versus municipality scope; do not estimate a median income when the brackets cannot identify it. |
| Urban Atlas 2021 | Product release and class schema, EPSG:3035 geometry, functional-urban-area coverage, class mapping units, attribution terms, download credentials and the indexed import contract. CLMS describes 790 FUAs and per-FUA FlatGeobuf packages. | Use the vector layer for area-weighted parcel shares only after an indexed local/source-database import is provisioned. The WMS is not sufficient for parcel class shares. Show unavailable outside an included FUA and never extrapolate. |
| MiC cultural-heritage sources | Bulk-access owner, per-dataset/record reuse terms, stable IDs, geometry type/precision/method, update cadence and completeness evidence. ICCD ArCo LOD is queryable, but its official page and a sample record name different CC licences; ICCD/SIGEC may return cataloguer geometry or address-geocoded points. | Keep records unpublished until the licence discrepancy, coverage and geometry method are resolved. If approved, label catalogue records as non-exhaustive context, never as binding constraints. |
| FIRMS and DPC alerts | Source timestamps, freshness thresholds, geographic coverage, stable event identity and material-change rules | A stale or partial feed cannot produce a “no hazard” state or a notification that implies complete coverage. |
| Document archive and notification storage | Supported database/storage backends, user-ownership boundary, backup behavior, retention, deletion and export contract | Q7 is approved. Keep launch gated until the configured database backups and object-store versions expire within 30 days, restore replay is documented, and scheduled cleanup is verified. |
| Reconstruction cost and EPBD content | Citable cost inputs and their reuse terms; current official legal sources, Italian transposition and applicability criteria | Do not publish a reconstruction value or parcel-specific legal obligation until its method and legal review are complete. |

The register is a readiness checklist, not evidence that these sources have
already been licensed, provisioned or verified in production. In particular,
the heritage, Urban Atlas, reconstruction-cost and EPBD items remain explicit
gates until their required evidence is recorded.

### 6.2 Ordered implementation increments

| Increment | Scope and implementation order | Exit evidence |
|---|---|---|
| M1 — Trustworthy valuation (WP2, 6–8 days) | Define the confirmed-input contract first; gate both manual and SISTER-derived totals; add explicit footprint suggestion; implement only sourced coefficients; then wire the rent/yield and history changes into the panel and report inputs. | Tests prove an unconfirmed or ambiguous basis cannot produce a total, confirmed inputs change the estimate, and recorded-only fields have no calculation effect. Italian and English labels identify the basis and source. |
| M2 — Document catalogue and archive foundation (WP1, 12–15 days) | Add the type registry and deterministic block selection; preserve the current dossier as `identita-particella`; design the versioned schema and storage lifecycle; implement user-scoped, idempotent generation/list/download/delete endpoints; add the catalogue, archive and frozen snapshot badges; then add the type landing pages. | Fixture PDFs render from the same registered types in both locales; restart preserves archive entries; cross-user access is denied; retries do not duplicate reports or quota use; the legacy dossier route remains compatible. |
| M3 — Context and territory gaps (WP4, 6–9 days) | Split the package into independent slices: WorldPop parcel estimates and census distributions; Urban Atlas coverage; IRPEF median only if statistically identifiable; cultural-heritage source discovery and licensing as a separate gate before importer/schema work. For WorldPop, check the Italy catalogue before using WOPR posterior intervals; keep confidence unavailable when the applicable source has no interval. Update the coverage card for each shipped slice. | Each slice shows scope, reference date, source and coverage; WorldPop confidence is not fabricated; unsupported regions show unavailable. Cultural-heritage records are not exposed until source terms and geometry semantics pass review. |
| M4 — Per-building rooftop PV (WP3, 8–10 days) | Run a bounded source/method spike; define the building-footprint response and uncertainty model; implement PVGIS integration/cache with outage behavior; reuse shared economics; add building-level and combined views; only then add the EPBD report content after the legal-transposition check. | Palermo/Ravenna fixtures show an assumptions-backed range or unavailable state; PVGIS failure does not break other sections; cache invalidation follows model/parameter changes; no roof orientation is presented as observed without supporting data. |
| M5 — Saved-parcel alerts (WP5, 5–7 days) | Define opt-in preferences and event identity; implement source freshness, explicit owner resolution and complete-feed change detection; retain resolved events/notifications for 90 days; add a scheduled matcher and in-app notification persistence/page; wire the panel prompt and shortlist summary. Keep email delivery out until Q4 is decided. | Opt-out users receive no alerts; repeated source snapshots do not duplicate an event; material severity changes remain distinguishable; stale/partial feeds cannot auto-resolve events or become a “no hazard” result. |
| M6 — Panel polish (WP6, 3–4 days) | Add metric/tab help using existing source notes; add the OSM residential/other split only if the source supports it; improve number and plural formatting; then add the optional show-all/print view without changing anchor navigation. | Locale, keyboard and narrow-screen checks pass; all displayed help matches the underlying calculation and scope; formatting cases from F6 have regression coverage. |
| M7 — Client email (WP7, estimate after decision) | Implement only after provider, consent wording, rate limits and logging are selected. Send an existing archived report; do not generate a second untracked copy during delivery. | Delivery is consented, rate-limited and auditable; failed sends leave the archived report intact and can be retried safely. |

At the §4 estimates, M1–M6 represent **40–53 developer-days** before M0
baseline work, source acquisition/licensing, legal review, production data
provisioning and operational rollout. M3 can overlap M2 after M0; M4 and M5
can overlap other work only after their source/method and persistence/job-runner
gates are cleared. This is a serial-scope estimate, not a calendar commitment;
recalculate remaining effort from M0.1 rather than subtracting tasks based on
code presence alone.

#### Task-level execution sequence

Use these task IDs in implementation issues and review notes so a package can
be tracked without treating a whole work package as one change. A task may be
split further after the code and source baseline is confirmed. “Done” means its
listed output and evidence exist; it does not waive the package exit criteria
in §4 or the rollout gates in §6.5.

**M0 — Baseline and prerequisites**

| Task | Work and reviewable output | Dependency / exit check |
|---|---|---|
| M0.1 | Record branch, dirty files, current routes, source versions and existing tests for each affected surface. Mark pre-existing behavior separately from new work. | Start here; review has no source or database side effects. |
| M0.2 | Trace the current panel, dossier builder, OMI/SISTER valuation, solar calculator, saved-parcel persistence, auth, storage adapter and scheduled-job mechanism. Record reuse points and unsupported environments. | M0.1; architecture notes reviewed before adding parallel services. |
| M0.3 | Create a source-readiness register with owner, licence/reuse terms, coverage, vintage/update cadence, identifier and failure state for each proposed data source. | M0.2; any unresolved source stays unavailable and is excluded from data fixtures. |
| M0.4 | Record the approved 30-day archive, 90-day post-resolution alert, 30-day backup-expiry and PDF+JSON export contract. Identify the configured database/storage providers and verify their backup, versioning and restore behavior. | M0.2; policy is decided, but archive/alert launch waits for provider lifecycle evidence. |
| M0.5 | Establish deterministic Palermo and Ravenna fixtures containing only values that can be independently reproduced from approved sources. Keep transcript-only observations as review notes. | M0.3; fixture review is the M0 exit gate. |

**M1 — Trustworthy valuation**

| Task | Work and reviewable output | Dependency / exit check |
|---|---|---|
| M1.1 | Define the valuation input/state contract: area, area basis, property type, condition, provenance and explicit confirmation state. Keep market quotes distinct from a property estimate. | M0; Q2 defaults to record-only floor/lift adjustments. |
| M1.2 | Move deterministic estimate and rent/yield math behind pure tested functions; document units, conversions and sourced coefficients. Do not silently apply ×1.15 or accessory-space ratios. | M1.1; recorded-only inputs have no effect on totals. |
| M1.3 | Add explicit footprint suggestion and per-unit SISTER confirmation for category, quote and area basis; expose omitted or ambiguous units. | M1.1–M1.2; no automatic estimate reaches the header or parcel total. |
| M1.4 | Add annual rent/gross-yield output and rent series to history using confirmed area; label pre-tax and pre-cost assumptions. | M1.1–M1.2; tests cover missing periods and invalid/zero inputs. |
| M1.5 | Wire confirmed inputs and source/method notes into panel and document data; add Italian/English labels and regressions for existing OMI quote display. | M1.2–M1.4; quote-only state remains distinct from confirmed total. |

**M2 — Document catalogue and archive**

| Task | Work and reviewable output | Dependency / exit check |
|---|---|---|
| M2.1 | Inventory dossier block IDs and define the registry schema, required inputs, deterministic block selection and unavailable states for each initial type. | M0.2 and M1.1; existing identity dossier remains a compatibility type. |
| M2.2 | Add an additive schema and storage lifecycle for user-owned archive entries, immutable build metadata, snapshot figures, hash, renderer/template version, source dates and 30-day expiry. Add a PDF+JSON manifest export and retryable object purge. | M0.4; upgrade/recovery and scheduled purge are verified; backup expiry remains within 30 days after deletion. |
| M2.3 | Implement generation, list, download and delete operations with ownership enforced in queries and endpoints; make client retries idempotent. | M2.1–M2.2; two-user isolation and restart-persistence evidence. |
| M2.4 | Add catalogue/archive panel states, missing-input explanations and snapshot badges backed only by stored documents. | M2.3; no badge is inferred from a live value or an unarchived render. |
| M2.5 | Add one landing page per available type and deterministic sample PDFs from reviewed fixtures, with purpose, required inputs and limits in both locales. | M2.1 plus fixture/render readiness; legally or source-gated types remain clearly unavailable. |

**M3 — Context and territory**

| Task | Work and reviewable output | Dependency / exit check |
|---|---|---|
| M3.1 | Check WorldPop API release, reference year, reuse terms, supported geometry and returned uncertainty fields; check the WOPR country catalogue for an Italy population release and record the source contract. | M0.3; WOPR currently has no Italy population release, so use the documented Global2 100 m model and do not infer a parcel confidence interval. Recheck the catalogue only when the source release changes. |
| M3.2 | Add a cached parcel-polygon estimate with source vintage, model year, resolution and explicit uncertainty-unavailable state. | M3.1; empty, malformed geometry, rate limit and provider outage remain unavailable states, never zero. |
| M3.3 | Check census-section fields, Urban Atlas provisioned FUA list/import status and IRPEF bracket completeness; record per-source readiness in the coverage model. | M0.3; this inventory does not imply a source is complete. |
| M3.4 | Add education and household-size distributions where section-level values exist; otherwise retain municipal values with explicit scope. | M3.3; empty and unavailable cases are covered. |
| M3.5 | Add Urban Atlas 2021 as a separate land-cover source: import the official per-FUA vector packages into an indexed spatial store, then calculate class shares from area-weighted intersections in EPSG:3035. | M3.3; distinguish an unprovisioned source from a parcel with no mapped intersection. Claim “outside FUA” only after an authoritative boundary source proves it. |
| M3.6 | Implement an income estimate only if the brackets identify a defensible median; otherwise expose a bound or unavailable state with method and year. | M3.3; review F3's repeated value without assuming its cause. |
| M3.7 | Complete heritage source, licence, geometry-precision and parcel-relation review before importer/schema work; expose reviewed records only. | M0.3 and protection-constraints contract; otherwise keep the block unavailable. |

#### M3.5 delivery checklist — Urban Atlas 2021

The [CLMS product page](https://land.copernicus.eu/en/products/urban-atlas/urban-atlas-2021)
describes the 2021 vector release as coverage for selected Functional Urban
Areas, with per-FUA FlatGeobuf packages, 19 urban classes at a 0.25 ha minimum
mapping unit and 9 rural classes at a 1 ha minimum mapping unit. The product
is not a national land-cover layer. Use the vector packages for area shares;
the WMS is for viewing and cannot supply parcel-area intersections.

1. **Acquire only the approved Italy packages.** Select the desired Italian
   FUAs from the CLMS download/API or CDSE delivery and record the product
   release, package names, sizes and checksums. Keep CDSE credentials outside
   the repository and logs. A local package alone is not evidence that the
   source database has been provisioned.
2. **Prepare the source store.** Configure the `urban_atlas` source database
   using the existing source-database resolver, install PostGIS through the
   approved database procedure, and grant the importer role only the required
   create/insert/index rights. Do not silently create extensions or overwrite
   an existing import.
3. **Run the importer explicitly.** Use
   `python -m land_registry.urban_atlas <directory-of-Italian-FGB-files>`.
   The importer checks required CLMS fields, country code and EPSG:3035;
   creates a UUID-named staging table; imports only `country = IT`; builds a
   GiST geometry index; and swaps the completed table and provenance record in
   one transaction. Re-import requires `--replace`. Provenance records the
   product DOI, counts, timestamp and each package's SHA-256 and size.
4. **Serve bounded read-only summaries.** The parcel path validates polygon
   input and vertex count, transforms it to EPSG:3035, intersects the indexed
   source polygons, and groups by FUA and 2021 class. Return parcel area,
   mapped area, per-class area/share, coverage, method, vintage and attribution.
   Keep the source query read-only and time-bounded; an upstream/store error
   must not fail the other parcel sections.
5. **Keep availability states precise.** A missing table/provenance record is
   `source_not_provisioned`; a provisioned source with no intersecting mapped
   polygon is `no_mapped_intersection`. That second state does not prove the
   parcel is outside an FUA: only add an `outside_fua` state if a separately
   versioned, authoritative 2021 FUA boundary source is imported and queried.
   Never infer unmapped area to be a land-cover class or zero.
6. **Expose the card independently of CORINE.** Keep Urban Atlas nested in the
   Land cover card, but show its source, vintage, scope and explicit unavailable
   state even when CORINE is missing. Show class labels in their source
   language with that limitation disclosed, plus method, mapped coverage and
   the CLMS attribution when results are available. Artificial-surface class
   shares remain labelled as land-cover classes; do not describe them as a
   measured soil-sealing percentage without a dedicated validated method.
7. **Gate activation on evidence.** Before enabling it on a host, record the
   imported FUA/file/feature counts and checksums; inspect the source table,
   provenance row and valid spatial index; compare known parcel intersections
   against the source vector in EPSG:3035; verify no-intersection and outage
   states; then review the Italian and English card in a browser. Without that
   readback, keep the card explicitly unavailable.

**Current implementation snapshot:** the source catalog entry, importer,
read-only query contract and nested card renderer are wired. No CLMS packages
have been imported into the target source database, and no FUA boundary source
has been provisioned; the card therefore cannot claim national coverage or
distinguish a parcel outside a FUA from an unmapped gap inside one.

**M4 — Per-building rooftop PV**

| Task | Work and reviewable output | Dependency / exit check |
|---|---|---|
| M4.1 | Run a bounded method spike for clipped OSM footprints, usable roof area, capacity range, PVGIS inputs and local provider limits. Document assumptions and rejected data claims. The current implementation queries east (-90°), south (0°) and west (90°) scenarios per footprint and derives yield bounds across those results. | M0.3; orientation is not described as observed without roof evidence. |
| M4.2 | Implement footprint eligibility and a building-level screening range with source date, coverage and uncertainty. | M4.1; unsupported or ambiguous geometry returns unavailable. |
| M4.3 | Add PVGIS retrieval/cache keyed by coordinates, assumptions, model/version and parameters, including timeout, stale-cache and outage behavior. | M4.1; tests prove reuse and invalidation. |
| M4.4 | Reuse the shared solar economics calculator for per-building and combined 20-year cash flows, with dated assumptions for costs, tariffs, discounting and degradation. | M4.2–M4.3; municipal potential remains a separate measure. |
| M4.5 | Add the panel and document presentation with uncertainty and excluded factors; assess EPBD content separately against the legal gate. | M4.4; no legal obligation is inferred from the estimate. |

**M5 — Saved-parcel alerts**

| Task | Work and reviewable output | Dependency / exit check |
|---|---|---|
| M5.1 | Define per-user/per-parcel alert preferences, opt-in defaults, event identity and durable notification fields. | M0.2 and M0.4; no alert is enabled by merely saving a parcel. |
| M5.2 | Normalize FIRMS detections and DPC bulletin changes with source timestamps, freshness, coverage and severity. | M0.3; stale/partial feeds remain distinguishable from no events. |
| M5.3 | Implement an idempotent matcher and scheduled execution with bounded radius, progress/checkpointing and retry behavior. Permit owner resolution; auto-resolve only on fresh complete source coverage with no matching event; retain the event and notification for 90 days after resolution. | M5.1–M5.2; duplicate snapshots do not create duplicate events, partial/stale feeds do not auto-resolve events, and the cleanup job is verified. |
| M5.4 | Turn `/notifications` into an in-app page and add parcel/source/time links, panel opt-in prompt and last-alert shortlist summary. | M5.3; opt-out and cross-user access tests pass. |
| M5.5 | Add operational visibility for job age, source freshness and failures without logging unnecessary user inputs. | M5.3; Q4 email remains off by default. |

**M6 — Panel UX polish**

| Task | Work and reviewable output | Dependency / exit check |
|---|---|---|
| M6.1 | Add localized descriptions for anchor sections and “how computed” help tied to the shipped metric/source contracts. | Relevant M1/M3/M4 outputs are stable; help cannot promise unshipped behavior. |
| M6.2 | Add an OSM residential/other split only where tags and source coverage support it. | Existing OSM contract; unknown classifications remain visible. |
| M6.3 | Add show-all behavior and an explicit print action that reveals unavailable sections and loads off-screen lazy sections before opening the browser print dialog; preserve lazy loading during ordinary use and keep anchor/hash navigation. | Panel contract; keyboard, print preview and narrow-viewport checks. |
| M6.4 | Cover number/date/plural formatting, accessibility and Italian/English catalog parity. | M6.1–M6.3; regression checks pass in both locales. |

**M7 — Client email (decision-gated)**

| Task | Work and reviewable output | Dependency / exit check |
|---|---|---|
| M7.1 | Record provider, consent copy, recipient validation, rate limit, audit fields and retention decision. | Q4 and applicable product/privacy review; otherwise stop at in-app delivery. |
| M7.2 | Send an existing archived document and preserve the archive as the source of truth. | M2.3 and M7.1; no second untracked report is generated. |
| M7.3 | Add bounded retries and delivery-status reporting without tracking pixels or document-content logs. | M7.2; failed sends leave the archive intact. |

M1 precedes M2 because the document registry needs a stable valuation-input
contract. M3 can proceed in parallel with M2 once M0 is complete, except for
the heritage importer, which is source-gated. M4 follows the roof-method and
PVGIS spike; M5's matcher can be exercised only after the configured backup
expiry, restore procedure and cleanup job are verified. M6 is
deliberately last so help text describes shipped calculations rather than
provisional ones. M7 remains optional pending Q4.

### 6.3 Implementation slices and code ownership

Keep each increment reviewable as small changes that can be merged and rolled
back independently. Proposed new modules in §4 are additions, not existing
files. Use these ownership boundaries:

| Concern | Existing or proposed touchpoints | Implementation rule |
|---|---|---|
| Panel sections, anchors and lazy loading | `land_registry/static/parcel-panel.js`, `land_registry/static/parcel-panel-core.js`, `land_registry/templates/map_v2.html` | Keep pure section renderers and calculations DOM-free; register new sections through the existing section registry; preserve URL-hash anchor behavior. |
| Localized copy | `land_registry/translations/it/LC_MESSAGES/land_registry.po`, `land_registry/translations/en/LC_MESSAGES/land_registry.po`, `land_registry/static/i18n.js` | Add keys for both locales with each user-facing change; run the catalog contract/compile checks in the validation phase. |
| Reports | `land_registry/parcel_dossier.py`, `land_registry/routers/parcel_dossier.py`, `land_registry/documents/parcel_dossier.typ`, proposed `land_registry/documents/registry.py` and document API module | Reuse the current block model and renderer; keep templates presentational; maintain the existing dossier route as a compatibility alias. |
| Valuation and PV | `land_registry/static/parcel-panel-core.js`, `land_registry/routers/enrichment.py`, `land_registry/solar_economics.py` | Put deterministic formulas in tested pure/shared functions; keep source fetching, caching and persistence in server-side services; expose assumptions with each result. |
| Persistence and scheduled work | Existing database/storage adapters and saved-parcel API; proposed document and notification records | Use the configured schema and storage mechanisms discovered in M0; enforce user ownership in the data query and endpoint; make jobs restart-safe and idempotent. |
| Context and coverage | Existing enrichment routes, source catalog and coverage card; source-specific importer/read model only after M0 gates | Preserve source-specific coverage and spatial semantics; do not combine layers just because their geometries are similar. |

For schema changes, add a forward migration through the repository's active
mechanism, verify upgrade and rollback/recovery behavior, and avoid destructive
rewrites. If both PostgreSQL and SQLite are supported for a new user feature,
implement and test both adapters; otherwise document PostgreSQL as the explicit
requirement and make the unsupported mode fail clearly.

### 6.4 Validation plan

Validation is part of each increment, not a single final pass. Add focused
checks alongside the feature, then run the existing regression surfaces that
the change touches:

| Validation layer | Existing starting points | Required feature-specific evidence |
|---|---|---|
| Pure calculation and formatting | `tests/test_parcel_panel_js.py` (runs `tests/js/parcel_panel.test.js`), `tests/test_parcel_derived_metrics.py`, `tests/test_solar_economics.py` | Confirmed vs. unconfirmed valuation, category/surface ambiguity, missing quote data, coefficient notes, rent/yield bounds, PV uncertainty and locale formatting. |
| Report assembly and endpoints | `tests/test_parcel_dossier.py`, `tests/test_parcel_report.py`, `tests/test_parcel_report_frontend_contract.py` | Each document type, unavailable blocks, frozen build metadata, deterministic fixtures, idempotency, storage failures and route compatibility. |
| Ownership and persistence | `tests/test_saved_parcels.py` plus new archive/notification tests | Two-user isolation for list/read/download/delete; persistence after restart; retention/delete semantics; both configured storage backends, if both are supported. |
| Panel and catalog contracts | `tests/test_map_v2_contract.py`, `tests/test_parcel_block_inventory.py`, `tests/test_i18n_catalog.py`, `tests/test_parcel_socioeconomic_frontend_contract.py`, `tests/test_parcel_social_enrichment_contract.py` | Correct tab/section registration, metadata and unavailable states, Italian/English keys, badge semantics and backward-compatible anchors. |
| Browser and outage behavior | `tests/browser/test_parcel_panel_smoke.py`, `tests/browser/test_map_outage_smoke.py` | Palermo and Ravenna flows at desktop and narrow viewport; lazy sections; save/confirm/report actions; source outage and stale-data behavior. |
| Data and host readiness | `/api/v1/map/layers`, readiness/coverage endpoints, representative enrichment responses | Confirm source availability, geographic coverage, data vintage, geometry relation and real payload semantics on the target environment. Static catalog checks alone do not prove tile, popup or selected-parcel behavior. |

For every metric, assert the full contract: numeric value or explicit
unavailable state, unit, reference period, geographic scope, source, method,
and source/model version where one exists. Include empty, stale, partial,
ambiguous and upstream-timeout cases. Do not turn unavailable data into zero.
For authorization tests, use different users and prove denial at the endpoint
and storage-query boundary. Browser evidence must be recorded separately from
unit/API results; a passing test suite does not prove production source
coverage.

### 6.5 Rollout and completion criteria

1. Deploy additive schema/storage prerequisites before code that depends on
   them, using the repository's established deployment and backup procedure.
2. Keep the current dossier endpoint compatible. Expose a new catalogue entry
   only when its required inputs, source coverage, permissions and document
   renderer are ready; show a clear unavailable/blocked state otherwise.
3. Enable source-backed sections only after a target-environment readback
   confirms expected data freshness and coverage. Keep the municipal solar
   section usable if PVGIS is unavailable; keep all other panel sections usable
   if one provider or notification job fails. Keep the saved-parcel alert job
   and scheduler disabled until the configured 30-day backup expiry, restore
   procedure and cleanup job are operationally verified; opening this gate
   requires a reviewed manifest change.
4. Monitor document generation/download failures, archive storage growth,
   PVGIS latency/cache hit and stale rates, notification queue age, duplicate
   suppression and source freshness. Avoid logging report contents or user
   inputs that are not needed for diagnosis.
5. Close a package only when its focused tests, relevant regression tests,
   Italian/English catalog checks and browser/API evidence are recorded, and
   its remaining limitations are reflected in the coverage tab and report.

The feature set is complete when every accepted package has met its own exit
criteria, blocked packages remain explicitly deferred, and the final panel and
generated documents show consistent inputs, provenance, scope and unavailable
states. No release claim should imply national coverage or legal/valuation
certainty beyond the verified sources and methods.

### 6.6 Feature-branch progress snapshot (2026-12-05)

The gap matrix in §2 remains the comparison against the `463e477` baseline.
This snapshot records code present on `feature/zornade-parcel-popup-gaps`; it
does not convert local code into a release claim. Exit evidence in §6.4 and
target-host gates in §6.5 still apply.

| Package | Code present on the feature branch | Work still required before package exit |
|---|---|---|
| M0 — Baseline and prerequisites | Baseline commit and principal source contracts are recorded in this plan and the source catalog. Q7 was approved on 2026-12-05: archives 30 days, resolved alerts 90 days, backups at most 30 days after deletion, and PDF+JSON manifest export. | Verify the configured database/object-storage backup settings, deletion expiry and restore-replay procedure; review supported database/storage combinations; approve reproducible fixtures; verify source provisioning and coverage on the target host. |
| M1 — Trustworthy valuation | Manual estimates require confirmed surface, basis, type, zone and quote inputs; SISTER units are excluded until individually confirmed. The panel and dossier expose rent/yield and valuation assumptions. | Run the focused valuation and dossier regression checks, browser confirmation flow and Italian/English review. Record evidence that unconfirmed and ambiguous units cannot affect totals. |
| M2 — Document catalogue and archive | Seven types are registered; source/legal-gated types are visible but disabled. User-scoped list/download/delete routes, archive snapshots, document shortcuts and type guidance are wired. Thirty-day expiry, retryable object/canonical-row cleanup, and a ZIP export with a JSON manifest are implemented. Generation remains fail-closed until provider backup and restore behavior is verified; callers must provide an idempotency key. | Verify both-user isolation, expiry/purge behavior, object deletion, manifest contents, idempotency and quota behavior on configured storage. Sample previews stay unavailable until reviewed, reproducible parcel fixtures exist. |
| M3 — Context and territory | WorldPop polygon estimates reserve a shared database-backed budget of 50 requests/minute and 900/day, plus three 30-second leased request slots; they fail closed if the coordinator is unavailable. Census education and household distributions appear only when source counts exactly reconcile; income bounds appear only when integer brackets exactly reconcile to taxpayer totals, using the inverse-CDF 50th percentile. The Urban Atlas 2021 source catalog/import/query/card path is wired. Census distributions treat `share` as a ratio and legacy `pct` as percentage points. Urban Atlas returns explicit not-provisioned and no-mapped-intersection states; WOPR confidence remains unavailable and its current catalogue has no Italy population release. ICCD ArCo linked data is a candidate for a separate, non-exhaustive catalogue-context view; licence labels conflict across official pages and records may use address-geocoded points, so heritage display remains unavailable. | Provision and read back the approved FUA packages; verify counts, checksums, spatial results and browser copy. Add an outside-FUA state only with authoritative boundaries. Resolve the MiC catalogue licence, coverage and geometry-method contract before implementing or enabling heritage results. |
| M4 — Per-building rooftop PV | OSM footprint screening, PVGIS retrieval/cache, a shared database-backed token bucket refilling at 20 requests/second with burst five plus six 30-second leased slots, stale-cache fallback, per-building and combined outputs, and dossier inputs are wired with assumptions and unavailable states. A 12-second total request deadline stays below the lease duration. Yield bounds cover explicit east (-90°), south (0°) and west (90°) scenarios; the panel and dossier report these assumptions, tilt, losses and technology. The panel discloses stale PVGIS fallback data and its oldest retrieval timestamp when available. | Review model outputs on the Palermo/Ravenna fixtures, verify outage/cache behavior and target-source coverage. Keep the EPBD report type disabled until Italian legal review passes. |
| M5 — Saved-parcel alerts | Matching, source freshness, deduplication, explicit active/resolved state, owner resolution, complete-coverage-only automatic resolution, 90-day resolved-event cleanup, in-app notifications, and a superuser-only job-status endpoint are wired. The code gate still rejects new opt-ins and stops matching until provider backup/restore behavior is verified; existing users can opt out. The Cloud Run job remains disabled in the manifest. | Verify database backup expiry, restore replay, scheduled cleanup and target scheduler/database on the host. Review job freshness/failure visibility, opt-out behavior and duplicate suppression. Email remains deferred. |
| M6 — Panel polish | Localized section descriptions, keyboard-operable header metric help disclosures, overflow document menu, snapshot comparisons, number formatting, show-all behavior and a print action that loads all sections are wired. Rooftop assumptions and uncertainty copy is translated through the locale catalog; the dossier localizes scenario orientation labels. Print CSS reveals sections hidden by the unavailable-data grouping. The OSM footprint card discloses that residential/other classification is unavailable because the source importer drops use tags. | Complete keyboard, narrow-screen, print-preview and browser checks; confirm every help description matches the shipped calculations. |
| M7 — Client email | No sender integration is enabled. | Decide provider, consent wording, recipient validation, limits, audit fields and retention before implementation. |

At this snapshot, static checks passed for the changed Python modules, the two
parcel-panel JavaScript files, both translation catalogs and whitespace. The
focused suites, browser/API flows, production migrations, scheduler execution,
source readbacks and deployed behavior have not been verified. Do not mark a
package complete until the evidence in its right-hand column is recorded.

Document generation and saved-parcel matching remain disabled in the shared
code path until the configured database backup, object-store version expiry
and restore-replay procedure are verified. The policy decision is complete;
this is now an operational release gate. Expired archives are hidden
immediately and a bounded cleanup pass removes their objects and metadata.
Owners can resolve an alert manually; the matcher auto-resolves only from
fresh complete source coverage. The cleanup pass removes resolved records
after 90 days. The Cloud Run
provisioning hook still skips while `scheduler.enabled: false`; enable it only
after the target backup and restore lifecycle is read back and the cleanup job
is shown to execute. No scheduler environment override can bypass the code
gates.

## 7. Where land-registry should stay ahead

- **Scope and provenance on every section,** and a Data coverage tab. Zornade
  shows municipal figures as local (F2).
- **Section-level census with real age groups by sex** (F5).
- **No unconfirmed total valuation:** gate the current SISTER-linked total and
  header stat on explicit per-unit confirmation; keep €/m² OMI quotes labelled
  as market-reference data (F1).
- **Parcel-scale hazards and constraints:**
  - ISPRA polygons;
  - coastal change;
  - SITAP protection, with explicit unknown coverage;
  - DPC bulletin and FIRMS fires.
- **Market and cadastral records:** PVP auctions, SISTER units, Cadastral
  OpenData, cadastral query purchase.
- **Analysis tools:** adjacency analysis and the attribute table.
- **Disclosed formulas:** trend deltas state the formula and the compared
  periods.
