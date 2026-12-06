'use strict';
// Unit tests for the parcel panel's pure logic and DOM-free section renderers.
// Run with: node --test tests/js   (pytest runs this via test_parcel_panel_js.py)
const test = require('node:test');
const assert = require('node:assert/strict');
const path = require('node:path');

const STATIC = path.join(__dirname, '..', '..', 'land_registry', 'static');
const Core = require(path.join(STATIC, 'parcel-panel-core.js'));
const Panel = require(path.join(STATIC, 'parcel-panel.js'));

const tr = (key, values) => Core.translate((k) => k, key, values);

function makeCtx(overrides = {}) {
  const props = overrides.props || {
    municipality_code: 'H501', municipality_name: 'ROMA', province: 'RM', region: 'LAZIO',
    sheet_number: '486', parcel_number: 'D', national_cadastral_reference: 'H501A048600.D', area_sqm: 5545.17,
    centroid_lat: 41.8986, centroid_lng: 12.4769,
  };
  return {
    tr, props, feature: { properties: props, geometry: { type: 'Point', coordinates: [12.4769, 41.8986] } },
    reference: 'H501A048600.D', cadastralCode: 'H501', centroid: { lat: 41.8986, lng: 12.4769 },
    block: () => null, isCurrent: () => true, setStat: () => {},
    municipality: async () => ({ name: 'Roma', province: 'Roma', istat_code: '058091' }),
    zoneMatch: async () => null,
    sisterParcelRecords: async () => ({ ok: false, status: 404, data: null }),
    fetchJson: async () => ({ ok: true, status: 200, data: {} }),
    ...overrides,
  };
}
const section = (id) => Panel.sections.find((item) => item.id === id);

test('coverage items are grouped by availability while retaining every block row', () => {
  const blocks = Object.fromEntries(Panel.coverageBlocks.map(([name], index) => [
    name,
    { available: index % 2 === 0 },
  ]));
  const result = section('coverage').render({ blocks }, makeCtx());
  assert.equal((result.body.match(/class="parcel-coverage-group"/g) || []).length, 2);
  assert.equal((result.body.match(/<dt>/g) || []).length, Panel.coverageBlocks.length);
  const expectedAvailable = Math.ceil(Panel.coverageBlocks.length / 2);
  const expectedUnavailable = Math.floor(Panel.coverageBlocks.length / 2);
  assert.match(result.body, new RegExp(`class="parcel-coverage-group-count">${expectedAvailable}<`));
  assert.match(result.body, new RegExp(`class="parcel-coverage-group-count">${expectedUnavailable}<`));
});

// ---- Core ------------------------------------------------------------------

test('formatters use Italian number formatting and tolerate missing values', () => {
  // Italian CLDR does not group four-digit numbers; it groups from five digits.
  assert.equal(Core.formatNumber(1234.56, 1), '1234,6');
  assert.equal(Core.formatNumber(12345.67, 1), '12.345,7');
  assert.equal(Core.formatNumber(null), '—');
  assert.equal(Core.formatNumber('abc'), '—');
  assert.equal(Core.formatRatio(0.1234), '12,3%');
  assert.equal(Core.formatRatio(undefined), '—');
  assert.match(Core.formatCurrency(684000), /684\.000/);
  assert.equal(Core.formatArea(3764.85), '3764,9 m²');
  assert.equal(Core.formatConfidence(0.8), '80%');
  assert.equal(Core.formatConfidence(''), '');
});

test('escapeHtml neutralises markup and quotes', () => {
  assert.equal(Core.escapeHtml('<img src=x onerror="a">\''), '&lt;img src=x onerror=&quot;a&quot;&gt;&#39;');
});

test('cadastral identity helpers', () => {
  assert.equal(Core.cadastralCodeOf({ municipality_code: 'h501' }, null), 'H501');
  assert.equal(Core.cadastralCodeOf({}, 'c773_0020.846'), 'C773');
  assert.equal(Core.cadastralCodeOf({}, ''), null);
  assert.deepEqual(Core.referenceParts({ sheet_number: '486', parcel_number: 'D' }, 'H501A048600.D'),
    { municipality: 'H501', sheet: '486', parcel: 'D' });
  // Tile features name the fields sheet/parcel and carry references without an underscore.
  assert.deepEqual(Core.referenceParts({ sheet: '486', parcel: 'D' }, 'H501A048600.D'), { municipality: 'H501', sheet: '486', parcel: 'D' });
  assert.equal(Core.referenceParts({}, 'H501A048600.D').sheet, '');
  assert.deepEqual(Core.referenceParts({}, 'C773_0020.846/2'), { municipality: 'C773', sheet: '0020', parcel: '846/2' });
  assert.deepEqual(Core.parcelAreaSqm({ computed_area_sqm: 120 }), { value: 120, computed: true });
  assert.deepEqual(Core.parcelAreaSqm({ area_sqm: 50 }), { value: 50, computed: false });
  assert.deepEqual(Core.parcelAreaSqm({ area_ha: 2 }), { value: 20000, computed: false });
  assert.equal(Core.parcelAreaSqm({ area_sqm: 0 }), null);
  assert.deepEqual(Core.centroidOf({ centroid_lat: 1, centroid_lng: 2 }, null), { lat: 1, lng: 2 });
  assert.deepEqual(Core.centroidOf({}, { type: 'Polygon', coordinates: [[[10, 40], [12, 40], [12, 42], [10, 42], [10, 40]]] }), { lat: 41, lng: 11 });
  assert.equal(Core.centroidOf({}, null), null);
});

test('validOmiQuotes drops invalid intervals and puts the detected zone first', () => {
  const quotes = [
    { zona: 'C1', prezzo_min: 3000, prezzo_max: 4000 },
    { zona: 'B31', prezzo_min: 7400, prezzo_max: 9700 },
    { zona: 'B31', prezzo_min: 9000, prezzo_max: 8000 },
    { zona: 'X', prezzo_min: null, prezzo_max: 10 },
  ];
  const result = Core.validOmiQuotes({ quotes }, { matched: true, zone: 'b31' });
  assert.deepEqual(result.map((quote) => quote.zona), ['B31', 'C1']);
  assert.equal(Core.validOmiQuotes({ quotes }, null).length, 2);
  assert.deepEqual(Core.validOmiQuotes(null, null), []);
});

test('estimateOmiRange multiplies surface by the quote bounds and rejects bad input', () => {
  const quote = { prezzo_min: 7400, prezzo_max: 9700 };
  assert.deepEqual(Core.estimateOmiRange(quote, 80), { min: 592000, max: 776000 });
  assert.equal(Core.estimateOmiRange(quote, 0), null);
  assert.equal(Core.estimateOmiRange(quote, ''), null);
  assert.equal(Core.estimateOmiRange({ prezzo_min: 9, prezzo_max: 5 }, 10), null);
  assert.equal(Core.estimateOmiRange(null, 10), null);
});

test('defaultEstimateArea never prefills land area as the commercial surface', () => {
  assert.deepEqual(Core.defaultEstimateArea(1283.1), { value: '', hasParcelArea: true });
  assert.deepEqual(Core.defaultEstimateArea(50000), { value: '', hasParcelArea: true });
  assert.deepEqual(Core.defaultEstimateArea(null), { value: '', hasParcelArea: false });
  assert.deepEqual(Core.defaultEstimateArea(0), { value: '', hasParcelArea: false });
});

test('OMI quote labels translate condition codes and the placeholder type', () => {
  assert.equal(Core.omiConditionLabel('P', tr), 'Prevalent condition');
  assert.equal(Core.omiConditionLabel('n', tr), 'Normal');
  assert.equal(Core.omiConditionLabel('NORMALE', tr), 'NORMALE');
  assert.equal(Core.omiConditionLabel(null, tr), '');
  assert.equal(Core.omiTypologyLabel({ tipologia: '0', cod_tipologia: '0' }, tr), 'Type not specified');
  assert.equal(Core.omiTypologyLabel({ cod_tipologia: '21' }, tr), '21');
  assert.equal(
    Core.omiQuoteLabel({ zona: 'E5', tipologia: 'Villas and small villas', stato_conservazione: 'P', anno: 2025, semestre: 2 }, tr),
    'E5 · Villas and small villas · Prevalent condition · 2025 S2',
  );
  assert.equal(Core.omiQuoteLabel({ zona: 'R1', tipologia: '0', stato_conservazione: 'P' }, tr), 'R1 · Type not specified · Prevalent condition');
  assert.equal(Core.omiQuotesLackPeriod([{ zona: 'A' }, { zona: 'B', anno: null }]), true);
  assert.equal(Core.omiQuotesLackPeriod([{ zona: 'A', anno: 2025, semestre: 2 }]), false);
  assert.equal(Core.omiQuotesLackPeriod([]), false);
});

test('quoteBenchmark is the median of midpoints with the latest year', () => {
  const benchmark = Core.quoteBenchmark([
    { prezzo_min: 1000, prezzo_max: 2000, anno: 2024 },
    { prezzo_min: 3000, prezzo_max: 4000, anno: 2025 },
    { prezzo_min: 5000, prezzo_max: 6000, anno: 2025 },
  ]);
  assert.equal(benchmark.value, 3500);
  assert.equal(benchmark.year, 2025);
  assert.equal(Core.quoteBenchmark([]), null);
});

test('omiHistorySeries filters by state, keeps the last N and reports the change', () => {
  const history = [];
  for (let i = 0; i < 30; i += 1) history.push({ anno: 2015 + Math.floor(i / 2), semestre: (i % 2) + 1, prezzo_min: 1000 + i * 10, prezzo_max: 2000 + i * 10, stato_conservazione: 'NORMALE' });
  history.push({ anno: 2030, semestre: 1, prezzo_min: 1, prezzo_max: 2, stato_conservazione: 'SCADENTE' });
  history.push({ anno: 2031, semestre: 1, prezzo_min: 'x', prezzo_max: 2, stato_conservazione: 'NORMALE' });
  const series = Core.omiHistorySeries(history, { stato_conservazione: 'NORMALE' }, 24);
  assert.equal(series.points.length, 24);
  assert.equal(series.last.label, '2029 S2');
  assert.ok(series.change > 0);
  assert.deepEqual(Core.omiHistorySeries([], null).points, []);
});

test('historyChartSvg draws a band and line, and is empty without points', () => {
  const series = Core.omiHistorySeries([
    { anno: 2024, semestre: 1, prezzo_min: 100, prezzo_max: 200 },
    { anno: 2024, semestre: 2, prezzo_min: 110, prezzo_max: 230 },
  ], null);
  const svg = Core.historyChartSvg(series, 'Trend "x"');
  assert.match(svg, /<polygon class="parcel-chart-band"/);
  assert.match(svg, /<polyline class="parcel-chart-line"/);
  assert.match(svg, /aria-label="Trend &quot;x&quot;"/);
  assert.equal(Core.historyChartSvg({ points: [] }), '');
  // A single point must not divide by zero.
  assert.doesNotMatch(Core.historyChartSvg(Core.omiHistorySeries([{ anno: 2024, semestre: 1, prezzo_min: 5, prezzo_max: 5 }], null)), /NaN/);
});

test('risk, bulletin and indicator helpers', () => {
  assert.equal(Core.riskLevel(5), 'high');
  assert.equal(Core.riskLevel(1), 'medium');
  assert.equal(Core.riskLevel(0.2), 'low');
  assert.equal(Core.riskLevel(null), 'unknown');
  assert.equal(Core.riskLevel('n/a'), 'unknown');
  assert.equal(Core.seismicLabel(1, tr), 'Zone 1 (high seismicity)');
  assert.equal(Core.seismicLabel(3, tr), 'Zone 3');
  assert.equal(Core.bulletinSeverity('Allerta ROSSA'), 'red');
  assert.equal(Core.bulletinSeverity('arancione'), 'orange');
  assert.equal(Core.bulletinSeverity('Gialla'), 'yellow');
  assert.equal(Core.bulletinSeverity('nessuna'), 'none');
  const bulletin = { today_zones: { objects: { a: { geometries: [{ properties: { Comuni: ["Sant'Egidio alla Vibrata", 'Forlì'], 'Nome zona': 'Z1' } }] } } } };
  assert.equal(Core.findBulletinZone(bulletin, 'forli')['Nome zona'], 'Z1');
  assert.equal(Core.findBulletinZone(bulletin, 'Roma'), null);
  assert.equal(Core.findBulletinZone(null, 'Roma'), null);
  assert.equal(Core.indicatorLabel('life_expectancy-at-birth'), 'Life Expectancy At Birth');
});

test('census summary derives density and keeps the supplied ratios', () => {
  const feature = { properties: { sez21_id: 'S1', p1: 200, pf1: 80, a8: 90, e3: 12, area_sqm: 500000, ratios: { vacancy_rate: 0.1 } } };
  const summary = Core.censusSummary(feature, null, { value: 196 });
  assert.equal(summary.density, 400);
  assert.equal(summary.households, 80);
  assert.equal(summary.ratios.vacancy_rate, 0.1);
  assert.equal(summary.benchmark.value, 196);
  assert.equal(Core.censusSummary(null, null), null);
});

test('census demographics require complete ISTAT 2021 sex and age fields', () => {
  const properties = { p1: 101, p2: 49, p3: 52 };
  for (let key = 14; key <= 29; key += 1) properties[`p${key}`] = key - 13;
  for (let key = 30; key <= 45; key += 1) properties[`p${key}`] = key - 29;
  for (let key = 67; key <= 82; key += 1) properties[`p${key}`] = key - 66;
  const result = Core.censusDemographics({ properties });
  assert.equal(result.total, 101);
  assert.equal(result.male, 49);
  assert.equal(result.female, 52);
  assert.deepEqual(result.ageGroups[0], { label: 'Under 5', total: 1, male: 1, female: 1 });
  assert.deepEqual(result.ageGroups.at(-1), { label: '75+', total: 16, male: 16, female: 16 });
  assert.equal(Core.censusDemographics({ properties: { p1: 101, p2: 49, p3: 52 } }), null);
});

test('income bracket rows clamp to 0..100', () => {
  const result = Core.incomeBracketRows([{ bracket: '0-10k', pct: 140 }, { bracket: 'x', pct: null }, { bracket: 'y', pct: -3 }]);
  assert.deepEqual(result.map((row) => row.pct), [100, null, 0]);
});

test('hydroHazardSummary reports the worst known class and skips unknown shares', () => {
  const both = Core.hydroHazardSummary({
    flood: { area_pct: { P3_high_probability: 6.2 } },
    landslide: { area_pct: { P4_very_high: 0.4 } },
  });
  assert.deepEqual(both, { level: 'high', pct: 6.2, driver: 'flood', assessed: ['flood', 'landslide'] });

  const landslideOnly = Core.hydroHazardSummary({ landslide: { area_pct: { P4_very_high: 1.5 } } });
  assert.deepEqual(landslideOnly, { level: 'medium', pct: 1.5, driver: 'landslide', assessed: ['landslide'] });

  // An unreported share is never read as low.
  const unknownFlood = Core.hydroHazardSummary({ flood: { area_pct: {} }, landslide: { area_pct: { P4_very_high: 0.2 } } });
  assert.equal(unknownFlood.level, 'low');
  assert.deepEqual(unknownFlood.assessed, ['landslide']);

  // Same class: the larger share is the one reported.
  const tie = Core.hydroHazardSummary({
    flood: { area_pct: { P3_high_probability: 6.4 } },
    landslide: { area_pct: { P4_very_high: 11.1 } },
  });
  assert.equal(tie.driver, 'landslide');
  assert.equal(tie.pct, 11.1);

  assert.equal(Core.hydroHazardSummary({}), null);
  assert.equal(Core.hydroHazardSummary(null), null);
});

test('income bracket keys are shown as readable ranges', () => {
  assert.equal(Core.incomeBracketLabel('le_0'), '≤ 0');
  assert.equal(Core.incomeBracketLabel('0_10k'), '0–10 k€');
  assert.equal(Core.incomeBracketLabel('26_55k'), '26–55 k€');
  assert.equal(Core.incomeBracketLabel('over_120k'), '> 120 k€');
  assert.equal(Core.incomeBracketLabel(null), '');
  assert.deepEqual(
    Core.incomeBracketRows([{ bracket: 'le_0', pct: 0 }, { bracket: '75_120k', pct: 2.5 }]).map((row) => row.label),
    ['≤ 0', '75–120 k€'],
  );
});

test('time helpers', () => {
  const now = new Date('2026-10-09T12:00:00Z');
  assert.equal(Core.relativeAge('2026-10-09T11:59:40Z', tr, now), 'less than 1 min ago');
  assert.equal(Core.relativeAge('2026-10-09T11:00:00Z', tr, now), '60 min ago');
  assert.equal(Core.relativeAge('2026-10-09T05:00:00Z', tr, now), '7 hours ago');
  assert.equal(Core.relativeAge('2026-10-01T12:00:00Z', tr, now), '8 days ago');
  assert.equal(Core.relativeAge('garbage', tr, now), '');
  assert.equal(Core.parseFireObservationTime({ acq_date: '2026-10-09', acq_time: '0930' }).toISOString(), '2026-10-09T09:30:00.000Z');
  assert.equal(Core.parseFireObservationTime({ acq_date: '2026-10-09' }).toISOString(), '2026-10-09T00:00:00.000Z');
  assert.equal(Core.parseFireObservationTime({}), null);
  assert.equal(Core.feedRefreshValue({ fetched_at: 'x' }), 'x');
  assert.equal(Core.feedRefreshValue({}), null);
});

test('records: binary payloads are hidden and only http(s) links survive', () => {
  const rows = Core.flattenValues({ a: 1, pdf: 'AAAA', nested: { content_base64: 'zzz', b: 'two' }, list: [{ c: 3 }] });
  const flat = Object.fromEntries(rows);
  assert.equal(flat.a, '1');
  assert.equal(flat['nested · b'], 'two');
  assert.equal(flat['list[1] · c'], '3');
  assert.ok(!Object.keys(flat).some((key) => /pdf|base64/i.test(key)));
  assert.equal(Core.safeHttpUrl('javascript:alert(1)'), null);
  assert.equal(Core.safeHttpUrl('data:text/html,x'), null);
  assert.equal(Core.safeHttpUrl('https://example.org/a b'), 'https://example.org/a%20b');
  assert.equal(Core.safeHttpUrl('not a url'), null);
});

test('blockMetadataHtml shows only what the source supplies and escapes it', () => {
  assert.equal(Core.blockMetadataHtml(null, tr), '');
  assert.equal(Core.blockMetadataHtml({}, tr), '');
  const html = Core.blockMetadataHtml({
    source: 'A <b>', dataset_version: 'v1', model_version: 'm1', match_method: 'centroid',
    confidence: 0.5, spatial_resolution: 'section', spatial_resolution_m: 30,
    updated_at: '2026-09-30',
    benchmarks: { d: { label: 'Italy', year: 2021, value: 196, unit: 'x/km²' }, empty: { value: null } },
  }, tr);
  assert.match(html, /Source: A &lt;b&gt;/);
  assert.match(html, /Dataset: v1/);
  assert.match(html, /Model: m1/);
  assert.match(html, /50%/);
  assert.match(html, /30 m/);
  assert.match(html, /Last updated.*2026-09-30/);
  assert.match(html, /parcel-block-benchmarks/);
  assert.equal((html.match(/Benchmark/g) || []).length, 1);
});

// ---- Sections --------------------------------------------------------------

test('every section renders an empty state for null data without throwing', () => {
  for (const item of Panel.sections) {
    const ctx = makeCtx();
    const data = item.id === 'bulletin' ? { bulletin: null, name: null } : null;
    const result = item.render(data, ctx);
    assert.equal(typeof result.body, 'string', item.id);
    assert.ok(result.body.length > 0, item.id);
  }
});

test('every section declares a known tab, a title and an icon', () => {
  const tabs = new Set(Panel.tabs.map((tab) => tab.id));
  const ids = new Set();
  for (const item of Panel.sections) {
    assert.ok(tabs.has(item.tab), item.id);
    assert.ok(item.title && item.icon, item.id);
    assert.ok(!ids.has(item.id), `duplicate ${item.id}`);
    ids.add(item.id);
  }
  for (const tab of Panel.tabs) assert.ok(Panel.sections.some((item) => item.tab === tab.id), `empty tab ${tab.id}`);
});

test('identity escapes feature properties and reports a computed area', () => {
  const props = { municipality_name: '<script>x</script>', parcel_number: '"><img src=x>', computed_area_sqm: 100, sheet_number: '1' };
  const result = section('identity').render({ properties: props, geometry: null }, makeCtx({ props, reference: 'R<1>' }));
  assert.doesNotMatch(result.body, /<script>|<img/);
  assert.match(result.body, /&lt;script&gt;/);
  assert.match(result.body, /computed from the geometry/);
  assert.match(result.body, /Unavailable for this record/);
});

test('address section escapes bounded SISTER addresses and explains its match scope', () => {
  const result = section('address').render({
    addresses: ['Via <Roma> 1'], address_count: 12, addresses_truncated: true,
    address_source: 'SISTER SQLite visura_properties.address',
  }, makeCtx());

  assert.equal(result.badge, 12);
  assert.match(result.body, /Via &lt;Roma&gt; 1/);
  assert.match(result.body, /not a geocoded address register/);
  assert.match(result.body, /Showing 1 of 12 addresses/);
  assert.equal(result.meta.match_method, 'cadastral_reference');
  assert.equal(section('address').render({ unresolved: true }, makeCtx()).empty, true);
});

test('omi renders zone states, a surface prompt for large parcels and the quote options', () => {
  const quotes = [
    { zona: 'B31', cod_tipologia: '20', tipologia: 'Abitazioni civili', stato_conservazione: 'NORMALE', prezzo_min: 7400, prezzo_max: 9700, anno: 2025, semestre: 2 },
    { zona: 'C1', cod_tipologia: '20', tipologia: 'Abitazioni civili', stato_conservazione: 'NORMALE', prezzo_min: 3000, prezzo_max: 4000, anno: 2025, semestre: 2 },
    { zona: 'A1', cod_tipologia: '20', tipologia: 'Abitazioni civili', stato_conservazione: 'NORMALE', locazione_min: 11, locazione_max: 14, anno: 2025, semestre: 2 },
  ];
  const detected = section('omi').render({ quotes, zone: { matched: true, zone: 'B31' }, source: 'AdE OMI', dataset_version: '2025/2' }, makeCtx());
  assert.match(detected.body, /OMI zone detected automatically/);
  assert.match(detected.body, /<option value="0">Zone B31/);
  assert.match(detected.body, /All OMI quotes for this municipality \(3\)/);
  assert.match(detected.body, /<th scope="row">B31<\/th><td>Abitazioni civili<\/td>/);
  assert.ok(detected.body.includes('Sale range (€/m²)'));
  assert.match(detected.body, /<th scope="row">A1<\/th><td>Abitazioni civili<\/td><td>NORMALE<\/td><td>—<\/td><td>11–14<\/td>/);
  assert.equal(detected.badge, 3);
  assert.equal(detected.meta.dataset_version, '2025/2');
  assert.match(detected.body, /id="parcelOmiArea"[^>]*value=""/);
  assert.match(detected.body, /which is land area, not floor area: enter the commercial surface/);
  assert.match(detected.body, /<optgroup label="Detected zone B31"><option value="0">Zone B31/);
  assert.match(detected.body, /<optgroup label="Other zones in the municipality"><option value="1">Zone C1/);
  assert.doesNotMatch(detected.body, /zone snapshot/);

  const noQuotesForZone = section('omi').render({ quotes, zone: { matched: true, zone: 'ZZ' } }, makeCtx());
  assert.match(noQuotesForZone.body, /Zone ZZ was detected but has no quotes available/);

  const undetected = section('omi').render({ quotes, zone: null }, makeCtx());
  assert.match(undetected.body, /was not detected automatically/);

  const large = section('omi').render({ quotes, zone: null }, makeCtx({ props: { area_sqm: 50000, sheet_number: '1' } }));
  assert.match(large.body, /enter the commercial surface/);
  assert.match(large.body, /value=""/);
  assert.doesNotMatch(large.body, /<optgroup/);

  assert.equal(section('omi').render({ quotes: [] }, makeCtx()).empty, true);
  assert.equal(section('omi').render({ quotes: [{ zona: 'A', prezzo_min: 5, prezzo_max: 1 }] }, makeCtx()).empty, true);
  assert.equal(section('omi').render(null, makeCtx()).empty, true);
});

test('SISTER valuation suggestions do not become a parcel total or stat before confirmation', () => {
  const priceStats = [];
  const quote = {
    zona: 'B31', cod_tipologia: '20', tipologia: 'Residential apartments',
    stato_conservazione: 'NORMALE', stato_prevalente: 'P', prezzo_min: 1000, prezzo_max: 2000,
  };
  const rendered = section('omi').render({
    quotes: [quote], zone: { matched: true, zone: 'B31' },
    sister: { available: true, valuation_units: [
      { category: 'A/2', area: 80, subunit: '1' },
      { category: 'A/3', area: null, subunit: '2' },
    ] },
  }, makeCtx({ setStat: (name, value) => { if (name === 'price') priceStats.push(value); } }));

  // A suggested unit range can be reviewed, but neither an automatic sum nor
  // the header price is a property estimate until each included unit is
  // explicitly confirmed by the user.
  assert.deepEqual(priceStats, []);
  assert.doesNotMatch(rendered.body, /id="parcelOmiAutomaticSummary"[^>]*>\s*<span/);
  assert.doesNotMatch(rendered.body, /OMI estimate for SISTER buildings[\s\S]{0,180}<strong>/);
  assert.match(rendered.body, /data-omi-unit-confirm/);
  assert.match(rendered.body, /A\/2/);
  assert.match(rendered.body, /A\/3/);
  assert.match(rendered.body, /confirm each unit|confirm this unit/i);
});

test('valuation exposes the requested surface and accessory inputs without an implicit net-to-gross factor', () => {
  const rendered = section('omi').render({
    quotes: [{ zona: 'B31', cod_tipologia: '20', tipologia: 'Residential apartments', prezzo_min: 1000, prezzo_max: 2000 }],
    zone: { matched: true, zone: 'B31' },
  }, makeCtx());

  for (const label of ['surface basis', 'commercial surface', 'net surface', 'gross surface', 'balcony', 'terrace', 'garden', 'cellar', 'attic', 'floor', 'lift']) {
    assert.ok(rendered.body.toLowerCase().includes(label), `missing valuation input ${label}`);
  }
  assert.doesNotMatch(rendered.body, /net\s*(?:surface|area)[^\n]{0,80}(?:×|\*)\s*1[.,]15/i);
  assert.doesNotMatch(rendered.body, /declared price|asking price/i);
});

test('OMI history keeps rent ranges and draws a separate rent line', () => {
  const quote = {
    zona: 'B31', cod_tipologia: '20', tipologia: 'Residential apartments',
    stato_conservazione: 'NORMALE', prezzo_min: 1000, prezzo_max: 2000,
    locazione_min: 8, locazione_max: 12,
  };
  const history = Core.omiHistorySeries([
    { anno: 2025, semestre: 1, stato_conservazione: 'NORMALE', prezzo_min: 900, prezzo_max: 1100, locazione_min: 7, locazione_max: 9 },
    { anno: 2025, semestre: 2, stato_conservazione: 'NORMALE', prezzo_min: 1000, prezzo_max: 1200, locazione_min: 8, locazione_max: 10 },
  ], quote);
  assert.deepEqual(history.rentPoints, [
    { label: '2025 S1', min: 7, max: 9, mid: 8 },
    { label: '2025 S2', min: 8, max: 10, mid: 9 },
  ]);
  assert.match(Core.historyChartSvg(history, 'Sale and rent history'), /class="parcel-history-rent-line"/);
});

test('rooftop PV is a separate per-building screening section with its assumptions', () => {
  const rooftop = Panel.sections.find((item) => item.tab === 'energy'
    && item.id !== 'solar' && /roof|building/i.test(`${item.id} ${item.title}`));
  assert.ok(rooftop, 'per-building rooftop PV section is registered separately from municipal solar');

  const rendered = rooftop.render({
    available: true,
    source: 'OpenStreetMap building footprints',
    dataset_version: 'osm-2026-12-01',
    buildings: [{
      available: true,
      id: 'building-1', footprint_area_sqm: 120,
      capacity_range_kwp: { min: 8, max: 12 },
      annual_yield_range_kwh: { min: 9000, max: 15000 },
      roof_orientation: { value: null, basis: 'assumed screening range' },
      uncertainty: ['roof pitch and shading not observed'],
    }],
  }, makeCtx());

  assert.match(rendered.body, /building-1|Building 1/i);
  assert.match(rendered.body, /8[–-]12\s*kWp/);
  assert.match(rendered.body, /assum|uncertainty|not observed/i);
  assert.equal(rendered.meta.source, 'OpenStreetMap building footprints');
  assert.equal(rendered.meta.dataset_version, 'osm-2026-12-01');
});

test('OSM footprint card separates residential and other building counts when classified', () => {
  const rendered = section('building-footprints').render({
    available: true,
    source: 'OpenStreetMap',
    data: {
      building_count: 3, residential_building_count: 2,
      other_building_count: 1, unclassified_building_count: 0,
      footprint_area_sqm: 210, coverage_pct: 12.5,
    },
  }, makeCtx());

  assert.match(rendered.body, /Residential buildings[\s\S]*2/);
  assert.match(rendered.body, /Other buildings[\s\S]*1/);
  assert.match(rendered.body, /unclassified|not classified/i);

  const unclassified = section('building-footprints').render({
    available: true, source: 'OpenStreetMap',
    data: { building_count: 3, footprint_area_sqm: 210, coverage_pct: 12.5 },
  }, makeCtx());
  assert.match(unclassified.body, /unclassified|not classified/i);
  assert.doesNotMatch(unclassified.body, /Residential buildings[\s\S]{0,40}>\s*0\s*</i);
  assert.doesNotMatch(unclassified.body, /Other buildings[\s\S]{0,40}>\s*0\s*</i);
});

test('cultural-heritage records expose parcel relation, distance method and geometry precision', () => {
  const rendered = section('protection-constraints').render({
    status: 'published', source: 'MiC cultural-heritage register',
    coverage: { landscape: 'covered', cultural_heritage: 'covered' },
    constraints: [{
      protection_type: 'cultural_heritage', source_label: 'Villa example',
      category: 'building', source: 'MiC', source_url: 'https://example.test/record/1',
      spatial_relation: 'within_distance', distance_m: 18,
      distance_method: 'parcel boundary to source point',
      geometry_type: 'Point', geometry_precision: 'address-geocoded', licence_reviewed: true, is_binding: false,
    }],
  }, makeCtx());

  assert.match(rendered.body, /within_distance|within 18 m/i);
  assert.match(rendered.body, /18\s*m/);
  assert.match(rendered.body, /parcel boundary to source point/i);
  assert.match(rendered.body, /Point/i);
  assert.match(rendered.body, /address-geocoded/i);
});

test('cultural-heritage records stay hidden before source and licence review is complete', () => {
  const rendered = section('protection-constraints').render({
    status: 'licence_pending', source: 'discovery-only scrape',
    coverage: { cultural_heritage: 'unknown' },
    constraints: [{
      protection_type: 'cultural_heritage', source_label: 'Unreviewed villa record',
      source: 'discovery-only scrape', source_url: 'https://example.test/unreviewed',
      geometry_type: 'Point', geometry_precision: 'address-geocoded',
    }],
  }, makeCtx());

  assert.doesNotMatch(rendered.body, /Unreviewed villa record|discovery-only scrape/);
  assert.match(rendered.body, /unavailable|coverage.*unknown|not confirmed/i);
});

test('land-cover card shows Urban Atlas scope and does not turn uncovered areas into zero', () => {
  const rendered = section('land-cover').render({
    available: true,
    source: 'Copernicus Land Monitoring Service',
    dataset_version: 'Urban Atlas 2021',
    data: {
      class_code: '11210', class_name_en: 'Discontinuous dense urban fabric',
      class_share_of_parcel_pct: 72, coverage_pct: 100,
      urban_atlas: {
        status: 'outside_coverage', reference_year: 2021,
        scope: 'functional urban areas only',
      },
    },
  }, makeCtx());

  assert.match(rendered.body, /Urban Atlas 2021/i);
  assert.match(rendered.body, /functional urban areas only/i);
  assert.match(rendered.body, /outside.*coverage|unavailable/i);
  assert.doesNotMatch(rendered.body, /Urban Atlas[^<]{0,80}>\s*0(?:[,.]0)?%/i);
});

test('census panel renders complete education and household-size distributions when supplied', () => {
  const rendered = section('census').render({
    type: 'Feature',
    properties: {
      sez21_id: '820530002831', p1: 100, area_sqm: 100000, pf1: 40, a8: 45, e3: 20,
      education_distribution: [
        { label: 'No qualification', count: 10, share: 0.1 },
        { label: 'Primary', count: 20, share: 0.2 },
        { label: 'Secondary', count: 40, share: 0.4 },
        { label: 'Tertiary', count: 30, share: 0.3 },
      ],
      household_size_distribution: [
        { label: '1 person', count: 10, share: 0.25 },
        { label: '2 people', count: 15, share: 0.375 },
        { label: '3 people', count: 10, share: 0.25 },
        { label: '4 or more people', count: 5, share: 0.125 },
      ],
    },
  }, makeCtx({ block: (name) => name === 'population' ? { spatial_resolution: 'census section' } : null }));

  for (const label of ['No qualification', 'Primary', 'Secondary', 'Tertiary', '1 person', '4 or more people']) {
    assert.ok(rendered.body.includes(label), `missing distribution row ${label}`);
  }
  assert.equal(rendered.meta.spatial_resolution, 'census section');
  assert.match(rendered.body, /census section|section/i);
});

test('census distributions require complete official section totals', () => {
  const complete = {
    p83: 100, p86: 10, p87: 20, p88: 25, p89: 30, p90: 15,
    pf1: 40, pf3: 10, pf4: 10, pf5: 8, pf6: 6, pf7: 4, pf8: 2,
  };
  assert.equal(Core.censusEducationDistribution(complete).length, 5);
  assert.equal(Core.censusHouseholdSizeDistribution(complete).length, 6);
  assert.equal(Core.censusEducationDistribution({ ...complete, p90: 14 }), null);
  assert.equal(Core.censusHouseholdSizeDistribution({ ...complete, pf8: null }), null);
});

test('income median is tied to bracket evidence and reports bounds when the tail is open', () => {
  const base = {
    year: 2022, taxpayers: 1000, mean_taxable_income_eur: 22000,
    income_distribution: [
      { bracket: '0_10k', pct: 40 }, { bracket: '10_15k', pct: 35 },
      { bracket: '15_26k', pct: 25 },
    ],
    estimated_median_income: {
      status: 'bounded', lower_eur: 10000, upper_eur: 15000,
      method: 'grouped-bracket interpolation', reference_year: 2022,
    },
  };
  const bounded = section('income').render(base, makeCtx());
  assert.match(bounded.body, /estimated median income/i);
  assert.match(bounded.body, /10[. ]000[\s\S]*15[. ]000/);
  assert.match(bounded.body, /grouped-bracket interpolation/i);
  assert.match(bounded.body, /2022/);

  const openTail = section('income').render({
    ...base,
    income_distribution: [{ bracket: '0_10k', pct: 50 }, { bracket: 'over_120k', pct: 50 }],
    estimated_median_income: { status: 'not_identifiable', reason: 'open-ended bracket', reference_year: 2022 },
  }, makeCtx());
  assert.match(openTail.body, /not available|not identifiable/i);
  assert.doesNotMatch(openTail.body, /20[. ]500/);
});

test('coverage inventory includes the planned Urban Atlas and census distributions', () => {
  const labels = new Set(Panel.coverageBlocks.map(([, label]) => label.toLowerCase()));
  assert.ok([...labels].some((label) => label.includes('urban atlas')));
  assert.ok([...labels].some((label) => label.includes('education distribution')));
  assert.ok([...labels].some((label) => label.includes('household-size distribution')));
});

test('every parcel navigation tab has an explanatory description for its tooltip', () => {
  for (const tab of Panel.tabs) {
    assert.ok(typeof tab.description === 'string' && tab.description.trim(), `missing description for ${tab.id}`);
  }
});

test('F6 formatting cases use locale separators and never duplicate a positive sign', () => {
  assert.equal(Core.formatNumber(157233.81, 0), '157.234');
  assert.equal(Core.formatRatio(0.081), '8,1%');
  assert.doesNotMatch(`${Core.formatRatio(0.081)}`, /^\+\+/);
});

test('omi load throws with the HTTP status so the UI can explain it', async () => {
  const ctx = makeCtx({ fetchJson: async () => ({ ok: false, status: 503, data: null }) });
  await assert.rejects(() => section('omi').load(ctx), (error) => error.status === 503);
  const ok = makeCtx({
    fetchJson: async (url) => ({ ok: true, status: 200, data: { quotes: [{ zona: 'A' }], url } }),
    zoneMatch: async () => ({ matched: true, zone: 'A' }),
  });
  const data = await section('omi').load(ok);
  assert.equal(data.zone.zone, 'A');
  assert.match(data.url, /comune=H501/);
  assert.equal(await section('omi').load(makeCtx({ cadastralCode: null })), null);
});

test('pvp only links http(s) listings and keeps nearby counts separate', async () => {
  const ctx = makeCtx();
  const html = section('pvp').render({
    matchData: {
      source: 'PVP',
      records: [
        { source_url: 'javascript:alert(1)', sale_id: 1, minimum_offer: 1000 },
        { source_url: 'https://pvp.example/1', base_auction_price: 5000, street: 'Via X', house_number: '1' },
      ],
    },
    matchAvailable: true,
    nearbyPoints: [],
    nearbySource: null,
    nearbyError: false,
    centroid: null,
  }, ctx);
  assert.equal((html.body.match(/<a href=/g) || []).length, 1);
  assert.doesNotMatch(html.body, /javascript:/);
  assert.equal(html.badge, 0);
  const nearbyOnly = section('pvp').render({
    matchAvailable: false, matchData: null, nearbyPoints: [], nearbySource: null,
    nearbyError: false, centroid: ctx.centroid,
  }, ctx);
  assert.match(nearbyOnly.body, /Distance is measured in a straight line/);
  assert.doesNotMatch(nearbyOnly.body, /Listings matched to this parcel/);
  const calls = [];
  const unresolved = makeCtx({
    municipality: async () => ({ name: 'X' }),
    fetchJson: async (url) => { calls.push(url); return { ok: true, status: 200, data: {} }; },
  });
  const result = await section('pvp').load(unresolved);
  assert.equal(result.matchAvailable, false);
  assert.equal(calls.some((url) => url.includes('/parcel/pvp?')), false);
});

test('risks are labelled as municipality-level and graded', () => {
  const html = section('risks').render({
    seismic: { zone: 3 },
    pga: { available: true, matched: true, pga_g: 0.123, pga_p16_g: 0.101, pga_p84_g: 0.147 },
    hydrogeological: { flood: { area_pct: { P3_high_probability: 6.2 } }, landslide: { area_pct: { P4_very_high: 0.4 } } },
  }, makeCtx());
  assert.match(html.body, /whole municipality/);
  assert.match(html.body, /PGA source: INGV MPS04 under CC BY 4\.0/);
  assert.match(html.body, /data-level="high"/);
  assert.match(html.body, /data-level="low"/);
  assert.match(html.body, /Zone 3/);
  assert.match(html.body, /0,123 g \(0,101–0,147 g\)/);
  assert.equal(html.meta.spatial_resolution, 'municipality plus parcel-centroid nearest grid point');
  assert.equal(html.meta.additional_source, 'INGV MPS04 seismic hazard model');
  assert.equal(html.meta.additional_model_version, 'MPS04');
  assert.equal(section('risks').render({}, makeCtx()).empty, true);
  assert.equal(section('risks').render({ unresolved: true }, makeCtx()).empty, true);
});

test('risks load municipality data and parcel-centroid PGA independently', async () => {
  const calls = [];
  const ctx = makeCtx({
    fetchJson: async (url) => {
      calls.push(url);
      return url.includes('/mps04/pga')
        ? { ok: true, status: 200, data: { available: true, matched: true, pga_g: 0.08 } }
        : { ok: true, status: 200, data: { seismic: { zone: 2 } } };
    },
  });

  const result = await section('risks').load(ctx);

  assert.ok(calls.some((url) => url.includes('/risks/058091')));
  assert.ok(calls.some((url) => url.includes('/mps04/pga?lat=41.8986&lng=12.4769')));
  assert.equal(result.seismic.zone, 2);
  assert.equal(result.pga.pga_g, 0.08);
});

test('PGA distinguishes an unbuilt store from a point outside its match radius', () => {
  const render = (pga) => section('risks').render({ pga }, makeCtx()).body;
  assert.match(render({ available: false, reason: 'mps04_not_built' }), /Not available on this server/);
  assert.match(render({ available: true, matched: false }), /No MPS04 grid point was found within 5 km/);
});

test('municipal solar aggregates carry municipality provenance and are not framed as parcel estimates', () => {
  const data = {
    pv_n_buildings: 125,
    pv_pvout_pessimistic_kwh_year_total: 940000,
    pv_pvout_modern_kwh_year_total: 1210000,
    pv_high_viability_pct: 18.5,
    pv_medium_viability_pct: 32,
    pv_low_viability_pct: 21.5,
    pv_not_eligible_pct: 28,
  };
  const result = section('solar').render(null, makeCtx({
    block: (name) => name === 'solar' ? {
      available: true, data, source: 'aecs4u-stats serving.municipality_profile',
      spatial_resolution: 'municipality', match_method: 'municipality',
    } : null,
  }));

  assert.match(result.body, /Buildings included in the estimate/);
  assert.match(result.body, /940 MWh\/year/);
  assert.equal(result.collapsed, true);
  assert.match(result.body, /not estimates for this parcel, building, or roof/);
  assert.equal(result.meta.spatial_resolution, 'municipality');
  assert.equal(result.meta.match_method, 'municipality');
  assert.equal(section('solar').render(null, makeCtx()).empty, true);
});

test('risks bind pushes the municipal composite score into the stat strip', () => {
  const stats = {};
  section('risks').bind({}, { composite_score: 42.5 }, makeCtx({ setStat: (key, value, extra) => { stats[key] = { value, extra }; } }));
  assert.match(stats['composite-risk'].value, /^42[.,]5\/100$/);
  assert.equal(stats['composite-risk'].extra.score, 42.5);
  assert.match(stats['composite-risk'].extra.title, /not parcel risk/);
  // Out-of-range or absent scores and unresolved municipalities leave the strip alone.
  section('risks').bind({}, { composite_score: 140 }, makeCtx({ setStat: () => assert.fail('must not set a stat') }));
  section('risks').bind({}, { unresolved: true }, makeCtx({ setStat: () => assert.fail('must not set a stat') }));
});

test('bulletin handles stale, unmatched and matched zones', () => {
  const ctx = makeCtx();
  assert.match(section('bulletin').render({ bulletin: { stale: true }, name: 'Roma' }, ctx).body, /has expired/);
  const bulletin = { today_zones: { objects: { a: { geometries: [{ properties: { Comuni: ['Roma'], 'Nome zona': 'Lazio A', 'Per rischio idraulico': 'ARANCIONE', 'Per rischio temporali': 'x', 'Per rischio idrogeologico': 'GIALLA' } }] } } } };
  assert.match(section('bulletin').render({ bulletin, name: 'Milano' }, ctx).body, /not in today/);
  const matched = section('bulletin').render({ bulletin, name: 'ROMA' }, ctx);
  assert.match(matched.body, /Lazio A/);
  assert.match(matched.body, /Orange alert/);
  assert.match(matched.body, /Yellow alert/);
  assert.match(matched.body, /No alert/);
  assert.match(matched.body, /not declared by the provider/);
});

test('fires lists the most recent detections first and caps the list', () => {
  const detections = [];
  for (let i = 1; i <= 7; i += 1) detections.push({ acq_date: `2026-10-0${i}`, acq_time: '1200', frp: i });
  const html = section('fires').render({ count: 7, detections, source: 'FIRMS', fetched_at: '2026-10-09T10:00:00Z' }, makeCtx());
  assert.equal(html.badge, 7);
  assert.match(html.body, /\+ 2 more/);
  assert.ok(html.body.indexOf('7 MW') < html.body.indexOf('3 MW'));
  assert.match(section('fires').render({ count: 0, source: 'FIRMS' }, makeCtx()).body, /No active fire detected within 25 km/);
});

test('municipality links are restricted to safe URLs and valid emails', () => {
  const html = section('municipality').render({
    name: 'Roma', province: 'Roma', province_sigla: 'RM', istat_code: '058091',
    website: 'javascript:alert(1)', wikipedia_url: 'https://it.wikipedia.org/wiki/Roma',
    email: 'info@roma.it', pec_email: '"><script>@x', population: { year: 2024, resident_population: 2800000 },
    population_history: [{ year: 2023, resident_population: 1 }, { year: 2024, resident_population: 2 }],
  }, makeCtx());
  assert.doesNotMatch(html.body.replace(/&lt;script&gt;/g, ''), /<script>|javascript:/);
  assert.match(html.body, /mailto:info@roma\.it/);
  assert.match(html.body, /it\.wikipedia\.org/);
  assert.match(html.body, /Population history \(2 years\)/);
});

test('income renders bars and benchmark; census flags modelled values', () => {
  const income = section('income').render({
    taxpayers: 1000, mean_taxable_income_eur: 25000, income_distribution: [{ bracket: '0-10k', pct: 26.5 }], source: 'MEF',
    income_reference_averages: { nation: { mean_taxable_income_eur: 23456, name: 'Italy' } },
  }, makeCtx());
  assert.match(income.body, /parcel-bar/);
  assert.match(income.body, /National average \(Italy\)/);
  assert.equal(income.meta.spatial_resolution, 'municipality');

  const feature = { properties: { sez21_id: 'S1', p1: 100, area_sqm: 1e6, ratios: { employment_rate_working_age: 0.5 } } };
  const plain = section('census').render(feature, makeCtx());
  assert.match(plain.body, /Census section 2021/);
  assert.doesNotMatch(plain.body, /Modelled values/);
  const modelled = section('census').render(feature, makeCtx({ block: () => ({ confidence: 0.7, spatial_resolution: 'section' }) }));
  assert.match(modelled.body, /Modelled values/);
  assert.equal(section('census').render({ unresolved: true }, makeCtx()).empty, true);
});

test('census section shows a scoped sex split and age pyramid when ISTAT fields are present', () => {
  const props = { sez21_id: 'S1', p1: 100, p2: 48, p3: 52, area_sqm: 1e6 };
  for (let key = 14; key <= 29; key += 1) props[`p${key}`] = 2;
  for (let key = 30; key <= 45; key += 1) props[`p${key}`] = 1;
  for (let key = 67; key <= 82; key += 1) props[`p${key}`] = 1;
  const result = section('census').render({ properties: props }, makeCtx({ props }));
  assert.match(result.body, /Age and sex distribution \(Census 2021\)/);
  assert.match(result.body, /Male residents/);
  assert.match(result.body, /Female residents/);
  assert.match(result.body, /Under 5/);
  assert.match(result.body, /75\+/);
  assert.match(result.body, /not residents of this parcel/);
  assert.equal((result.body.match(/<tr><td class="parcel-age-male"/g) || []).length, 16);
});

test('indicator sections preview a few series and say they are province-level', async () => {
  const calls = [];
  const ctx = makeCtx({
    fetchJson: async (url) => {
      calls.push(url);
      if (/\/demographics\/H501$/.test(url)) return { ok: true, status: 200, data: { indicators: ['a', 'b', 'c', 'd', 'e'], source: 'ISTAT', nuts3: 'ITI43' } };
      return { ok: true, status: 200, data: { series: [{ year: 2023, value: 1 }, { year: 2024, value: 2.5 }] } };
    },
  });
  const data = await section('demographics').load(ctx);
  assert.equal(calls.length, 1 + 4);
  const html = section('demographics').render(data, ctx);
  assert.match(html.body, /Preview of 4 of 5/);
  assert.match(html.body, /ITI43/);
  assert.equal(section('demographics').render({ series: [{ code: 'a', latest: null }] }, ctx).empty, true);
});

test('socioeconomic fallbacks translate labels and interpolate their geographic scope', () => {
  const translations = {
    country: 'paese',
    Italy: 'Italia',
    'Resident Population': 'Popolazione residente',
    'Municipality-level indicators for {municipality}.': 'Indicatori a livello comunale per {municipality}.',
    'Country-level relocation indicators for {country}; these values do not describe the province or parcel.': 'Indicatori nazionali per {country}; questi valori non descrivono la provincia né la particella.',
    'Safety index': 'Indice di sicurezza',
    'Country-level safety index; it is not a count of reported crimes in this province or municipality.': 'Indice di sicurezza nazionale; non è un conteggio dei reati locali.',
  };
  const ctx = makeCtx({
    tr: (key, values) => Core.translate((item) => translations[item] || item, key, values),
  });
  const demographics = section('demographics').render({
    series: [{ code: 'resident_population', latest: { year: 2024, value: 2800000, unit: 'residents' } }],
    total: 1,
    municipality: 'Roma',
    spatial_resolution: 'municipality',
    source: 'ISTAT',
  }, ctx);
  assert.match(demographics.body, /Popolazione residente/);
  assert.match(demographics.body, /Indicatori a livello comunale per Roma/);

  // A country-wide fallback is not shown as parcel context.
  const quality = section('quality').render({
    years: ['2024'],
    spatial_resolution: 'country',
    country_name: 'Italy',
    scope_note: 'Country-level relocation indicators for {country}; these values do not describe the province or parcel.',
    clusters: [{
      key: 'safety', label: 'Safety', indicators: [{
        name: 'Safety index', values: { '2024': { value: 71.5, unit: 'index' } },
      }],
    }],
  }, ctx);
  assert.equal(quality.empty, true);
  assert.match(quality.body, /No province-level quality-of-life indicators/);
  assert.doesNotMatch(quality.body, /Indice di sicurezza/);

  const safety = section('safety').render({
    country: 'Italy', year: 2024, safety_index: 71.5, spatial_resolution: 'country',
    scope_note: 'Country-level safety index; it is not a count of reported crimes in this province or municipality.',
  }, ctx);
  assert.equal(safety.empty, true);
  assert.match(safety.body, /No province-level safety data/);
  assert.doesNotMatch(safety.body, /71[.,]5/);
});

test('quality of life leads with curated highlights and keeps the full tables behind a filter', () => {
  const clusters = [
    { key: 'justice_safety', label: 'Justice and safety', indicators: [
      { name: 'Indice di criminalità', unit: 'Totale delitti denunciati ogni 100mila abitanti', values: { '2025': { value: 3936, unit: 'Totale delitti denunciati ogni 100mila abitanti' } } },
      { name: 'Altri delitti mortali denunciati', unit: 'Per 100.000 abitanti', values: { '2024': { value: 3.9 } } },
    ] },
    { key: 'wealth_consumption', label: 'Wealth and consumption', indicators: [
      { name: 'Prezzo medio di vendita delle case', unit: 'Per appartamenti nuovi di 100 mq', values: { '2022': { value: 1850 }, '2023': { value: 1900 } } },
      { name: 'Indice di criminalità - totale dei delitti denunciati', unit: 'Denunce ogni 100mila abitanti', values: { '2023': { value: 3784.57 } } },
    ] },
    { key: 'covid_supplement', label: 'COVID-19 supplement', indicators: [
      { name: 'Tasso di occupazione', values: { '2020 COVID': { value: 9 } } },
    ] },
  ];
  const picks = Core.qualityHighlights(clusters);
  assert.deepEqual(picks.map((item) => [item.name, item.year, item.value]), [
    ['Prezzo medio di vendita delle case', 2023, 1900],
    ['Indice di criminalità', 2025, 3936],
  ]);
  assert.equal(Core.qualityHighlights(clusters, 1).length, 1);
  assert.deepEqual(Core.qualityHighlights(null), []);
  assert.deepEqual(Core.qualityHighlights([{ key: 'x', indicators: [{ name: 'Tasso di occupazione', values: { '2021': { value: null } } }] }]), []);

  const html = section('quality').render({ years: ['2022', '2023', '2025'], spatial_resolution: 'province', nuts3: 'ITG12', clusters }, makeCtx());
  assert.match(html.body, /<ul class="parcel-indicator-highlights"/);
  assert.match(html.body, /Totale delitti denunciati ogni 100mila abitanti/);
  assert.match(html.body, /<details class="parcel-indicator-all">/);
  assert.match(html.body, /All indicators \(5\)/);
  assert.match(html.body, /data-indicator-filter/);
  assert.match(html.body, /data-indicator-name="prezzo medio di vendita delle case"/);
  assert.equal(html.badge, 5);

  const noMatch = section('quality').render({ years: ['2024'], clusters: [{ key: 'a', label: 'A', indicators: [{ name: 'Bar', values: { '2024': { value: 1.6 } } }] }] }, makeCtx());
  assert.doesNotMatch(noMatch.body, /parcel-indicator-highlights/);
  assert.match(noMatch.body, /<details class="parcel-indicator-all" open>/);
});

test('pois groups by category, most numerous first', () => {
  const html = section('pois').render({ total: 3, source: 'OSM', categories: { Schools: [1], Shops: [1, 2], Parks: [] } }, makeCtx());
  assert.ok(html.body.indexOf('Shops') < html.body.indexOf('Schools'));
  assert.doesNotMatch(html.body, /Parks/);
  assert.equal(html.badge, 3);
  assert.match(section('pois').render({ total: 0 }, makeCtx()).body, /No point of interest found within 1 km/);
});

test('coverage counts available blocks and never presents a missing block as zero', () => {
  const ctx = makeCtx();
  const html = section('coverage').render({ blocks: { basic: { available: true }, valuation: { available: true }, risk: { available: false } } }, ctx);
  assert.equal(html.badge, `2/${Panel.coverageBlocks.length}`);
  assert.match(html.body, /Not available/);
  assert.match(html.body, /parcel read model only/);
  assert.match(html.body, /Separately loaded sections may contain data/);
  assert.match(html.body, /never shown as zero/);
  const unavailable = section('coverage').render({ unavailable: true }, ctx);
  assert.match(unavailable.body, /temporarily unavailable/);
  assert.match(unavailable.body, /role="tablist"/);
  assert.equal(unavailable.empty, undefined);
  const notBuilt = section('coverage').render({ blocks: {} }, ctx);
  assert.match(notBuilt.body, /No data profile has been built/);
  assert.equal(notBuilt.empty, undefined);
});

test('coverage marks partial blocks and escapes source/version metadata', () => {
  const ctx = makeCtx();
  const html = section('coverage').render({ blocks: {
    address: {
      available: true,
      coverage: 'partial',
      coverage_status: 'partial',
      source: 'SISTER <img src=x>',
      dataset_version: 'release-1',
    },
  } }, ctx);
  assert.match(html.body, /Partial coverage/);
  assert.match(html.body, /SISTER &lt;img src=x&gt; · release-1/);
  assert.doesNotMatch(html.body, /<img src=x>/);
});

test('coverage accepts the typed unavailable state', () => {
  const html = section('coverage').render({ blocks: {
    risk: { available: false, coverage: 'unavailable' },
  } }, makeCtx());
  assert.match(html.body, /Not available/);
});

test('coverage lists exactly the blocks the backend declares', () => {
  const fs = require('node:fs');
  const source = fs.readFileSync(path.join(__dirname, '..', '..', 'land_registry', 'stats_service.py'), 'utf8');
  const declared = /_PARCEL_DETAIL_BLOCKS = \(([\s\S]*?)\)/.exec(source)[1].match(/"([a-z_]+)"/g).map((name) => name.replaceAll('"', ''));
  const listed = Panel.coverageBlocks.map(([name]) => name);
  // "addresses" is the plural twin of "address" and land_use is not rendered.
  const ignored = new Set(['addresses', 'land_use']);
  assert.deepEqual(declared.filter((name) => !ignored.has(name)).sort(), listed.slice().sort());
});

test('pvp skips parcel matching without a resolvable sheet and parcel', async () => {
  const calls = [];
  const ctx = makeCtx({ props: { municipality_code: 'H501' }, reference: 'H501', fetchJson: async (url) => { calls.push(url); return { ok: true, status: 200, data: {} }; } });
  const pvp = await section('pvp').load(ctx);
  assert.equal(pvp.matchAvailable, false);
  assert.ok(calls.some((url) => url.includes('/sales/nearby-points?')));
  assert.equal(calls.some((url) => url.includes('/parcel/pvp?')), false);
});

test('omi labels snapshot quotes without a declared semester and the placeholder type', () => {
  const quotes = [
    { zona: 'E5', cod_tipologia: '1', tipologia: 'Villas and small villas', stato_conservazione: 'P', prezzo_min: 770, prezzo_max: 1100 },
    { zona: 'R1', cod_tipologia: '0', tipologia: '0', stato_conservazione: 'P', prezzo_min: 100, prezzo_max: 200 },
  ];
  const result = section('omi').render({ quotes, zone: { matched: true, zone: 'E5' } }, makeCtx());
  assert.match(result.body, /zone snapshot that lists one prevalent property type per zone/);
  assert.match(result.body, /Zone E5 · Villas and small villas · Prevalent condition</);
  assert.match(result.body, /Zone R1 · Type not specified · Prevalent condition</);
  assert.doesNotMatch(result.body, /· 0 ·/);
});

test('risks bind fills the hazard strip cell with scope in the tooltip', () => {
  const calls = [];
  const ctx = makeCtx({ setStat: (key, value, extra) => calls.push({ key, value, extra }) });
  section('risks').bind(null, {
    seismic: { zone: 2 },
    hydrogeological: { flood: { area_pct: { P3_high_probability: 6.4 } }, landslide: { area_pct: { P4_very_high: 11.1 } } },
  }, ctx);
  assert.equal(calls.some((call) => call.key === 'seismic'), false);
  const hazard = calls.find((call) => call.key === 'hazard');
  assert.equal(hazard.extra.level, 'high');
  assert.match(hazard.value, /^High · 11[.,]1%$/);
  assert.match(hazard.extra.title, /Landslide hazard \(P4\)/);
  assert.match(hazard.extra.title, /not a risk score/);

  const none = [];
  section('risks').bind(null, { seismic: { zone: 3 } }, makeCtx({ setStat: (key) => none.push(key) }));
  assert.deepEqual(none, []);
});

test('coverage gaps are flagged unavailable while real negatives stay plain empty', async () => {
  const ctx = makeCtx();
  const flagged = [
    section('parcel-hazards').render({ available: false }, ctx),
    section('subsidence').render({ available: false }, ctx),
    section('risks').render({}, ctx),
    section('safety').render({ spatial_resolution: 'country', safety_index: 70 }, ctx),
    section('omi').render({ quotes: [] }, ctx),
  ];
  flagged.forEach((result, index) => {
    assert.equal(result.empty, true, `result ${index}`);
    assert.equal(result.unavailable, true, `result ${index}`);
  });
  const negative = section('subsidence').render({ available: true, matched: false }, ctx);
  assert.equal(negative.empty, true);
  assert.equal(negative.unavailable, undefined);
  const fires = section('pois').render({ total: 0 }, ctx);
  assert.equal(fires.unavailable, undefined);
});

test('municipal solar card starts collapsed, leads with shares and scales large totals', () => {
  const ctx = makeCtx({
    block: (name) => (name === 'solar' ? {
      source: 'stats', spatial_resolution: 'municipality',
      data: {
        pv_n_buildings: 44032, pv_kwp_max_total: 1927581.9, pv_pvout_modern_kwh_year_total: 2794208831,
        pv_high_viability_pct: 95.3, pv_low_viability_pct: 0, pv_pvout_per_capita_kwh: 4397,
      },
    } : null),
  });
  const result = section('solar').render({}, ctx);
  assert.equal(result.collapsed, true);
  assert.equal(result.status, 'High viability 95,3%');
  assert.match(result.body, /1[.,]9 GWp/);
  assert.match(result.body, /2[.,]794[.,]2 GWh\/year|2\.?794,2 GWh\/year/);
  assert.ok(result.body.indexOf('High viability') < result.body.indexOf('Estimated maximum PV capacity'));
});

// ---- Audit 2026-10-17 ------------------------------------------------------

test('friendlySource keeps names people can read and moves identifiers aside', () => {
  const split = Core.friendlySource('veneto__particelle');
  assert.equal(split.label, 'Agenzia delle Entrate cadastral parcels');
  assert.deepEqual(split.technical, ['veneto__particelle']);

  assert.equal(
    Core.friendlySource('aecs4u-stats PostgreSQL sister.v_sister_property_by_cadastral_parcel.address').label,
    'SISTER property register',
  );
  assert.equal(Core.friendlySource('ISPRA IdroGEO / DPC via aecs4u-stats').label, 'ISPRA IdroGEO / DPC');
  assert.equal(
    Core.friendlySource('Agenzia delle Entrate OMI via aecs4u-stats PostgreSQL via asyncpg').label,
    'Agenzia delle Entrate OMI',
  );
  assert.equal(
    Core.friendlySource('OMI snapshot via aecs4u-stats PostgreSQL; OMI zones via aecs4u-stats PostgreSQL').label,
    'OMI snapshot; OMI zones',
  );
  // Real names and dataset versions with dots or dashes are left alone.
  assert.equal(Core.friendlySource('NASA Black Marble VIIRS VNP46A4 · VNP46A4.002').label, 'NASA Black Marble VIIRS VNP46A4 · VNP46A4.002');
  assert.equal(Core.friendlySource(null).label, '');
});

test('blockMetadataHtml puts technical identifiers behind a disclosure', () => {
  const html = Core.blockMetadataHtml({
    source: 'veneto__particelle', dataset_version: 'veneto__particelle', match_method: 'parcel_reference',
  }, tr);
  const visible = html.replace(/<details[\s\S]*<\/details>/, '');
  assert.doesNotMatch(visible, /veneto__particelle|parcel_reference/);
  assert.match(visible, /Source: Agenzia delle Entrate cadastral parcels/);
  assert.match(html, /<details class="parcel-technical"><summary>Technical details<\/summary>/);
  assert.match(html, /Match: parcel_reference/);
});

test('publicDomainKind recognises road and water parcels only', () => {
  assert.equal(Core.publicDomainKind({ parcel: 'STRADA297' }), 'road');
  assert.equal(Core.publicDomainKind({ parcel: 'strada' }), 'road');
  assert.equal(Core.publicDomainKind({ parcel: 'FERROVIA2' }), 'road');
  assert.equal(Core.publicDomainKind({ parcel: 'ACQUA12' }), 'water');
  assert.equal(Core.publicDomainKind({ parcel_number: 'FIUME' }), 'water');
  assert.equal(Core.publicDomainKind({ parcel: '246' }), null);
  assert.equal(Core.publicDomainKind({ parcel: '246/A' }), null);
  assert.equal(Core.publicDomainKind({}), null);
  assert.equal(Core.publicDomainKind(null), null);
});

test('number formatting follows the page language', () => {
  const previous = global.document;
  try {
    global.document = { documentElement: { lang: 'en' } };
    assert.equal(Core.formatNumber(2500), '2,500');
    assert.equal(Core.formatNumber(7.5, 1), '7.5');
    assert.equal(Core.formatArea(388.3), '388.3 m²');
    global.document = { documentElement: { lang: 'it' } };
    assert.equal(Core.formatNumber(7.5, 1), '7,5');
    assert.equal(Core.formatArea(388.3), '388,3 m²');
  } finally {
    if (previous === undefined) delete global.document; else global.document = previous;
  }
});
