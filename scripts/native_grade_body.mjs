// Lossless native-grade comparison. Never infer grading from parser defaults.
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import zlib from 'node:zlib';
import { fileURLToPath } from 'node:url';

// Keep length-delimited values opaque unless their exact native container is
// selected below. Correctors, LUTs, curves, OFX and unknown fields stay bytewise.
export function fields(buffer) {
  let cursor = 0;
  function varint() {
    let result = 0n;
    for (let shift = 0n; shift < 70n; shift += 7n) {
      if (cursor >= buffer.length) throw new Error('Truncated native grade varint');
      const byte = buffer[cursor++];
      if (shift === 63n && byte > 1) throw new Error('Native grade varint overflow');
      result |= BigInt(byte & 127) << shift;
      if (!(byte & 128)) return result;
    }
    throw new Error('Native grade varint overflow');
  }
  const result = [];
  while (cursor < buffer.length) {
    const tag = varint(), number = Number(tag >> 3n), wire = Number(tag & 7n);
    if (number < 1 || number > 0x1fffffff) throw new Error('Invalid native grade field');
    let value;
    if (wire === 0) value = varint().toString();
    else {
      const size = wire === 1 ? 8 : wire === 5 ? 4 : wire === 2 ? Number(varint()) : -1;
      if (size < 0 || !Number.isSafeInteger(size) || cursor + size > buffer.length)
        throw new Error('Truncated or unsupported native grade field');
      value = buffer.subarray(cursor, cursor + size).toString('hex');
      cursor += size;
    }
    result.push([number, wire, value]);
  }
  return result;
}

const message = hex => fields(Buffer.from(hex, 'hex'));
const scalar = (number, value) => [number, 0, String(value)];
const bytes = (number, value) => [number, 2, value];
const equal = (a, b) => JSON.stringify(a) === JSON.stringify(b);
const withoutSaveTime = value => value.map(row => row[0] === 12 && row[1] === 0
  ? [12, 0, 'native-save-time'] : row);
const TIME = [12, 0, 'native-save-time'];
const TOOLS = '0a0a08818080800c12021002';
const neutralNode = active => [scalar(1, 2), scalar(2, active), scalar(4, 190), scalar(5, 180),
  scalar(7, 1), scalar(8, 44), bytes(9, '12050304050612'), bytes(10, TOOLS), TIME];
const neutralViewer = [scalar(4, 190), scalar(5, 180), scalar(7, 1), scalar(8, 84),
  bytes(9, '120106'), bytes(10, TOOLS), TIME];

export function canonicalPayload(payload) {
  const root = fields(payload);
  const headers = root.filter(row => row[0] === 1 && row[1] === 2);
  if (headers.length !== 1) return ['opaque-native-payload', payload.toString('hex')];
  const header = message(headers[0][2]);
  const normalizedHeader = withoutSaveTime(header).map(row => row[0] === 7 && row[1] === 2
    ? [7, 2, withoutSaveTime(message(row[2]))] : row);
  const normalizedRoot = root.map(row => row === headers[0] ? [1, 2, normalizedHeader]
    : row[0] === 3 && row[1] === 2 ? [3, 2, withoutSaveTime(message(row[2]))] : row);

  // Complete, observed Resolve 21 empty-grade encodings. Require the
  // entire scaffold, not nodeHasAdjustments or a default-valued parameter list.
  // The format/active-node flags below are confined to these exact templates.
  const dimensions = header.filter(row => row[0] === 3 && row[1] === 2);
  if (dimensions.length === 1) {
    const geometry = dimensions[0];
    const emptyHeader = [scalar(2, 1), geometry, TIME];
    const emptyRoot = [[1, 2, emptyHeader], scalar(2, 1), [4, 0, 'native-save-time']];
    const oldRoot = normalizedRoot.map(row => row[0] === 4 && row[1] === 0
      ? [4, 0, 'native-save-time'] : row);
    if (equal(oldRoot, emptyRoot)) return ['native-identity-grade', geometry];
    // DRT import also emits the active neutral node with header F11=1.
    // Its complete tools/viewer scaffold is observed in the actual submitted
    // DRT and imported DRP, with 30 unchanged-frame RGB comparisons. F11 is
    // not removed from arbitrary grades, and any extra field stays opaque.
    for (const [active, imported] of [[1, false], [4294967295, true], [1, true]]) {
      const expandedHeader = [scalar(1, 2), scalar(2, 1), geometry,
        [7, 2, neutralNode(active)],
        bytes(9, '080210501a080802104018022002'), bytes(10, '080310401a080803104018032002'),
        ...(imported ? [scalar(11, 1)] : []), TIME];
      if (equal(normalizedRoot, [[1, 2, expandedHeader], [3, 2, neutralViewer]]))
        return ['native-identity-grade', geometry];
    }
  }
  // All unrecognized fields and every tool payload remain in this result.
  return ['native-grade-wire-content', normalizedRoot];
}

export function canonicalBody(hex, decompress) {
  if (!/^(80|81)(?:[a-fA-F0-9]{2})+$/.test(hex)) throw new Error('Invalid native grade Body');
  const body = Buffer.from(hex, 'hex');
  return canonicalPayload(body[0] === 0x80 ? body.subarray(1) : Buffer.from(decompress(body.subarray(1))));
}

export function nativeGalleryPayloadMatches(native, gallery) {
  if (equal(native, gallery)) return true;
  // This is a directional gallery-vs-native comparison, NOT a native recovery
  // normalization. Retained applied-reference grades differ only by this exact
  // gallery header scalar; every node/tool/opaque byte must otherwise match.
  if (native[0] !== 'native-grade-wire-content' || gallery[0] !== native[0]) return false;
  const nHeaders = native[1].filter(row => row[0] === 1 && row[1] === 2);
  const gHeaders = gallery[1].filter(row => row[0] === 1 && row[1] === 2);
  if (nHeaders.length !== 1 || gHeaders.length !== 1) return false;
  if (nHeaders[0][2].some(row => row[0] === 11)) return false;
  const selection = gHeaders[0][2].filter(row => row[0] === 11);
  if (selection.length !== 1 || !equal(selection[0], [11, 0, '1'])) return false;
  const header = gHeaders[0];
  return equal(native, [gallery[0], gallery[1].map(row =>
    row === header ? [1, 2, header[2].filter(field => field[0] !== 11)] : row)]);
}

export function nativeGalleryBodyMatches(nativeHex, galleryHex, decompress) {
  return nativeGalleryPayloadMatches(canonicalBody(nativeHex, decompress), canonicalBody(galleryHex, decompress));
}

export function styleVersionFields(hex, activeIndex, decode, encode) {
  const buffer = Buffer.from(hex, 'hex');
  const value = decode(buffer);
  if (value.hdr !== 1 || value.count !== value.entries.length || !encode(value).equals(buffer))
    throw new Error('Native version fields did not round-trip completely');
  const names = value.entries.map(row => row.key);
  if (new Set(names).size !== names.length) throw new Error('Duplicate native version fields');
  const selected = value.entries.filter(row => ['ActiveVersionNum', 'ActiveVersionType'].includes(row.key));
  if (!selected.length || selected.some(row => row.type !== 2 || row.subType !== 0
      || row.value !== (row.key === 'ActiveVersionNum' ? activeIndex + 1 : 0)))
    throw new Error('Native version fields do not identify the selected local version');
  const saved = value.entries.filter(row => row.key === 'LastChangedTime');
  if (saved.some(row => row.type !== 4 || row.subType !== 0 || row.value < 0n))
    throw new Error('Unknown native last-changed-time format');
  return value.entries.filter(row => !['ActiveVersionNum', 'ActiveVersionType', 'LastChangedTime'].includes(row.key));
}

export function importedHistoryBodies(before, after, decompress) {
  const old = canonicalBody(before, decompress), restored = canonicalBody(after, decompress);
  // Directional import only: Resolve drops the known gallery-selection header
  // F11=1. Every node, tool, unknown field and non-header flag must still match.
  // Ordinary grade/recovery comparisons deliberately remain strict.
  return nativeGalleryBodyMatches(after, before, decompress) ? [restored, restored] : [old, restored];
}

export function importedHistoryVersionFields(hex, decode, encode) {
  const buffer = Buffer.from(hex, 'hex'), value = decode(buffer);
  if (value.hdr !== 1 || value.count !== value.entries.length || !encode(value).equals(buffer))
    throw new Error('Imported history version fields did not round-trip completely');
  if (new Set(value.entries.map(row => row.key)).size !== value.entries.length)
    throw new Error('Duplicate imported history version fields');
  const times = value.entries.filter(row => row.key === 'LastChangedTime');
  if (times.some(row => row.type !== 4 || row.subType !== 0 || row.value < 0n))
    throw new Error('Unknown imported history last-changed-time format');
  // Keep selection/type fields and all unknown controls, including their types.
  return value.entries.filter(row => row.key !== 'LastChangedTime');
}

if (process.argv[1] && fs.realpathSync(fileURLToPath(import.meta.url)) === fs.realpathSync(process.argv[1])) {
  const workspace = process.argv[2];
  const decompress = typeof zlib.zstdDecompressSync === 'function' ? zlib.zstdDecompressSync
    : createRequire(path.join(workspace, 'vendor/davinci-resolve-mcp/resolve-advanced/package.json'))('fzstd').decompress;
  const values = JSON.parse(fs.readFileSync(0, 'utf8'));
  if (Array.isArray(values)) {
    process.stdout.write(JSON.stringify(values.map(value => canonicalBody(value, decompress))));
  } else if (values.operation === 'compare_native_gallery' && Array.isArray(values.pairs)
      && values.pairs.every(pair => Array.isArray(pair) && pair.length === 2)) {
    process.stdout.write(JSON.stringify(values.pairs.map(pair => nativeGalleryBodyMatches(...pair, decompress))));
  } else if (values.operation === 'imported_history_parameters' && Array.isArray(values.pairs)
      && values.pairs.every(pair => Array.isArray(pair) && pair.length === 2)
      && Array.isArray(values.fields)) {
    const codec = createRequire(path.join(workspace, 'vendor/davinci-resolve-mcp/resolve-advanced/package.json'))('./vendor/drp-format/keyed-dict.js');
    process.stdout.write(JSON.stringify({
      pairs: values.pairs.map(pair => importedHistoryBodies(...pair, decompress)),
      fields: values.fields.map(hex => importedHistoryVersionFields(hex, codec.decodeKeyedDict, codec.encodeKeyedDict)),
    }, (_key, value) => typeof value === 'bigint' ? {integer64: value.toString()} : value));
  } else if (values.operation === 'style_version_fields' && Array.isArray(values.fields)) {
    const codec = createRequire(path.join(workspace, 'vendor/davinci-resolve-mcp/resolve-advanced/package.json'))('./vendor/drp-format/keyed-dict.js');
    process.stdout.write(JSON.stringify(values.fields.map(([hex, index]) =>
      styleVersionFields(hex, index, codec.decodeKeyedDict, codec.encodeKeyedDict)),
      (_key, value) => typeof value === 'bigint' ? {integer64: value.toString()} : value));
  } else throw new Error('Unsupported native grade comparison input');
}
