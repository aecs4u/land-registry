/* Parcel panel: pure logic shared by the views and unit tests.
 *
 * Nothing here touches the DOM, the network or the map. Functions take plain
 * data and an optional ``tr`` lookup and return strings or plain objects, so
 * they can be tested under Node (see tests/test_parcel_panel_core_js.py).
 * Behaviour is ported from the legacy parcel-enrichment.js cards; the legacy
 * page keeps its own copy until /map-legacy stops extending its parcel panel.
 */
(function (root, factory) {
  'use strict';
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  else root.ParcelPanelCore = api;
}(typeof self !== 'undefined' ? self : this, function () {
  'use strict';

  // Numbers and dates follow the page language. Node tests and a missing
  // document keep the Italian default.
  const localeTag = () => {
    const doc = typeof globalThis !== 'undefined' ? globalThis.document : undefined;
    const lang = doc && doc.documentElement ? String(doc.documentElement.lang || '').toLowerCase() : '';
    return lang.startsWith('en') ? 'en-GB' : 'it-IT';
  };
  const identity = (text) => text;
  const interpolate = (text, values) => (values
    ? String(text).replace(/\{(\w+)\}/g, (_, name) => values[name] ?? '')
    : String(text));
  // ``tr`` may be the page's gettext-style lookup or absent (tests).
  const translate = (tr, key, values) => interpolate((tr || identity)(key), values);

  function escapeHtml(value) {
    return String(value ?? '').replace(/[&<>'"]/g, (char) => ({
      '&': '&amp;', '<': '&lt;', '>': '&gt;', "'": '&#39;', '"': '&quot;',
    })[char]);
  }

  function isPresent(value) {
    return value !== null && value !== undefined && value !== '';
  }

  function toNumber(value) {
    if (!isPresent(value) || typeof value === 'boolean') return null;
    const number = Number(value);
    return Number.isFinite(number) ? number : null;
  }

  // ---- Formatting ----------------------------------------------------------

  function formatNumber(value, maximumFractionDigits = 0) {
    const number = toNumber(value);
    return number === null ? '—' : number.toLocaleString(localeTag(), { maximumFractionDigits });
  }

  /** Format a 0..1 ratio as a percentage. */
  function formatRatio(value, maximumFractionDigits = 1) {
    const number = toNumber(value);
    return number === null
      ? '—'
      : `${(number * 100).toLocaleString(localeTag(), { maximumFractionDigits })}%`;
  }

  function formatCurrency(value) {
    const number = toNumber(value);
    return number === null
      ? '—'
      : number.toLocaleString(localeTag(), { style: 'currency', currency: 'EUR', maximumFractionDigits: 0 });
  }

  function formatArea(value) {
    const number = toNumber(value);
    return number === null ? '—' : `${number.toLocaleString(localeTag(), { maximumFractionDigits: 1 })} m²`;
  }

  function formatConfidence(value) {
    if (!isPresent(value)) return '';
    const number = Number(value);
    if (!Number.isFinite(number)) return String(value);
    const percent = number <= 1 ? number * 100 : number;
    return `${percent.toLocaleString(localeTag(), { maximumFractionDigits: 1 })}%`;
  }

  function parseDateTime(value) {
    if (!value) return null;
    const parsed = value instanceof Date ? value : new Date(value);
    return Number.isNaN(parsed.getTime()) ? null : parsed;
  }

  function formatDateTime(value) {
    const date = parseDateTime(value);
    return date
      ? date.toLocaleString(localeTag(), { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
      : '';
  }

  function relativeAge(value, tr, now = new Date()) {
    const date = parseDateTime(value);
    if (!date) return '';
    const minutes = Math.floor(Math.max(0, now.getTime() - date.getTime()) / 60000);
    if (minutes < 1) return translate(tr, 'less than 1 min ago');
    if (minutes === 1) return translate(tr, '1 min ago');
    if (minutes < 90) return translate(tr, '{n} min ago', { n: minutes });
    const hours = Math.floor(minutes / 60);
    if (hours === 1) return translate(tr, '1 hour ago');
    if (hours < 48) return translate(tr, '{n} hours ago', { n: hours });
    const days = Math.floor(hours / 24);
    if (days === 1) return translate(tr, '1 day ago');
    return translate(tr, '{n} days ago', { n: days });
  }

  function median(values) {
    const numbers = values.map(toNumber).filter((value) => value !== null).sort((a, b) => a - b);
    if (!numbers.length) return null;
    const middle = Math.floor(numbers.length / 2);
    return numbers.length % 2 ? numbers[middle] : (numbers[middle - 1] + numbers[middle]) / 2;
  }

  // ---- Parcel identity -----------------------------------------------------

  /** Catasto comune code (e.g. "H501") from properties or a national reference. */
  function cadastralCodeOf(properties, reference) {
    const props = properties || {};
    const direct = props.municipality_code || props.ADMINISTRATIVEUNIT || props.administrativeunit;
    if (direct) return String(direct).trim().toUpperCase();
    const match = /^([A-Za-z]\d{3})/.exec(String(reference || '').trim());
    return match ? match[1].toUpperCase() : null;
  }

  /** Parcel area in m², from the first usable of several property names. */
  function parcelAreaSqm(properties) {
    const props = properties || {};
    for (const key of ['area_sqm', 'area_m2', 'area', 'area_display', 'computed_area_sqm']) {
      const value = toNumber(props[key]);
      if (value !== null && value > 0) return { value, computed: key === 'computed_area_sqm' };
    }
    const hectares = toNumber(props.area_ha);
    return hectares !== null && hectares > 0 ? { value: hectares * 10000, computed: false } : null;
  }

  /** Centroid {lat, lng} from properties, else from the geometry's bounding box. */
  function centroidOf(properties, geometry) {
    const props = properties || {};
    const lat = toNumber(props.centroid_lat);
    const lng = toNumber(props.centroid_lng);
    if (lat !== null && lng !== null) return { lat, lng };
    let minLng = Infinity; let minLat = Infinity; let maxLng = -Infinity; let maxLat = -Infinity;
    const visit = (value) => {
      if (!Array.isArray(value)) return;
      if (value.length >= 2 && typeof value[0] === 'number' && typeof value[1] === 'number') {
        minLng = Math.min(minLng, value[0]); maxLng = Math.max(maxLng, value[0]);
        minLat = Math.min(minLat, value[1]); maxLat = Math.max(maxLat, value[1]);
        return;
      }
      value.forEach(visit);
    };
    visit(geometry && geometry.coordinates);
    return Number.isFinite(minLng) ? { lat: (minLat + maxLat) / 2, lng: (minLng + maxLng) / 2 } : null;
  }

  /**
   * Municipality, sheet and parcel for the by-parcel lookups. Feature
   * properties win; the national reference ("H501_000100.1") is the fallback.
   */
  function referenceParts(properties, reference) {
    const props = properties || {};
    const text = String(reference || '');
    let sheet = props.sheet_number ?? props.sheet ?? props.foglio ?? '';
    let parcel = props.parcel_number ?? props.parcel ?? props.particella ?? '';
    if ((!isPresent(sheet) || !isPresent(parcel)) && text.includes('_')) {
      const location = text.split('_')[1].split('.');
      if (!isPresent(sheet)) sheet = location[0];
      if (!isPresent(parcel)) parcel = location.slice(1).join('.');
    }
    return { municipality: cadastralCodeOf(props, text) || '', sheet: String(sheet ?? ''), parcel: String(parcel ?? '') };
  }

  // ---- OMI valuation -------------------------------------------------------

  /**
   * Quotes with a valid sale interval, those of the detected zone first.
   * ``zoneMatch`` is the /omi/at-point result ({matched, zone}).
   */
  function validOmiQuotes(data, zoneMatch) {
    const quotes = ((data && data.quotes) || []).filter((quote) => {
      const min = toNumber(quote.prezzo_min);
      const max = toNumber(quote.prezzo_max);
      return min !== null && max !== null && min >= 0 && max >= min;
    });
    const preferred = zoneMatch && zoneMatch.matched && String(zoneMatch.zone || '').toUpperCase();
    if (!preferred) return quotes;
    return quotes
      .map((quote, index) => ({ quote, index }))
      .sort((a, b) => {
        const aMatch = String(a.quote.zona || '').toUpperCase() === preferred ? 0 : 1;
        const bMatch = String(b.quote.zona || '').toUpperCase() === preferred ? 0 : 1;
        return aMatch - bMatch || a.index - b.index;
      })
      .map((item) => item.quote);
  }

  function quoteMidpoint(quote) {
    const min = toNumber(quote && quote.prezzo_min);
    const max = toNumber(quote && quote.prezzo_max);
    return min === null || max === null ? null : (min + max) / 2;
  }

  /** Indicative range {min, max} in EUR from one quote and an area; null if invalid. */
  function estimateOmiRange(quote, areaSqm) {
    const area = toNumber(areaSqm);
    const minRate = toNumber(quote && quote.prezzo_min);
    const maxRate = toNumber(quote && quote.prezzo_max);
    if (area === null || minRate === null || maxRate === null) return null;
    if (area <= 0 || minRate < 0 || maxRate < minRate) return null;
    return { min: area * minRate, max: area * maxRate };
  }

  /**
   * Estimator surface. Parcel geometry measures land, not the commercial
   * floor area OMI prices apply to, so it is never prefilled: a 1,283 m² villa
   * plot would otherwise be valued as 1,283 m² of dwelling. The user enters the
   * building's commercial surface; ``hasParcelArea`` only drives the hint.
   */
  function defaultEstimateArea(areaSqm) {
    const area = toNumber(areaSqm);
    return { value: '', hasParcelArea: area !== null && area > 0 };
  }

  const OMI_CONDITION_LABELS = {
    P: 'Prevalent condition', N: 'Normal', O: 'Excellent', S: 'Poor',
  };

  /** OMI single-letter condition codes as words; other values pass through. */
  function omiConditionLabel(code, tr) {
    const raw = String(code ?? '').trim();
    if (!raw) return '';
    const label = OMI_CONDITION_LABELS[raw.toUpperCase()];
    return label ? translate(tr, label) : raw;
  }

  /** Property type of a quote; the snapshot's placeholder ``0`` becomes a label. */
  function omiTypologyLabel(quote, tr) {
    const raw = String((quote && (quote.tipologia || quote.cod_tipologia)) ?? '').trim();
    // The source labels are English; the catalog carries the Italian OMI names.
    return raw && raw !== '0' ? translate(tr, raw) : translate(tr, 'Type not specified');
  }

  /** One-line description of a quote for selectors: zone · type · condition · period. */
  function omiQuoteLabel(quote, tr) {
    const period = quote && quote.anno && quote.semestre ? `${quote.anno} S${quote.semestre}` : '';
    return [
      (quote && quote.zona) || '—',
      omiTypologyLabel(quote, tr),
      omiConditionLabel(quote && quote.stato_conservazione, tr),
      period,
    ].filter(Boolean).join(' · ');
  }

  /** True when no quote declares its reference semester (zone snapshot data). */
  function omiQuotesLackPeriod(quotes) {
    return Array.isArray(quotes) && quotes.length > 0
      && quotes.every((quote) => !(quote && quote.anno && quote.semestre));
  }

  function omiQuotePeriod(quote) {
    const year = toNumber(quote && quote.anno);
    const semester = toNumber(quote && quote.semestre);
    if (Number.isInteger(year) && year >= 1900 && year <= 9999 && (semester === 1 || semester === 2)) return `${year}-S${semester}`;
    const match = String((quote && quote.period) || '').trim().match(/^(\d{4})\s*-?\s*S([12])$/i);
    return match ? `${match[1]}-S${match[2]}` : null;
  }

  // Keep the cadastral category mapping used by sister/omi_quotes.py in step.
  // Categories without a corresponding OMI building typology remain unvalued.
  const OMI_TYPOLOGY_BY_CATEGORY = {
    A1: [19], A2: [20], A3: [20], A4: [21], A5: [21], A6: [21], A7: [1],
    A8: [19, 1], A10: [6], A11: [22], C1: [5], C2: [9], C3: [10],
    C6: [13, 16], C7: [14, 15],
  };

  // Agenzia delle Entrate 2012 national cadastral means, used by SISTER only
  // when a residential/office unit has vani but no recorded square metres.
  const OMI_CATEGORY_MEANS_2012 = {
    A1: [292, 11.1], A2: [126, 5.9], A3: [110, 5.3], A4: [95, 4.4],
    A5: [58, 2.4], A6: [70, 2.6], A7: [185, 7.8], A8: [479, 15.8],
    A9: [635, 21.2], A10: [134.1, 5.6], A11: [63, 3],
  };
  const OMI_TYPOLOGY_CODE_BY_LABEL = new Map([
    ['ville e villini', 1], ['negozi', 5], ['uffici', 6], ['magazzini', 9], ['laboratori', 10],
    ['box', 13], ['posti auto coperti', 14], ['posti auto scoperti', 15], ['autorimesse', 16],
    ['abitazioni signorili', 19], ['abitazioni civili', 20], ['abitazioni di tipo economico', 21],
    ['abitazioni economiche', 21], ['abitazioni tipiche dei luoghi', 22],
    ['villas and small villas', 1], ['shops', 5], ['offices', 6], ['warehouses', 9], ['workshops', 10],
    ['boxes', 13], ['covered parking spaces', 14], ['uncovered parking spaces', 15], ['garages', 16],
    ['luxury apartments', 19], ['residential apartments', 20], ['economic apartments', 21],
    ['traditional local dwellings', 22],
  ]);

  function normalizeOmiCategory(category) {
    const match = /^\s*([A-F])\s*[/:]?\s*0*(\d{1,2})(?!\d)/.exec(String(category || '').toUpperCase());
    return match ? `${match[1]}${Number(match[2])}` : '';
  }

  function omiQuoteTypeCode(quote) {
    const raw = String((quote && quote.cod_tipologia) ?? '').trim();
    const numeric = Number(raw);
    if (raw && Number.isInteger(numeric) && numeric > 0) return numeric;
    const label = String((quote && quote.tipologia) || raw).normalize('NFD')
      .replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/[^a-z0-9]+/g, ' ').trim();
    return OMI_TYPOLOGY_CODE_BY_LABEL.get(label) ?? null;
  }

  function cadastralNumber(value) {
    if (value && typeof value === 'object') value = value._text;
    if (typeof value === 'number') return Number.isFinite(value) ? value : null;
    let text = String(value ?? '').trim().replace(/\s/g, '');
    if (!text) return null;
    if (text.includes(',')) {
      text = text.includes('.') && text.lastIndexOf(',') < text.lastIndexOf('.')
        ? text.replace(/,/g, '')
        : text.replace(/\./g, '').replace(',', '.');
    } else if ((text.match(/\./g) || []).length > 1 || /\.\d{3}$/.test(text)) {
      text = text.replace(/\./g, '');
    }
    const number = Number(text);
    return Number.isFinite(number) ? number : null;
  }

  function omiUnitArea(unit) {
    const recordedArea = cadastralNumber(unit && unit.area);
    if (recordedArea !== null && recordedArea >= 0) {
      return recordedArea > 0
        ? { value: recordedArea, source: 'cadastral surface', formula: `${formatNumber(recordedArea, 1)} m² cadastral surface` }
        : { value: null, source: 'cadastral surface', formula: '' };
    }

    let raw = unit && unit.consistency;
    if (Array.isArray(raw)) raw = raw[0];
    let amount = null;
    let measure = '';
    if (raw && typeof raw === 'object') {
      amount = raw.value ?? raw.Valore ?? raw.valore ?? raw._text;
      measure = raw.unit ?? raw.Unita ?? raw.unita ?? '';
    } else if (typeof raw === 'string') {
      const match = raw.trim().match(/^([\d.,]+)\s*(m(?:2|²)|mq|vani?(?:\s+catastali)?)$/i);
      if (match) [, amount, measure] = match;
    }
    const number = cadastralNumber(amount);
    const normalizedMeasure = String(measure).trim().toLowerCase().replace(/²/g, '2').replace(/\s/g, '');
    if (number !== null && number > 0 && ['m2', 'mq'].includes(normalizedMeasure)) {
      return { value: number, source: 'consistency in m²', formula: `${formatNumber(number, 1)} m² consistency proxy`, proxy: true };
    }
    if (number !== null && number > 0 && normalizedMeasure.startsWith('van')) {
      const category = normalizeOmiCategory(unit && (unit.category || unit.building_type));
      const mean = OMI_CATEGORY_MEANS_2012[category];
      if (mean) {
        const sqmPerRoom = mean[0] / mean[1];
        const area = number * sqmPerRoom;
        return {
          value: area,
          source: 'estimated from cadastral rooms',
          formula: `${formatNumber(number, 1)} vani × ${formatNumber(sqmPerRoom, 1)} m²/vano ≈ ${formatNumber(area, 1)} m²`,
          proxy: true,
        };
      }
    }
    return { value: null, source: '', formula: '' };
  }

  function selectOmiQuoteForCategory(quotes, category) {
    const candidates = OMI_TYPOLOGY_BY_CATEGORY[normalizeOmiCategory(category)] || [];
    if (!candidates.length) return { quote: null, reason: 'Cadastral category has no matching OMI typology.' };
    let ambiguous = false;
    for (const code of candidates) {
      const rows = (quotes || []).filter((quote) => omiQuoteTypeCode(quote) === code);
      if (!rows.length) continue;
      const prevalent = rows.filter((quote) => String(quote.stato_prevalente || '').trim().toUpperCase() === 'P');
      const normal = rows.filter((quote) => String(quote.stato_conservazione || '').trim().toUpperCase() === 'NORMALE');
      const chosen = prevalent.length ? prevalent : normal;
      if (chosen.length === 1) return { quote: chosen[0], reason: '' };
      ambiguous = true;
    }
    return ambiguous
      ? { quote: null, reason: 'OMI condition is ambiguous for this typology.' }
      : { quote: null, reason: 'No OMI quote matches this cadastral category in the selected zone.' };
  }

  function omiQuoteRate(quote) {
    const min = toNumber(quote && quote.prezzo_min);
    const max = toNumber(quote && quote.prezzo_max);
    return min !== null && max !== null && min >= 0 && max >= min
      ? { min, max, mid: (min + max) / 2 }
      : null;
  }

  function omiMunicipalityQuoteRange(quotes, category) {
    const byZone = new Map();
    (quotes || []).forEach((quote) => {
      const zone = String(quote.zona || '').trim().toUpperCase();
      if (!zone) return;
      if (!byZone.has(zone)) byZone.set(zone, []);
      byZone.get(zone).push(quote);
    });
    const ranges = [];
    for (const [zone, zoneQuotes] of byZone) {
      const selected = selectOmiQuoteForCategory(zoneQuotes, category).quote;
      const rate = omiQuoteRate(selected);
      if (rate) ranges.push({ zone, ...rate, quote: selected, code: omiQuoteTypeCode(selected) ?? selected.cod_tipologia });
    }
    if (!ranges.length) return { range: null, reason: 'No matching OMI quotes are available in the municipality.' };
    const codes = new Map();
    ranges.forEach((item) => {
      const code = String(omiQuoteTypeCode(item.quote) ?? item.code);
      codes.set(code, (codes.get(code) || 0) + 1);
    });
    const preferred = OMI_TYPOLOGY_BY_CATEGORY[normalizeOmiCategory(category)] || [];
    const code = [...codes.keys()].sort((a, b) =>
      codes.get(b) - codes.get(a)
      || (preferred.indexOf(Number(a)) < 0 ? Number.MAX_SAFE_INTEGER : preferred.indexOf(Number(a)))
        - (preferred.indexOf(Number(b)) < 0 ? Number.MAX_SAFE_INTEGER : preferred.indexOf(Number(b)))
      || Number(a) - Number(b))[0];
    return {
      range: {
        min: Math.min(...ranges.map((item) => item.min)),
        max: Math.max(...ranges.map((item) => item.max)),
        mid: median(ranges.map((item) => item.mid)),
        zone_count: ranges.length,
        cod_tipologia: code,
      },
      reason: '',
    };
  }

  function estimateOmiUnit(unit, quotes, zoneMatch) {
    const category = unit && (unit.category || unit.building_type);
    if (!category) return { value: null, area: { value: null, source: '', formula: '' }, reason: 'Cadastral category is missing.' };
    if (!(OMI_TYPOLOGY_BY_CATEGORY[normalizeOmiCategory(category)] || []).length) {
      return { value: null, area: { value: null, source: '', formula: '' }, reason: 'Cadastral category has no matching OMI typology.' };
    }
    const area = omiUnitArea(unit || {});
    if (area.value === null) return { value: null, area, reason: 'No usable building surface is available.' };
    const detectedZone = zoneMatch && zoneMatch.matched ? String(zoneMatch.zone || '').trim().toUpperCase() : '';
    let selectedQuote = null;
    let rate = null;
    let zoneCount = 0;
    if (detectedZone) {
      const selected = selectOmiQuoteForCategory(
        (quotes || []).filter((quote) => String(quote.zona || '').trim().toUpperCase() === detectedZone), category,
      );
      selectedQuote = selected.quote;
      rate = omiQuoteRate(selectedQuote);
      if (!selectedQuote) return { value: null, area, reason: selected.reason, zone: detectedZone };
      if (!rate) return { value: null, area, reason: 'The selected OMI quote has no valid sale interval.', zone: detectedZone };
    } else {
      const selected = omiMunicipalityQuoteRange(quotes, category);
      rate = selected.range;
      if (!rate) return { value: null, area, reason: selected.reason };
      zoneCount = rate.zone_count;
    }
    return {
      area,
      quote: selectedQuote,
      zone: detectedZone || '',
      zone_count: zoneCount,
      municipality_wide: !detectedZone,
      price_min: rate.min,
      price_max: rate.max,
      price_mid: rate.mid,
      value_min: area.value * rate.min,
      value_max: area.value * rate.max,
      value_estimate: area.value * rate.mid,
      reason: '',
    };
  }

  function estimateOmiUnits(units, quotes, zoneMatch) {
    const estimates = (units || []).map((unit) => estimateOmiUnit(unit, quotes, zoneMatch));
    const valued = estimates.filter((item) => item.value_min !== undefined);
    return {
      estimates,
      unit_count: estimates.length,
      valued_unit_count: valued.length,
      value_min: valued.reduce((sum, item) => sum + item.value_min, 0),
      value_max: valued.reduce((sum, item) => sum + item.value_max, 0),
      value_estimate: valued.reduce((sum, item) => sum + item.value_estimate, 0),
    };
  }

  function omiQuoteTypeKey(quote) {
    const code = String((quote && quote.cod_tipologia) ?? '').trim().toUpperCase();
    if (code && code !== '0') return `code:${code}`;
    const name = String((quote && quote.tipologia) ?? '').trim().toLocaleLowerCase();
    return name && name !== '0' ? `name:${name}` : null;
  }

  /**
   * Municipal median for the selected quote's type, condition and semester.
   * The one-argument form remains for legacy callers; the current panel always
   * supplies the selected quote so unlike categories are never benchmarked.
   */
  function quoteBenchmark(quotes, selectedQuote) {
    if (!selectedQuote) {
      const midpoint = median(quotes.map(quoteMidpoint));
      if (midpoint === null) return null;
      const years = quotes.map((quote) => toNumber(quote.anno)).filter((year) => year !== null);
      return { label: 'median of the comune quotes', value: midpoint, unit: '€/m²', year: years.length ? Math.max(...years) : null };
    }
    const typeKey = omiQuoteTypeKey(selectedQuote);
    const period = omiQuotePeriod(selectedQuote);
    if (!typeKey || !period) return null;
    const condition = String(selectedQuote.stato_conservazione ?? '').trim().toUpperCase();
    const zones = new Set();
    const comparable = [];
    for (const quote of quotes || []) {
      const zone = String((quote && quote.zona) ?? '').trim().toUpperCase();
      if (!zone || zones.has(zone)
        || omiQuoteTypeKey(quote) !== typeKey
        || String(quote.stato_conservazione ?? '').trim().toUpperCase() !== condition
        || omiQuotePeriod(quote) !== period) continue;
      const value = quoteMidpoint(quote);
      if (value === null) continue;
      zones.add(zone);
      comparable.push(value);
    }
    if (comparable.length < 2) return null;
    const midpoint = median(comparable);
    if (midpoint === null) return null;
    return {
      label: 'Comune OMI median, same type and condition',
      value: midpoint,
      unit: '€/m²',
      year: period.replace('-', ' '),
      comparison_count: comparable.length,
    };
  }

  /**
   * Sale-price history for one quote's conservation state: last ``limit``
   * semesters as points {label, min, max, mid}, plus the change over the span.
   */
  function omiHistorySeries(history, selectedQuote, limit = 24) {
    const state = selectedQuote && selectedQuote.stato_conservazione;
    const rows = (history || []).filter((row) => {
      const min = toNumber(row.prezzo_min);
      const max = toNumber(row.prezzo_max);
      const sameState = !state || !row.stato_conservazione
        || String(row.stato_conservazione).trim().toUpperCase() === String(state).trim().toUpperCase();
      return sameState && min !== null && max !== null;
    }).slice(-limit);
    const points = rows.map((row) => {
      const min = Number(row.prezzo_min);
      const max = Number(row.prezzo_max);
      return { label: `${row.anno} S${row.semestre}`, min, max, mid: (min + max) / 2 };
    });
    const rentPoints = rows.map((row) => {
      const min = toNumber(row.locazione_min);
      const max = toNumber(row.locazione_max);
      return min === null || max === null ? null : {
        label: `${row.anno} S${row.semestre}`, min, max, mid: (min + max) / 2,
      };
    }).filter(Boolean);
    const first = points[0];
    const last = points[points.length - 1];
    const change = first && last && first.mid ? ((last.mid - first.mid) / first.mid) * 100 : null;
    return { points, rentPoints, change, first, last };
  }

  /** Inline SVG: min..max band with the midpoint line. ``series`` from omiHistorySeries. */
  function historyChartSvg(series, ariaLabel) {
    const points = series && series.points;
    if (!points || !points.length) return '';
    const width = 320; const height = 96; const padX = 8; const padY = 10;
    const low = Math.min(...points.map((point) => point.min));
    const high = Math.max(...points.map((point) => point.max));
    const span = high - low;
    const x = (index) => padX + (points.length === 1 ? (width - padX * 2) / 2 : index * (width - padX * 2) / (points.length - 1));
    const y = (value) => height - padY - (span === 0 ? 0.5 : (value - low) / span) * (height - padY * 2);
    const upper = points.map((point, index) => `${x(index).toFixed(1)},${y(point.max).toFixed(1)}`);
    const lower = points.map((point, index) => `${x(index).toFixed(1)},${y(point.min).toFixed(1)}`).reverse();
    const line = points.map((point, index) => `${x(index).toFixed(1)},${y(point.mid).toFixed(1)}`).join(' ');
    const rentPoints = series.rentPoints || [];
    const rentLow = rentPoints.length ? Math.min(...rentPoints.map((point) => point.min)) : null;
    const rentHigh = rentPoints.length ? Math.max(...rentPoints.map((point) => point.max)) : null;
    const rentSpan = rentLow === null ? null : rentHigh - rentLow;
    const rentY = (value) => height - padY - (rentSpan === 0 ? 0.5 : (value - rentLow) / rentSpan) * (height - padY * 2);
    const rentLine = rentPoints.map((point, index) => {
      const pointIndex = points.findIndex((sale) => sale.label === point.label);
      return pointIndex < 0 ? null : `${x(pointIndex).toFixed(1)},${rentY(point.mid).toFixed(1)}`;
    }).filter(Boolean).join(' ');
    const lastIndex = points.length - 1;
    return `<svg class="parcel-chart parcel-history-chart" viewBox="0 0 ${width} ${height}" role="img" aria-label="${escapeHtml(ariaLabel || '')}">`
      + `<polygon class="parcel-chart-band" points="${upper.concat(lower).join(' ')}"></polygon>`
      + `<polyline class="parcel-chart-line" points="${line}" fill="none" vector-effect="non-scaling-stroke"></polyline>`
      + (rentLine ? `<polyline class="parcel-history-rent-line" points="${rentLine}" fill="none" vector-effect="non-scaling-stroke"></polyline>` : '')
      + `<circle class="parcel-chart-dot" cx="${x(lastIndex).toFixed(1)}" cy="${y(points[lastIndex].mid).toFixed(1)}" r="3.5"></circle>`
      + '</svg>';
  }

  // ---- Census, income, risk, bulletin --------------------------------------

  /** Section summary: counts and ratios from an ISTAT census-section feature. */
  function censusSummary(feature, metadata, fallbackBenchmark) {
    const props = feature && feature.properties;
    if (!props) return null;
    const population = toNumber(props.p1 ?? props.pop21);
    const area = toNumber(props.area_sqm ?? props.area_m2 ?? props.shape_area);
    const density = area !== null && area > 0 && population !== null ? population / (area / 1e6) : null;
    const benchmark = (metadata && metadata.benchmarks && metadata.benchmarks.population_density_per_km2) || fallbackBenchmark || null;
    return {
      section: props.sez21_id || null,
      population,
      density,
      households: toNumber(props.pf1 ?? props.fam21),
      dwellings: toNumber(props.a8 ?? props.abi21),
      buildings: toNumber(props.e3 ?? props.edi21),
      ratios: props.ratios || {},
      benchmark,
    };
  }

  function censusDistribution(properties, denominatorKey, columns) {
    if (!properties || typeof properties !== 'object') return null;
    const denominator = toNumber(properties[denominatorKey]);
    if (denominator === null || denominator <= 0) return null;
    const items = columns.map(([label, key]) => ({ label, count: toNumber(properties[key]) }));
    if (items.some((item) => item.count === null || item.count < 0)) return null;
    const total = items.reduce((sum, item) => sum + item.count, 0);
    if (Math.abs(total - denominator) > 0.5) return null;
    return items.map((item) => ({ ...item, share: item.count / denominator }));
  }

  /** Complete education distribution from ISTAT 2021 counts, or null if incomplete. */
  function censusEducationDistribution(properties) {
    return censusDistribution(properties, 'p83', [
      ['No qualification', 'p86'],
      ['Primary', 'p87'],
      ['Lower secondary', 'p88'],
      ['Upper secondary or vocational', 'p89'],
      ['Tertiary', 'p90'],
    ]);
  }

  /** Complete household-size distribution from ISTAT 2021 counts, or null if incomplete. */
  function censusHouseholdSizeDistribution(properties) {
    return censusDistribution(properties, 'pf1', [
      ['1 person', 'pf3'],
      ['2 people', 'pf4'],
      ['3 people', 'pf5'],
      ['4 people', 'pf6'],
      ['5 people', 'pf7'],
      ['6 or more people', 'pf8'],
    ]);
  }

  /** Census 2021 sex totals and 5-year age groups, or null when fields are absent. */
  function censusDemographics(feature) {
    const props = feature && feature.properties;
    if (!props) return null;
    const total = toNumber(props.p1 ?? props.pop21);
    const male = toNumber(props.p2);
    const female = toNumber(props.p3);
    if (total === null || total <= 0 || male === null || female === null) return null;
    const columns = [
      ['Under 5', 'p14', 'p30', 'p67'],
      ['5–9', 'p15', 'p31', 'p68'],
      ['10–14', 'p16', 'p32', 'p69'],
      ['15–19', 'p17', 'p33', 'p70'],
      ['20–24', 'p18', 'p34', 'p71'],
      ['25–29', 'p19', 'p35', 'p72'],
      ['30–34', 'p20', 'p36', 'p73'],
      ['35–39', 'p21', 'p37', 'p74'],
      ['40–44', 'p22', 'p38', 'p75'],
      ['45–49', 'p23', 'p39', 'p76'],
      ['50–54', 'p24', 'p40', 'p77'],
      ['55–59', 'p25', 'p41', 'p78'],
      ['60–64', 'p26', 'p42', 'p79'],
      ['65–69', 'p27', 'p43', 'p80'],
      ['70–74', 'p28', 'p44', 'p81'],
      ['75+', 'p29', 'p45', 'p82'],
    ];
    const ageGroups = columns.map(([label, all, maleKey, femaleKey]) => ({
      label,
      total: toNumber(props[all]),
      male: toNumber(props[maleKey]),
      female: toNumber(props[femaleKey]),
    }));
    if (ageGroups.some((group) => group.total === null || group.male === null || group.female === null)) return null;
    if (!ageGroups.some((group) => group.total > 0)) return null;
    return { total, male, female, ageGroups };
  }

  const BRACKET_PREFIX = { over: '> ', under: '< ', le: '≤ ' };

  /** ``10_15k`` → ``10–15 k€``, ``over_120k`` → ``> 120 k€``, ``le_0`` → ``≤ 0``. */
  function incomeBracketLabel(raw) {
    let text = String(raw ?? '');
    for (const [prefix, symbol] of Object.entries(BRACKET_PREFIX)) {
      if (text.startsWith(`${prefix}_`)) {
        text = symbol + text.slice(prefix.length + 1);
        break;
      }
    }
    text = text.replaceAll('_', '–');
    return text.endsWith('k') ? `${text.slice(0, -1)} k€` : text;
  }

  /** Income-bracket rows {label, pct (0..100 or null)}. */
  function incomeBracketRows(distribution) {
    return (distribution || []).map((row) => {
      const pct = toNumber(row.pct);
      return { label: incomeBracketLabel(row.bracket), pct: pct === null ? null : Math.max(0, Math.min(100, pct)) };
    });
  }

  /** 'high' (>= 5 %), 'medium' (>= 1 %), 'low', or 'unknown' for a hazard-area share. */
  function riskLevel(pct) {
    const value = toNumber(pct);
    if (value === null) return 'unknown';
    if (value >= 5) return 'high';
    if (value >= 1) return 'medium';
    return 'low';
  }

  const HAZARD_RANK = { low: 1, medium: 2, high: 3 };

  /**
   * Highest class of the municipal flood (P3) and landslide (P4) area shares.
   * It is a worst-of reading, not a weighted score: a share that is not
   * reported is skipped and never counted as low. ``null`` when neither is known.
   */
  function hydroHazardSummary(hydrogeological) {
    const hydro = hydrogeological || {};
    const shares = [
      ['flood', hydro.flood && hydro.flood.area_pct && hydro.flood.area_pct.P3_high_probability],
      ['landslide', hydro.landslide && hydro.landslide.area_pct && hydro.landslide.area_pct.P4_very_high],
    ].map(([key, raw]) => ({ key, pct: toNumber(raw) }))
      .filter((share) => share.pct !== null)
      .map((share) => ({ ...share, level: riskLevel(share.pct) }));
    if (!shares.length) return null;
    // Highest class wins; within the same class the larger share is reported.
    const top = shares.reduce((best, share) => {
      const diff = HAZARD_RANK[share.level] - HAZARD_RANK[best.level];
      return diff > 0 || (diff === 0 && share.pct > best.pct) ? share : best;
    });
    return { level: top.level, pct: top.pct, driver: top.key, assessed: shares.map((share) => share.key) };
  }

  function seismicLabel(zone, tr) {
    const key = { 1: 'Zone 1 (high seismicity)', 4: 'Zone 4 (low seismicity)' }[zone];
    return key ? translate(tr, key) : translate(tr, 'Zone {n}', { n: zone });
  }

  /** Alert level from a Protezione Civile description: red, orange, yellow or none. */
  function bulletinSeverity(description) {
    const text = String(description || '').toUpperCase();
    if (text.includes('ROSSA')) return 'red';
    if (text.includes('ARANCIONE')) return 'orange';
    if (text.includes('GIALLA')) return 'yellow';
    return 'none';
  }

  function foldName(name) {
    return String(name || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
  }

  // Quality-of-life highlights shown before the full indicator tables. The
  // list is editorial: price and rent context first, then people and place.
  // Patterns are matched against accent-folded indicator names.
  const QUALITY_HIGHLIGHT_PATTERNS = [
    'prezzo medio di vendita', 'canoni medi di locazione', 'mensilita di stipendio',
    'reddito disponibile', 'tasso di occupazione', 'indice di criminalita',
    'qualita dell\'aria', 'speranza di vita', 'raccolta differenziata', 'ecosistema urbano',
  ];

  /** Newest non-COVID numeric value of a quality-of-life indicator, or null. */
  function latestIndicatorValue(indicator) {
    let best = null;
    Object.entries((indicator && indicator.values) || {}).forEach(([label, item]) => {
      const value = toNumber(item && item.value);
      const year = Number.parseInt(label, 10);
      if (value === null || !Number.isFinite(year) || /covid/i.test(label)) return;
      if (!best || year > best.year) {
        best = { year, value, unit: (item && item.unit) || (indicator && indicator.unit) || null };
      }
    });
    return best;
  }

  /**
   * Up to ``limit`` curated indicators from the clustered quality-of-life
   * payload, each with its newest value and year. The same indicator name
   * recurs across clusters with different units, so the newest entry wins and
   * its own unit travels with it. The COVID supplement is never a highlight.
   */
  function qualityHighlights(clusters, limit = 8) {
    const entries = [];
    (clusters || []).forEach((cluster) => {
      if (/covid/i.test(String((cluster && (cluster.key || cluster.label)) || ''))) return;
      ((cluster && cluster.indicators) || []).forEach((indicator) => {
        const latest = latestIndicatorValue(indicator);
        const name = String((indicator && indicator.name) || '').trim();
        if (latest && name) entries.push({ name, folded: foldName(name).replace(/\s+/g, ' '), ...latest });
      });
    });
    const picked = [];
    QUALITY_HIGHLIGHT_PATTERNS.forEach((pattern) => {
      if (picked.length >= limit) return;
      const match = entries
        .filter((entry) => entry.folded.includes(pattern) && !picked.includes(entry))
        .reduce((best, entry) => (!best || entry.year > best.year ? entry : best), null);
      if (match) picked.push(match);
    });
    return picked.map(({ name, year, value, unit }) => ({ name, year, value, unit }));
  }

  /** Bulletin zone properties whose comuni list contains ``muniName``, or null. */
  function findBulletinZone(bulletin, muniName) {
    const objects = bulletin && bulletin.today_zones && bulletin.today_zones.objects;
    if (!objects || !muniName) return null;
    const target = foldName(muniName);
    for (const object of Object.values(objects)) {
      for (const geometry of (object.geometries || [])) {
        const comuni = (geometry.properties && geometry.properties.Comuni) || [];
        if (comuni.some((name) => foldName(name) === target)) return geometry.properties;
      }
    }
    return null;
  }

  function feedRefreshValue(data) {
    if (!data) return null;
    for (const key of ['feed_refreshed_at', 'last_refreshed_at', 'refreshed_at', 'source_refreshed_at', 'feed_updated_at',
      'source_updated_at', 'updated_at', 'fetched_at', 'generated_at', 'issued_at', 'published_at']) {
      if (data[key]) return data[key];
    }
    return null;
  }

  function parseFireObservationTime(detection) {
    const explicit = detection && (detection.observed_at || detection.observation_time || detection.detected_at || detection.timestamp);
    const explicitDate = parseDateTime(explicit);
    if (explicitDate) return explicitDate;
    const day = detection && detection.acq_date;
    if (!day) return null;
    const time = String((detection && detection.acq_time) || '').replace(/\D/g, '').padStart(4, '0').slice(0, 4);
    return /^\d{4}$/.test(time)
      ? parseDateTime(`${day}T${time.slice(0, 2)}:${time.slice(2)}:00Z`)
      : parseDateTime(`${day}T00:00:00Z`);
  }

  function indicatorLabel(code) {
    return String(code || '').replace(/[_-]+/g, ' ').replace(/\s+/g, ' ').trim().toLowerCase()
      .replace(/(^|\s)\p{L}/gu, (letter) => letter.toUpperCase());
  }

  // ---- Records ---------------------------------------------------------------

  const HIDDEN_RECORD_KEYS = new Set(['documento', 'pdf', 'base64', 'content_base64']);

  /** Flatten a nested record to [label, value] rows, skipping binary payloads. */
  function flattenValues(value, prefix = '', rows = [], limit = 14) {
    if (rows.length >= limit || !isPresent(value)) return rows;
    if (Array.isArray(value)) {
      value.slice(0, 6).forEach((item, index) => flattenValues(item, `${prefix}[${index + 1}]`, rows, limit));
      return rows;
    }
    if (typeof value === 'object') {
      Object.entries(value).forEach(([key, item]) => {
        if (!HIDDEN_RECORD_KEYS.has(key.toLowerCase())) flattenValues(item, prefix ? `${prefix} · ${key}` : key, rows, limit);
      });
      return rows;
    }
    rows.push([prefix || 'Value', String(value)]);
    return rows;
  }

  /** Only http(s) URLs are ever rendered as links. */
  function safeHttpUrl(value) {
    try {
      const url = new URL(String(value));
      return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : null;
    } catch (_) {
      return null;
    }
  }

  // ---- Provenance ------------------------------------------------------------

  /**
   * Provenance footer for one envelope block (or any object carrying the same
   * fields). Modelled values are flagged and missing metadata is left out
   * rather than invented.
   */
  // Identifiers that are meaningful to operators but not to people reading a parcel:
  // ``veneto__particelle``, ``sister.v_sister_property_by_cadastral_parcel.address``,
  // ``omi-gross-rental-yield-v1``.
  const TECHNICAL_TOKEN = /\b[a-z0-9]+__[a-z0-9_]+\b|\b[a-z][a-z0-9]*\.[a-z0-9]*_[a-z0-9_.]*\b|\b[a-z0-9]+(?:_[a-z0-9]+)+\b|\b[a-z0-9]+(?:-[a-z0-9]+)+-v\d+\b/gi;
  const SOURCE_FALLBACKS = [
    [/sister/i, 'SISTER property register'],
    [/modelview|pvp/i, 'PVP public auctions portal'],
    [/opendata|cadastral_queries/i, 'Agenzia delle Entrate OpenData'],
    [/particelle|parcel/i, 'Agenzia delle Entrate cadastral parcels'],
    [/municipality_profile|municipal/i, 'Municipal profile'],
  ];

  /**
   * Split a provenance ``source`` into a name people can read and the
   * technical identifiers that were removed from it.
   */
  function friendlySource(source) {
    const technical = [];
    if (!isPresent(source)) return { label: '', technical };
    const parts = String(source).split(';').map((part) => {
      let text = part
        .replace(/(?:\s*\bvia\s+(?:aecs4u-stats|asyncpg|PostgreSQL))+(?:\s+PostgreSQL)?/gi, '')
        .replace(/\baecs4u-stats\s+(?:PostgreSQL\s+)?/gi, '')
        .replace(/\bPostgreSQL\b\s*/g, '');
      const original = text;
      text = text.replace(TECHNICAL_TOKEN, (token) => { technical.push(token); return ''; })
        .replace(/\s*[·,]\s*(?=[·,]|$)/g, '').replace(/\s{2,}/g, ' ').replace(/^[\s·,]+|[\s·,]+$/g, '');
      if (!text && original.trim()) {
        const fallback = SOURCE_FALLBACKS.find(([pattern]) => pattern.test(original));
        text = fallback ? fallback[1] : 'Reference dataset';
      }
      return text;
    }).filter(Boolean);
    return { label: [...new Set(parts)].join('; '), technical: [...new Set(technical)] };
  }

  function blockMetadataHtml(block, tr) {
    if (!block) return '';
    const chips = [];
    const confidence = formatConfidence(block.confidence);
    if (confidence) chips.push([translate(tr, 'Confidence'), confidence]);
    if (block.spatial_resolution) chips.push([translate(tr, 'Resolution'), translate(tr, block.spatial_resolution)]);
    if (toNumber(block.spatial_resolution_m) !== null) chips.push([translate(tr, 'Resolution'), `${formatNumber(block.spatial_resolution_m)} m`]);
    if (block.updated_at) chips.push([translate(tr, 'Last updated'), block.updated_at]);
    const source = friendlySource(block.source);
    // Version strings people can read ("MPS04", "solar-2026") stay in view; database and model
    // identifiers (``veneto__particelle``, ``omi-gross-rental-yield-v1``) go behind the disclosure.
    const isTechnical = (value) => { TECHNICAL_TOKEN.lastIndex = 0; return TECHNICAL_TOKEN.test(String(value)); };
    const provenance = [];
    const technicalLines = [];
    [
      ['Dataset', block.dataset_version], ['Model', block.model_version], ['Match', block.match_method],
    ].forEach(([label, value]) => {
      if (!isPresent(value)) return;
      (isTechnical(value) ? technicalLines : provenance).push(`${translate(tr, label)}: ${label === 'Match' ? translate(tr, value) : value}`);
    });
    if (block.source && source.label !== String(block.source)) technicalLines.unshift(`${translate(tr, 'Source')}: ${block.source}`);
    const benchmarks = Object.values(block.benchmarks || {}).filter((benchmark) => benchmark && isPresent(benchmark.value));
    if (!chips.length && !benchmarks.length && !block.source && !provenance.length && !technicalLines.length) return '';
    const chipHtml = chips.length
      ? `<div class="parcel-block-chips">${chips.map(([label, value]) => `<span><strong>${escapeHtml(label)}</strong> ${escapeHtml(value)}</span>`).join('')}</div>`
      : '';
    const benchmarkHtml = benchmarks.length
      ? `<div class="parcel-block-benchmarks">${benchmarks.map((benchmark) => `<span>${escapeHtml(translate(tr, 'Benchmark'))} ${escapeHtml([benchmark.label || '', benchmark.year || ''].filter(Boolean).join(' '))}: <strong>${escapeHtml(benchmark.value)} ${escapeHtml(benchmark.unit || '')}</strong></span>`).join('')}</div>`
      : '';
    const sourceText = [source.label ? `${translate(tr, 'Source')}: ${translate(tr, source.label)}` : '', ...provenance].filter(Boolean).join(' · ');
    const sourceHtml = escapeHtml(sourceText);
    const technicalHtml = technicalLines.length
      ? `<details class="parcel-technical"><summary>${escapeHtml(translate(tr, 'Technical details'))}</summary><p>${technicalLines.map(escapeHtml).join('<br>')}</p></details>`
      : '';
    return `${chipHtml}${benchmarkHtml}${sourceHtml ? `<p class="parcel-block-provenance">${sourceHtml}</p>` : ''}${technicalHtml}`;
  }

  // Unnumbered public-domain parcels in the cadastral extract (``STRADA297``, ``ACQUA12``).
  const PUBLIC_DOMAIN_PARCEL = /^(STRADA|STRADE|FERROVIA|ACQUA|ACQUE|FIUME|TORRENTE|CANALE)\d*$/i;

  /** ``'road'`` or ``'water'`` for public-domain parcels; null for ordinary numbered parcels. */
  function publicDomainKind(props) {
    const value = props && (props.parcel ?? props.parcel_number ?? props.particella);
    const match = PUBLIC_DOMAIN_PARCEL.exec(String(value ?? '').trim());
    if (!match) return null;
    return /^(STRADA|STRADE|FERROVIA)$/i.test(match[1]) ? 'road' : 'water';
  }

  return {
    publicDomainKind, friendlySource, escapeHtml, isPresent, toNumber, translate,
    formatNumber, formatRatio, formatCurrency, formatArea, formatConfidence,
    parseDateTime, formatDateTime, relativeAge, median,
    cadastralCodeOf, parcelAreaSqm, centroidOf, referenceParts,
    validOmiQuotes, quoteMidpoint, estimateOmiRange, defaultEstimateArea, quoteBenchmark,
    omiConditionLabel, omiTypologyLabel, omiQuoteLabel, omiQuotesLackPeriod, omiQuotePeriod,
    omiUnitArea, selectOmiQuoteForCategory, omiMunicipalityQuoteRange, estimateOmiUnit, estimateOmiUnits,
    omiHistorySeries, historyChartSvg,
    censusSummary, censusDemographics, censusEducationDistribution, censusHouseholdSizeDistribution,
    incomeBracketLabel, incomeBracketRows, riskLevel, hydroHazardSummary, qualityHighlights, seismicLabel, bulletinSeverity,
    foldName, findBulletinZone, feedRefreshValue, parseFireObservationTime, indicatorLabel,
    flattenValues, safeHttpUrl, blockMetadataHtml,
  };
}));
