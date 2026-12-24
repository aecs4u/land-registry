# Land Registry: design and quality audit

**Date:** 2026-12-24 · **Target:** `scripts/start.sh --env staging` on `http://localhost:8011` · **Commit:** `a7f32e7` plus uncommitted work
**Previous audit:** [UI_QUALITY_AUDIT_2026-11-19.md](UI_QUALITY_AUDIT_2026-11-19.md) · **Screenshots:** [`ui-audit-2026-12-24/`](ui-audit-2026-12-24/)
**Supplemental Chrome audit:** [UI_QUALITY_AUDIT_CHROME_2026-12-24.md](UI_QUALITY_AUDIT_CHROME_2026-12-24.md), completed later the same day in a signed-in session.

> **Status update, 2026-12-24:** The later Chrome audit confirmed that the Shortlist opens and shows saved parcels (H2 is fixed). It also found two related toolbar layout faults, C-H1 and C-H2, now fixed in the uncommitted `map-v2.css` changes: the basemap picker is visible and the toolbar stops above the zoom controls. A browser test checks those controls at four window sizes. At 1366×623 the toolbar still needs scrolling and shows only about six of its twelve buttons; a “More” menu remains a follow-up. Other primary-audit findings remain open unless noted in the supplemental audit.

## 1. Summary

Staging is not usable for its main purpose. It has no cadastral data, the Shortlist cannot be opened, and parcel details, notifications and documents return HTTP 500. Two of these are small code bugs that would affect any environment. The public pages are in good shape.

| Severity | Count | Headlines |
|---|---|---|
| High | 6 | No map data on staging; Shortlist dead; parcel details 500; notifications and documents 500; mobile parcel panel; mobile controls overlap |
| Medium | 13 | Invisible button on the error page; unreadable dark sign-in text; untranslated registration; overlapping panels; no Google sign-in |
| Low | 11 | Misaligned 404 button, stale hints, small targets, page weight |

**Fix first**

1. **H2:** move one function so the Shortlist opens again.
2. **H3:** restore the missing `_external_postgres_dsn` helper.
3. **H4:** create the shared tables that `aecs4u-domain` owns in the staging/production database.
4. **H1:** connect staging to a map data source.
5. **M1, M2:** two contrast fixes in CSS.

## 2. How this was tested

Staging uses the **production** `DATABASE_URL`, so nothing was submitted, saved, uploaded or bought there. Two environments were used, and each finding names its evidence:

| Tag | Environment | Used for |
|---|---|---|
| **[S]** | Staging on port 8011. Playwright for public pages; Chrome with the owner's signed-in session for private ones | Public pages, map without data, API status |
| **[L]** | Same code on port 8021, development profile, throwaway local database, test user, local cadastral data. Since removed | Private pages, parcel journey, saving a parcel, dossier PDF |

- **Coverage:** 16 public or private pages plus `/map`, at 1440×900, 768×1024 and 375×812, in light, dark (desktop) and Italian (mobile). A scripted map journey ran on desktop and mobile: search, hierarchy finder, parcel panel, documents, layers, shortlist, table, SISTER batch, purchases.
- **Accessibility:** axe-core 4.10.2 on each page, plus checks for overlap, target size, focus and overflow. This is not a full WCAG audit; no screen reader was used.

**Not tested**

- Google/Clerk sign-in, registration submit, password reset, purchases, SISTER exports, file import, and drawing and adjacency tools.
- Most enrichment sections. Local OMI, census, demographic and municipality sources also returned 503, so these panels were only seen in their error state.
- `/cadastral-data` with data, and `/cadastral-data` and `/docs` at some sizes, because the browser closed during that run.
- Performance under load. Timings are single runs on one machine.

Image files are ignored by Git (`*.png`), so the screenshots exist only in this working copy.

## 3. High

### H1. Staging has no cadastral or map data [S]

| Request | Result |
|---|---|
| `/ready` | 503, `canonical_map: degraded`, `cadastral-parcels` unavailable |
| `/api/v1/map/search?q=Roma` and `?q=H501` | 503 |
| `/api/v1/map/cadastral/regions` | **200 with an empty list** |
| `/api/v1/sales/map-points` | 503; it calls `http://127.0.0.1:8016`, where nothing is listening |
| `/cadastral-data` | 503 |

The layers panel shows its overlays as "Not available right now". The same condition was reported on 2026-11-19.

**Fix:** configure staging's map sources. Also return 503 from the hierarchy endpoints when the source is missing: today the finder says "No cadastral area available", which reads as a fact about the data instead of an outage.

### H2. The Shortlist button did nothing [S] [L] — fixed 2026-12-24

Every click throws `ReferenceError: setBasemapPickerOpen is not defined`, and the panel stays hidden. Saving a parcel works, but the user cannot open the list on the map.

**Cause:** `setShortlistOpen()` at `land_registry/static/map-v2.js:8104` calls `setBasemapPickerOpen`, a `const` declared inside another function at line 8447.
**Fix:** move the helper to module scope. Add a browser test that opens the Shortlist and fails on any page error.
**Screenshot:** `flow-shortlist2-desktop.png`

**Later verification:** the signed-in Chrome audit opened the Shortlist and showed three saved parcels. See the supplemental audit for the remaining map-control layout findings and current toolbar fix status.

### H3. Parcel details return 500 for every parcel tried [S] [L]

`GET /api/v1/enrichment/parcel/details/A062_000500.100` returns 500 in both environments. The local log shows `NameError: name '_external_postgres_dsn' is not defined`.

**Cause:** `land_registry/stats_service.py` uses the helper in seven places (lines 4867, 5339, 5571, 5944, 5969, 9298, 9303) but no longer defines it. Commit `9e9075b` last changed the definition, so it was probably removed there. The same gap affects the OpenData, PVP and SISTER sources.
**Fix:** restore or replace the helper. A linter rule for undefined names (ruff `F821`) would catch this.

### H4. Notifications and documents return 500 because tables are missing [S] [L]

- `/notifications` shows the generic error page. The local log reports that relation `notifications` does not exist.
- `/api/v1/documents` returns 500. The local log reports that relation `parcel_document_archives` does not exist.
- **The parcel panel hides the failure:** it shows "Documents 0", so an outage looks like an empty list.

**Cause:** `aecs4u-domain` owns `canonical_documents` and `notifications`, and neither has been provisioned. The log supplied from the staging start shows the same missing `canonical_documents`. The uncommitted change in `database.py` lets the other tables be created, but does not add these.
**Fix:** add a versioned migration in `aecs4u-domain` and apply it. Until then, return 503 and show "Documents unavailable" rather than 0.

### H5. The mobile parcel panel is hard to use [L]

At 375 px:

- The action buttons cover the "Selected parcel" label and part of the title.
- The panel opens over the upper map and hides the selected parcel, leaving unrelated parcels visible below.
- The fixed footer (purchase, save, alerts, four links) takes about half the panel, so the content area is only a few lines tall.

**Fix:** anchor the panel to the bottom, put the actions on their own row, keep one primary action in the footer, and pan the map so the parcel stays visible.
**Screenshots:** `flow-parcel-mobile.png`, `flow-documents-mobile.png`

### H6. Mobile map controls sit on top of each other [L]

The right-hand toolbar covers the map's own controls: coordinates over fullscreen (44×40 px), overview over zoom in (44×43), Google Maps over zoom out (44×36), and Street View over reset north (44×29). Taps can reach the wrong control.

**Fix:** keep three or four tools visible and move the rest into a "More" menu.
**Screenshot:** `flow-map-mobile.png`

## 4. Medium

| ID | Finding | Evidence | Fix |
|---|---|---|---|
| M1 | **The second button on the 500 page is invisible.** White on near-white, contrast 1.03:1. The page reuses the landing hero's button style without its blue background. | [S] [L] `notifications-desktop.png` | Give `.btn-secondary` a style for light backgrounds |
| M2 | **"Don't have an account? Create account" is unreadable in dark mode.** Contrast 1.90:1 and 2.04:1; 4.5:1 is required. axe missed it because of the gradient. | [S] `login-dark.png` | Use dark-theme text colours in the sign-in card |
| M3 | **No Google or Clerk sign-in on staging.** Only email and password are offered, although Clerk keys exist in the workspace staging file. Cause not confirmed; `environments/staging.env` sets `AUTH_MODE=auto` while the shared default is `clerk_and_local`. The security policy also allows only Clerk's development hosts, which may block a live Clerk domain. There is no "Forgot password" link. | [S] `login-desktop.png` | Set the mode explicitly, check the policy, add a reset path |
| M4 | **The registration form is entirely in English on the Italian site,** including labels, hints and buttons. | [S] `register-it-mobile.png` | Add the strings to the Italian catalogue |
| M5 | **Untranslated text on the Italian map and account pages.** Examples: "About this app", "Show cursor coordinates", "Toggle overview map", "Selected features", "Adjacent features", "Urban contour", "Starts with", "Edit selected", partial-coverage notes, "Personalization", "Work preferences", "App Preferences & Security". "Search service unavailable; try again." *has* a translation, but `map-v2.js:4780` does not use it. | [S] [L] | Add entries; wrap the search messages in `tr()` |
| M6 | **Dark mode is inconsistent.** Landing, sign-out, 404, 500 and document pages stay light when the system is dark, while sign-in, account, map and legal pages turn dark. | [S] [L] `landing-dark.png`, `logout-dark.png` | Apply one theme rule to every page |
| M7 | **Desktop panels cover each other.** The attribute table opens over the finder, and the Shortlist button sits on the table's layer selector. SISTER batch opens over the table. Street View covers most of the fullscreen button (39×27 px). | [S] [L] `flow-table-desktop.png`, `flow-sister-desktop.png` | Allow one large panel at a time; reserve space for map controls |
| M8 | **Escape does not close the attribute table or SISTER batch,** though it closes Layers. | [L] | Handle Escape the same way in all panels |
| M9 | **The attribute table is not ready for end users.** Only one or two rows are visible at 1440×900, headers are database names (`canonical_reference`, `is_auction_sale`), and areas show 13 significant digits. | [L] `flow-table-desktop.png` | Collapse the filters, label the columns, format numbers |
| M10 | **Outage messages are noisy.** A banner covers the centre of the map while a second message repeats it below. "Regions" stays ticked and keeps its opacity slider although it is unavailable. | [S] | One message, docked to an edge; untick unavailable layers |
| M11 | **The "data unavailable" page has no layout.** Text touches the screen edge, there is no header, and "Open the map" is in English on the Italian page. | [L] `cadastraldata-it-mobile.png` | Use the shared page layout |
| M12 | **Settings always triggers a 503** from `/api/v1/user/api-keys`. The settings menu also has one critical axe error (`aria-required-children`). | [S] API, [L] page | Hide the section when unavailable; correct the menu roles |
| M13 | **Staging listens on every network interface** (`0.0.0.0`) by default while connected to the production database. | [S] `scripts/start.sh` | Default to `127.0.0.1`; give staging its own database |

## 5. Low

| ID | Finding |
|---|---|
| L1 | The 404 page's button is left of centre because `.container p` has a maximum width. The page has no header or language switch. |
| L2 | The finder still says "Enter a parcel number." after a number has been typed. |
| L3 | Three different brand marks: a house and gavel on sign-in, a grid icon on landing and sign-out, and none on the map. The sign-in logo has a white box in dark mode. |
| L4 | The registration title repeats itself: "Create account · Land Registry \| Land Registry". Sign-in and registration use only "Land Registry" as their description. |
| L5 | Undersized targets: the registration terms checkbox is 16×16 px and its links are 19 px high. |
| L6 | The parcel panel cuts the reference to "A062_0005…" on desktop, and several summary tiles show only "—" with no reason. |
| L7 | `/docs` overflows by about 115 px on mobile. axe reports 271 low-contrast items, mostly Swagger's own styles. |
| L8 | `/data-sources` is about 15,000 px tall on desktop and 28,000 px on mobile, with no index or filter. Some source text stays in English on the Italian page. |
| L9 | Page weight: `/map` HTML is 258 KB (72 KB compressed) and `map-v2.js` is 480 KB uncompressed in a single 9,100-line file. |
| L10 | Failed region tiles are requested again after each map move: about 150 failed requests in a 33-second session. When idle, the retry limit works. |
| L11 | In the dossier PDF, the map label overlaps parcel lines on page 3, and "Rilascio dati" prints an internal table name (`lazio__particelle`). |

Minor axe results: heading order on Profile and Settings; repeated logo text on sign-in and registration.

## 6. What works well

- **Public pages:** no horizontal overflow on any of the ten pages at any tested size, and no script errors. axe reported only the repeated logo text.
- **Hierarchy finder [L]:** region to parcel worked on desktop and mobile. The slowest step, provinces, took about 2.3 seconds.
- **Dossier PDF [L]:** a six-page document in 1.8 seconds, with clear limits and a readable layout on the three pages viewed.
- **Map accessibility:** no axe violations on the base map or parcel panel; one contrast issue on the mobile Shortlist button (3.48:1). Some items needed manual review.
- **Security basics:** strict headers, script nonces, private pages redirect to sign-in, and non-public pages are marked `noindex`.
- **Landing page speed:** about 0.2–0.3 seconds on repeat checks. Early runs took up to 21 seconds and did not recur; the page waits for an icon stylesheet from an external CDN, so hosting it locally would remove that risk.

## 7. Change since 2026-11-19

| Earlier finding | Now |
|---|---|
| H1 `/data-sources` clipped on small screens | **Fixed** |
| H2 no map data | **Still open** (H1) |
| H3, H4 legacy map errors and sign-in state | **Closed:** `/map-legacy` now leads to the main map |
| M1 overlapping panels | **Partly fixed:** Shortlist no longer opens by default, but see H2, H6 and M7 |
| M3 mixed languages | **Partly fixed** (M4, M5) |
| M6 unstyled sign-out page | **Fixed** |
| M7 "Needs configuration" wording | **Fixed** |
| M8 sign-in layout and contrast | **Fixed in light mode;** dark mode still fails (M2) |
| L1 inconsistent titles, L3 no manifest | **Fixed,** except the registration title (L4) |

## 8. Suggested order of work

1. **Code fixes:** H2, H3, M1, M2, M8, L1, L2. Add undefined-name linting and a browser test that fails on page errors.
2. **Environment:** H1, H4, M3, M13.
3. **Translation and theme:** M4, M5, M6, M11.
4. **Map layout:** H5, H6, M7, M9, M10.
5. **Re-test** the enrichment sections and the untested items in section 2 once staging has data.

## 9. Later same-day Chrome findings

The supplemental [Chrome audit](UI_QUALITY_AUDIT_CHROME_2026-12-24.md) adds findings from a signed-in session at 2048×903, 1366×623 and 500×673. It confirms the Shortlist fix and records toolbar fixes made after that session. The major additional findings are:

- **C-H1 and C-H2:** the basemap picker was clipped and the toolbar obscured zoom/fullscreen controls. Both are fixed in the current uncommitted CSS and covered by a browser test; the toolbar still needs a “More” menu on short windows.
- **C-H3 to C-H5:** map data remains unavailable, notifications still fail, and opening a saved parcel reports a misleading not-found/coverage message during the outage.
- **C-M1 to C-M11:** further panel overlap, Escape handling, translation, theme, profile/privacy copy and API-key availability issues are detailed in the supplemental audit.

The Chrome session used the production database in read-only fashion and did not verify Python fixes made after its server process started. Its limitations and the full evidence are documented in the supplemental report.
