// Reuse Advanced's native speed codec; no new binary format or Resolve call.
import fs from 'node:fs';
import path from 'node:path';
import { createRequire } from 'node:module';
import zlib from 'node:zlib';
const require = createRequire(import.meta.url);
const codec = require(path.join(process.argv[2],
  'vendor/davinci-resolve-mcp/resolve-advanced/vendor/drp-format/media-timemap.js'));
const dict = require(path.join(process.argv[2],
  'vendor/davinci-resolve-mcp/resolve-advanced/vendor/drp-format/keyed-dict.js'));
const wire = require(path.join(process.argv[2],
  'vendor/davinci-resolve-mcp/resolve-advanced/vendor/drp-format/protobuf-wire.js'));
function decodeNative(hex) {
  const bytes = Buffer.from(hex, 'hex');
  if (bytes.length < 8 || bytes.readUInt32BE(0) !== 1) return codec.decodeTimemap(bytes);
  const decoded = dict.decodeKeyedDict(bytes);
  if (!dict.encodeKeyedDict(decoded).equals(bytes)) throw new Error('Native speed dictionary lost bytes');
  const projectMap = decoded.entries.some(row => row.key === 'YMin');
  const expectedTypes = {...(projectMap ? {YMin:dict.T_DOUBLE} : {}),YMax:dict.T_DOUBLE,XMax:dict.T_DOUBLE,
    UniqueId:dict.T_STRING,LastValidYOffset:dict.T_DOUBLE,KeyframesBA:dict.T_BYTES,DbType:dict.T_STRING};
  if (decoded.entries.length !== Object.keys(expectedTypes).length
      || new Set(decoded.entries.map(row=>row.key)).size !== decoded.entries.length
      || decoded.entries.some(row=>expectedTypes[row.key] !== row.type || row.subType !== 0))
    throw new Error('Unsupported native speed dictionary fields');
  const get = key => decoded.entries.find(row => row.key === key).value;
  // Resolve21 project maps use the -1 Y bounds. Its timeline export omits
  // YMin and binds YMax to LastValidYOffset; neither archive is rewritten.
  if ((projectMap ? get('YMin') !== -1 || get('YMax') !== -1
      : get('YMax') !== get('LastValidYOffset')) || get('DbType') !== 'Sm2TimeMap'
      || typeof get('UniqueId') !== 'string' || !get('UniqueId'))
    throw new Error('Unsupported native speed map metadata');
  const entry = decoded.entries.find(row => row.key === 'KeyframesBA');
  let raw = Buffer.from(entry.value, 'hex');
  const compressed = raw.subarray(0, 5).equals(Buffer.from('8128b52ffd', 'hex'));
  if (compressed) {
    const decompress = typeof zlib.zstdDecompressSync === 'function' ? zlib.zstdDecompressSync
      : createRequire(path.join(process.argv[2], 'vendor/davinci-resolve-mcp/resolve-advanced/package.json'))('fzstd').decompress;
    raw = Buffer.from(decompress(raw.subarray(1)));
  }
  const fields = wire.decodeProtobuf(raw);
  if (!wire.encodeProtobuf(fields).equals(raw)) throw new Error('Native speed curve lost wire bytes');
  if (fields.some(row => !(row.field === 1 && row.wire === 2)
      && !(row.field === 160 && row.wire === 0 && row.value === 0n)))
    throw new Error('Unsupported native speed curve fields');
  const points = fields.filter(row => row.field === 1 && row.wire === 2).map(row => {
    const values = wire.decodeProtobuf(row.value);
    if (values.some(value => ![1,2].includes(value.field) || value.wire !== 1 || value.value.length !== 8)
        || new Set(values.map(value => value.field)).size !== values.length)
      throw new Error('Unsupported native speed point fields');
    const read = number => values.find(value => value.field === number)?.value.readDoubleLE(0) ?? 0;
    return {recordSec:read(1), sourceSec:read(2)};
  });
  // Resolve21 emits an explicit empty (0,0) point in its compressed copy.
  // Normalize an INSPECTION copy only; the actual archive blob stays untouched.
  const keyframes = points[0]?.recordSec === 0 && points[0]?.sourceSec === 0 ? points.slice(1) : points;
  const normalized = codec.buildTimemap({keyframes, sourceDurationSec:get('LastValidYOffset'),
    recordDurationSec:get('XMax'), uniqueId:get('UniqueId')});
  return {...codec.decodeTimemap(normalized), nativeKeyframesCompressed:compressed,
    nativeDictionaryAndCurveRoundTrip:true, nativeDictionaryForm:projectMap ? 'project' : 'timeline_export'};
}
const rows = JSON.parse(fs.readFileSync(0, 'utf8'));
const result = rows.map(row => {
  if (row.hex !== undefined) {
    const value = decodeNative(row.hex);
    return {form: value.form, type:value.type, keyframes: value.keyframes, seconds: value.seconds,
      sourceDurationSec: value.sourceDurationSec, recordDurationSec: value.recordDurationSec,
      nativeKeyframesCompressed:value.nativeKeyframesCompressed,
      nativeDictionaryAndCurveRoundTrip:value.nativeDictionaryAndCurveRoundTrip,
      nativeDictionaryForm:value.nativeDictionaryForm};
  }
  const value = codec.buildTimemap(row);
  const decoded = codec.decodeTimemap(value);
  if (!codec.encodeRetimedTimemap(decoded).equals(value))
    throw new Error('Native speed codec did not round-trip');
  return {hex: value.toString('hex'), keyframes: decoded.keyframes,
    sourceDurationSec: decoded.sourceDurationSec, recordDurationSec: decoded.recordDurationSec};
});
process.stdout.write(JSON.stringify(result));
