# Land Registry: design and quality audit in Chrome, 24 December 2026

Second audit of the day, done in a signed-in Chrome session on staging (`http://localhost:8011`).
It complements [UI_QUALITY_AUDIT_2026-12-24.md](UI_QUALITY_AUDIT_2026-12-24.md) (the "first audit"), whose IDs are cited here as "A1-H2", "A1-M5" and so on.

## 1. Summary

**The map page is not ready for users.** Two layout faults block basic controls even when the data service is healthy, and staging still has no map data.

| Severity | Count | Main points |
|---|---|---|
| High | 5 | Basemap picker cannot be seen; zoom-in and fullscreen are covered on laptop screens; no map data; notifications fail; saved parcels cannot be opened |
| Medium | 11 | Misleading errors, panels covering each other, mixed languages, dark mode gaps, incomplete privacy page |
| Low | 9 | Icon, format and consistency issues |

**Fix first:** C-H1 and C-H2. Both come from the same toolbar rule in `map-v2.css`.

**Update, same evening:** C-H1 and C-H2 are fixed in `map-v2.css` (not committed). The picker is no longer clipped, and the toolbar stops above the zoom controls. A browser test checks both at four window sizes. The toolbar now has six buttons (basemap, table, SISTER, location, purchases, "More"), which all fit at 1366×623; the other seven tools are in the "More" menu with text labels. "Show cursor coordinates" and "Toggle overview map" are now translated. The findings below describe the state before the fix.

**Confirmed fixed:** the Shortlist button (A1-H2) now opens the panel and lists the three saved parcels.

## 2. How this was tested

- **Session:** Chrome, signed in as the "Admin" account. Staging offers email sign-in only, so this was not a Google sign-in to the app itself.
- **Sizes (visible page area):** 2048×903, 1366×623 and 500×673. Chrome does not go narrower than 500 px; see the first audit for phone widths.
- **Languages and themes:** Italian throughout in light and dark; English on the map only.
- **Pages:** landing, map, embedded map, legacy map address, profile, all five settings sections, notifications, data catalogue, data sources, help, privacy, API docs, 404 and 500.
- **Checks:** screenshots, network responses, console messages, and scripts for contrast, overlap, target size, labels and page overflow. The scripts are simple checks, not a full accessibility audit.
- **Read-only:** staging uses the production database, so nothing was saved, bought, uploaded, exported or sent.

**The server had not been restarted.** The process started at 20:41, before that evening's Python fixes. The parcel details fix (A1-H3) and the S3 fix are therefore not covered here. JavaScript and CSS are read from disk, so those were current.

**Not tested:** the parcel panel (no parcel could be opened), layers with real data, street view, Google Maps link, geolocation, place search through OpenStreetMap, saving, purchases, PDF dossier, sign-in and registration pages, screen readers, other browsers.

## 3. High

### C-H1. The basemap picker opens but cannot be seen (new)

Clicking the basemap button highlights it, and nothing else appears. This happened at all three sizes; at 500 px a 44 px strip of the picker shows.

- **Cause:** `.map-utility-stack` has `overflow-y: auto` (`land_registry/static/map-v2.css:62`), which makes the browser clip sideways too. The picker sits to the left of the 44 px toolbar, so it is cut off. The page reports it as open (`aria-expanded="true"`).
- **Proof:** setting `overflow: visible` in the browser made it appear at once. See `ui-audit-chrome-2026-12-24/basemap-picker-clipped.jpg` and `basemap-picker-overflow-visible-test.jpg`.
- **Effect:** users cannot choose satellite or any other basemap from the map. Settings is the only other route.
- **Fix:** move the picker outside the scrolling toolbar. Changing the overflow alone brings back the overflow the rule was added for.

### C-H2. The toolbar covers zoom-in and fullscreen on laptop screens (new at desktop size)

At 1366×623, only 9% of the area of "Zoom in" and "Fullscreen" can be clicked. Zoom out is 83% free.

- The toolbar has 12 buttons but only 8 fit (409 of 605 px). The rest need scrolling inside a narrow strip.
- At 2048×903 the street view button still covers part of fullscreen (39×24 px).
- At 500 px the toolbar covers fullscreen, zoom in, zoom out and north, and the white map controls show behind it. This matches A1-H6.
- **Fix:** give the toolbar and the zoom controls separate space, and move rarely used tools (coordinates, overview map, SISTER, Google Maps) into a "More" menu.

### C-H3. Staging has no map data (still open, A1-H1)

`/ready` returns 503, search returns 503, and the hierarchy finder has no regions. 22 of the 39 checkboxes in the layers panel are disabled.

- `/api/v1/map/layers/health` reports `"available": true` at the top while the layers inside are unavailable. Monitoring that reads only the first field would miss the outage.
- The attribute table request returns **500**, not 503, so an expected outage looks like a crash.

### C-H4. Notifications always fail (still open, A1-H4)

"Notifiche" in the account menu leads to a 500 page. The first audit traced this to the missing `notifications` table. The page's second button is still invisible (A1-M1).

### C-H5. A saved parcel cannot be opened, and the reason given is wrong (new)

"Apri" on saved parcel `G273_012200.128` leaves the map unchanged and shows a message at the bottom left.

- The message says the parcel is not in the data and that Bolzano and Trento are not covered. This parcel is in neither province; the likely cause is the data outage.
- `land_registry/static/map-v2.js:4106` shows that text for every 404.
- The message is partly hidden by the coordinates box and the Shortlist panel.
- **Fix:** when the source is down, return 503 and say so. Mention Bolzano and Trento only for parcels there. Show the message inside the Shortlist card.

## 4. Medium

| ID | Finding | Fix |
|---|---|---|
| C-M1 | **Panels cover each other** (A1-M7). With the table open, the Shortlist button sits on its title at 1366 px and the outage banner covers its controls. SISTER opens over the table, and the table over the finder. | Allow one large panel at a time |
| C-M2 | **The outage banner covers the layers panel at 500 px**, next to its close button. It has no close button of its own, and a second message repeats it (A1-M10). | Dock one dismissible message under the header |
| C-M3 | **Escape is inconsistent.** It does not close the Shortlist. The table and SISTER respond only when focus is inside them, so Escape does nothing right after opening them from the toolbar (A1-M8). | Move focus into a panel when it opens; handle Escape in one place |
| C-M4 | **Close buttons scroll out of view** in the Shortlist and Layers panels. The Layers content is about 4,500 px tall in a 730 px panel. | Keep panel headers fixed; collapse layer groups |
| C-M5 | **English text on Italian pages** (A1-M5). See the list in section 6. | Add the strings; extend the translation test to templates and layer names |
| C-M6 | **The search error ignores its own translation.** "Search service unavailable; try again." is in the Italian catalogue, but `map-v2.js:4780` prints the text without `tr()`. It also stays after the box is cleared. "No result" and both "press Enter" hints have the same fault. | Wrap in `tr()`; clear the message with the text |
| C-M7 | **The profile page promises settings that do not exist:** "Language, notifications, 2FA, appearance, and privacy toggles". Settings has no notifications, 2FA or appearance section. The card repeats the "Impostazioni" button. It comes from the shared theme (`account/user_profile.html`). | Override or remove the card |
| C-M8 | **The privacy page is incomplete.** It does not mention API keys, saved map preferences or purchases, which the app supports. It says Clerk handles sign-in, but staging uses local email accounts. The settings privacy section also omits API keys and purchases. | Update the text and have the data controller review it |
| C-M9 | **Dark mode is uneven** (A1-M6). After choosing dark in the app, landing, privacy and 500 stay light. On the map, zoom controls, attribution and overview map stay white. | Use the shared theme setting everywhere; style the map controls |
| C-M10 | **The data catalogue error page has no layout** (A1-M11). Text touches the window edge and "Open the map" is in English. No stylesheet defines its class. | Use the standard page layout |
| C-M11 | **API keys never load** (A1-M12). The section shows a red error, "Le chiavi API richiedono l'archivio account PostgreSQL configurato", yet still offers "Crea chiave API". | Hide the form when the service is unavailable; use plain wording |

## 5. Low

| ID | Finding |
|---|---|
| C-L1 | **The theme icon means opposite things.** On the map, light mode shows a moon. On profile and settings, light mode shows a sun. |
| C-L2 | **Dark theme also changes the basemap** to Esri Dark, whose labels are in English ("Vatican City", "Naples"), without saying so. |
| C-L3 | **Dark contrast failures on the map:** the pressed "Livelli" button at 1.71:1 (measured under the pointer) and the red finder message at 4.02:1; 4.5:1 is required. No failures were found in light mode on landing, profile, settings or the map. |
| C-L4 | **Layer notes end with a stray separator:** "Non disponibile al momento ·". |
| C-L5 | **Cursor coordinates** show longitude first with no labels, while the page address uses latitude first. The box overlaps the Shortlist. |
| C-L6 | **Purchases are refreshed every 15 seconds** on every open map, two requests each time, even with no purchases and purchasing not configured (`cadastral-purchases.js:290`). |
| C-L7 | **Purchases dialog contradicts itself:** it says purchasing is not configured, then invites the user to select a parcel to request one. |
| C-L8 | **Formats and names:** ISO dates and "10,000" on Italian pages; every Shortlist card is titled "Particella"; the product is "Catasto" on landing and "Land Registry" elsewhere. |
| C-L9 | **Long or bare pages:** `/data-sources` is about 25,000 px tall at 500 px with no filter (A1-L8). The embedded map keeps the full site header, so it does not suit embedding. |

Also, `CLAUDE.md` still describes `/map-legacy` as a working upload page. It now redirects to `/map`.

## 6. Untranslated text seen in Italian

| Where | Text |
|---|---|
| Map toolbar | Show cursor coordinates; Toggle overview map; Skip to main content; User menu for Admin |
| Map guide | About this app |
| Basemap picker | Choose a basemap provider and style. Esri Light and Dark follow the page theme. |
| Layers | Flood hazard areas; Landslide hazard areas; Seismic classification; Solar potential by municipality; the coverage notes for ANNCSU, CORINE and MEF income |
| Attribute table | Rows; Filter rows; Clear field filter; Select matches; Attribute table unavailable; database column names |
| Adjacency | Adjacency method; Intersects; Analyze selection; Selected features; Adjacent features |
| Drawings | Drawings; the introduction; Edit, Delete, Export, Import, Save, Load and Clear buttons |
| Embedded map | Toggle cadastral sheets and parcels as separate map layers; Layers; Cadastral sheets; Parcels |
| Profile and settings | Parcel G273_…; App Preferences & Security and its text; Go to Settings; Your keys; Support |
| Data sources | Attribution and reuse notes |

## 7. What works well

- **Speed:** on this local server the map page showed its first content in about 0.4 s. The slowest call was layer health at 1.4 s.
- **Console:** no JavaScript errors or warnings were seen in the two reads taken (main map and legacy address).
- **Layout:** no sideways scrolling at 500 px on profile, settings, data sources or API docs.
- **Keyboard:** controls follow a logical order, start with a skip link and show a visible focus ring where checked.
- **Settings:** clear sections, plain explanations and direct links to each section.
- **Resilience:** the basemap, Shortlist and account pages keep working during the data outage.

## 8. Suggested order of work

1. **Toolbar:** C-H1 and C-H2 together. Add a browser test that opens the picker and checks that it and the zoom buttons can be clicked at 1366×623.
2. **Restart staging**, then check parcel details and the Shortlist "Apri" action again.
3. **Environment:** C-H3, C-H4 and C-M11 (map source, missing tables, account store).
4. **Error handling:** C-H5, C-M2, C-M6 and the health response in C-H3.
5. **Panels:** C-M1, C-M3, C-M4.
6. **Text and theme:** C-M5, C-M7 to C-M10, then the low items.
7. **Repeat the untested parts** of section 2 once staging has data.
