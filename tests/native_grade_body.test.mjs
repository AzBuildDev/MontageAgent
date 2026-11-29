import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import zlib from 'node:zlib';
import { createRequire } from 'node:module';
import { fields, canonicalPayload, canonicalBody, nativeGalleryBodyMatches, styleVersionFields,
  importedHistoryBodies, importedHistoryVersionFields } from '../scripts/native_grade_body.mjs';
const dict = createRequire(new URL('../vendor/davinci-resolve-mcp/resolve-advanced/package.json', import.meta.url))('./vendor/drp-format/keyed-dict.js');

const fixture = JSON.parse(fs.readFileSync(new URL('fixtures/native-recovery-default-grade.json', import.meta.url)));
const imported = JSON.parse(fs.readFileSync(new URL('fixtures/native-recovery-imported-neutral-grade.json', import.meta.url)));
const galleryFixture = JSON.parse(fs.readFileSync(new URL('fixtures/native-gallery-reference-grade.json', import.meta.url)));
const unpack = hex => zlib.zstdDecompressSync(Buffer.from(hex, 'hex').subarray(1));
function varint(value) {
  let n = BigInt(value); const bytes = [];
  do { const low = Number(n & 127n); n >>= 7n; bytes.push(low | (n ? 128 : 0)); } while (n);
  return Buffer.from(bytes);
}
function pack(rows) {
  return Buffer.concat(rows.map(([number, wire, value]) => {
    const tag = varint((number << 3) | wire);
    if (wire === 0) return Buffer.concat([tag, varint(value)]);
    const data = Buffer.from(value, 'hex');
    return Buffer.concat(wire === 2 ? [tag, varint(data.length), data] : [tag, data]);
  }));
}
const old = unpack(fixture.empty), expanded = unpack(fixture.expanded_active);
const canonical = canonicalPayload(old);
function changed(path, mutate, source = expanded) {
  function apply(buffer, remaining) {
    const rows = fields(buffer);
    if (!remaining.length) mutate(rows);
    else {
      const row = rows.find(value => value[0] === remaining[0] && value[1] === 2);
      row[2] = apply(Buffer.from(row[2], 'hex'), remaining.slice(1)).toString('hex');
    }
    return pack(rows);
  }
  return canonicalPayload(apply(source, path));
}

test('actual imported active empty scaffold matches, not arbitrary F11 flags', () => {
  const source = unpack(imported.expanded_imported_active);
  assert.deepEqual(canonicalPayload(source), canonical);
  for (const [path, mutation] of [
    [[1], rows => { rows.find(row => row[0] === 11)[2] = '2'; }],
    [[1], rows => { rows.push([11, 0, '1']); }],
    [[1], rows => { rows.push([99, 0, '1']); }],
    [[1, 7], rows => { rows.find(row => row[0] === 10)[2] += '1801'; }],
    [[1, 7], rows => { rows.find(row => row[0] === 2)[2] = '2'; }],
    [[1, 7], rows => { rows.find(row => row[0] === 7)[2] = '0'; }],
    [[3], rows => { rows.find(row => row[0] === 10)[2] += '1801'; }],
  ]) assert.notDeepEqual(changed(path, mutation, source), canonical);
});

test('actual complete empty and active/inactive default scaffolds match', () => {
  for (const key of ['expanded_active', 'expanded_inactive'])
    assert.deepEqual(canonicalBody(fixture[key], zlib.zstdDecompressSync), canonical);
  assert.deepEqual(canonicalBody('80' + old.toString('hex'), zlib.zstdDecompressSync), canonical);
});
test('changed geometry, extra corrector bytes, disabled node and extra node are rejected', () => {
  const cases = [
    [[1, 3], rows => { rows[0][2] = '1919'; }],
    [[1, 7], rows => { rows.find(row => row[0] === 10)[2] += '1801'; }],
    [[1, 7], rows => { rows.find(row => row[0] === 7)[2] = '0'; }],
    [[1], rows => { rows.push([...rows.find(row => row[0] === 7)]); }],
    [[1], rows => { rows.find(row => row[0] === 9)[2] += '2001'; }],
  ];
  for (const [path, mutation] of cases) assert.notDeepEqual(changed(path, mutation), canonical);
});
test('unknown root, header and tool values are preserved, never filtered', () => {
  for (const path of [[], [1], [1, 7], [3]])
    assert.notDeepEqual(changed(path, rows => rows.push([99, 2, 'deadbeef'])), canonical);
});
test('two different unknown tool payloads cannot compare equal', () => {
  const first = changed([1, 7], rows => rows.push([99, 2, 'deadbeef']));
  const second = changed([1, 7], rows => rows.push([99, 2, 'feedbeef']));
  assert.notDeepEqual(first, second);
});
test('only known native save-time locations are normalized', () => {
  for (const path of [[1], [1, 7], [3]])
    assert.deepEqual(changed(path, rows => { rows.find(row => row[0] === 12)[2] = '18446744073709551615'; }), canonical);
  assert.notDeepEqual(changed([1, 7], rows => {
    rows.find(row => row[0] === 10)[2] += pack([[12, 0, '123456']]).toString('hex');
  }), canonical);
});
test('wire reader preserves full uint64 and every fixed or opaque byte', () => {
  const rows = [[9, 0, '18446744073709551615'], [11, 5, '00000080'],
    [15, 1, '000000000000f03f'], [22, 2, '000304ff']];
  assert.deepEqual(fields(pack(rows)), rows);
});
test('truncated, invalid and unsupported wire data cannot produce a partial grade', () => {
  for (const hex of ['08', '080080', '0a05abcd', '0d0001', '090001', '0b', '00', '08ffffffffffffffffff02'])
    assert.throws(() => fields(Buffer.from(hex, 'hex')));
  for (const hex of ['81ff', '80', 'not-a-body', '80a'])
    assert.throws(() => canonicalBody(hex, zlib.zstdDecompressSync));
});

test('actual reference gallery encoding matches native directionally; native recovery stays strict', () => {
  const {native, gallery} = galleryFixture;
  assert.equal(nativeGalleryBodyMatches(native, gallery, zlib.zstdDecompressSync), true);
  assert.equal(nativeGalleryBodyMatches(gallery, native, zlib.zstdDecompressSync), false);
  assert.notDeepEqual(canonicalBody(native, zlib.zstdDecompressSync), canonicalBody(gallery, zlib.zstdDecompressSync));
});

test('gallery comparison retains every unknown, node, tool and non-header flag', () => {
  function mutateBody(hex, path, mutation) {
    function apply(buffer, remaining) {
      const rows = fields(buffer);
      if (!remaining.length) mutation(rows);
      else {
        const row = rows.find(value => value[0] === remaining[0] && value[1] === 2);
        row[2] = apply(Buffer.from(row[2], 'hex'), remaining.slice(1)).toString('hex');
      }
      return pack(rows);
    }
    return '80' + apply(unpack(hex), path).toString('hex');
  }
  const {native, gallery} = galleryFixture;
  for (const [path, mutation] of [
    [[1], rows => { rows.find(row => row[0] === 11)[2] = '2'; }],
    [[1], rows => { rows.push([11, 0, '1']); }],
    [[1], rows => { rows.find(row => row[0] === 11)[1] = 2; rows.find(row => row[0] === 11)[2] = '01'; }],
    [[1], rows => { rows.push([99, 2, 'deadbeef']); }],
    [[1, 7], rows => { rows.find(row => row[0] === 10)[2] += '1801'; }],
    [[1, 7], rows => { rows.find(row => row[0] === 7)[2] = '0'; }],
    [[1, 7], rows => { rows.push([11, 0, '1']); }],
    [[], rows => { rows.push([99, 2, 'deadbeef']); }],
  ]) assert.equal(nativeGalleryBodyMatches(native, mutateBody(gallery, path, mutation), zlib.zstdDecompressSync), false);
});

test('style version fields reuse full Qt round-trip and only bound selection/time may differ', () => {
  const entries = [
    {key: 'LastChangedTime', type: 4, subType: 0, value: 123456n},
    {key: 'ActiveVersionType', type: 2, subType: 0, value: 0},
    {key: 'UnknownControl', type: 12, subType: 0, value: 'deadbeef'},
  ];
  const encode = rows => dict.encodeKeyedDict({hdr: 1, entries: rows}).toString('hex');
  const check = rows => styleVersionFields(encode(rows), 1, dict.decodeKeyedDict, dict.encodeKeyedDict);
  const first = check(entries);
  assert.deepEqual(first, [entries[2]]);
  assert.deepEqual(check([{...entries[0], value: 987654n}, ...entries.slice(1)]), first);
  assert.notDeepEqual(check([...entries.slice(0, 2), {...entries[2], value: 'feedbeef'}]), first);
  for (const rows of [
    [...entries, {...entries[1]}],
    [{...entries[0], type: 5}, ...entries.slice(1)],
    [{...entries[0], value: -1n}, ...entries.slice(1)],
    [entries[0], {...entries[1], value: 1}, entries[2]],
    [entries[0], {...entries[1], key: 'ActiveVersionNum', value: 1}, entries[2]],
  ]) assert.throws(() => check(rows));
  const malformed = Buffer.from(encode(entries), 'hex');
  malformed.writeUInt32BE(99, 4);
  assert.throws(() => styleVersionFields(malformed.toString('hex'), 1, dict.decodeKeyedDict, dict.encodeKeyedDict));
  assert.throws(() => styleVersionFields(encode(entries) + '0000', 1, dict.decodeKeyedDict, dict.encodeKeyedDict));
});

test('verified native history import is directional and preserves all grade bytes', () => {
  const actual = JSON.parse(fs.readFileSync(new URL('fixtures/native-recovery-styled-unknown-flag.json', import.meta.url)));
  const compare = (before, after) => importedHistoryBodies(before, after, zlib.zstdDecompressSync);
  assert.deepEqual(...compare(actual.before, actual.after));
  assert.notDeepEqual(...compare(actual.after, actual.before));
  // General canonical comparison continues to reject this metadata delta.
  assert.notDeepEqual(canonicalBody(actual.before, zlib.zstdDecompressSync), canonicalBody(actual.after, zlib.zstdDecompressSync));
  for (const mutate of [
    rows => { rows.push([99, 2, 'deadbeef']); },
    rows => { rows.push([11, 0, '2']); },
    rows => { rows.push([11, 0, '1']); },
  ]) {
    const root = fields(unpack(actual.after));
    const header = root.find(row => row[0] === 1 && row[1] === 2);
    const rows = fields(Buffer.from(header[2], 'hex'));
    mutate(rows);
    header[2] = pack(rows).toString('hex');
    assert.notDeepEqual(...compare(actual.before, '80' + pack(root).toString('hex')));
  }
  const root = fields(unpack(actual.after));
  const header = root.find(row => row[0] === 1 && row[1] === 2);
  const rows = fields(Buffer.from(header[2], 'hex'));
  const node = rows.find(row => row[0] === 7 && row[1] === 2);
  const tools = fields(Buffer.from(node[2], 'hex'));
  tools.find(row => row[0] === 10)[2] += '1801';
  node[2] = pack(tools).toString('hex');
  header[2] = pack(rows).toString('hex');
  assert.notDeepEqual(...compare(actual.before, '80' + pack(root).toString('hex')));
});

test('history version metadata removes only typed save time, not selection or unknown controls', () => {
  const selection = {key: 'ActiveVersionType', type: 2, subType: 0, value: 0};
  const unknown = {key: 'UnknownControl', type: 12, subType: 0, value: 'deadbeef'};
  const timestamp = {key: 'LastChangedTime', type: 4, subType: 0, value: 123456n};
  const encode = entries => dict.encodeKeyedDict({hdr: 1, entries}).toString('hex');
  const check = entries => importedHistoryVersionFields(encode(entries), dict.decodeKeyedDict, dict.encodeKeyedDict);
  assert.deepEqual(check([timestamp, selection, unknown]), check([selection, unknown]));
  assert.deepEqual(check([{...timestamp, value: 987654n}, selection, unknown]), [selection, unknown]);
  assert.notDeepEqual(check([selection, unknown]), check([{...selection, value: 1}, unknown]));
  assert.notDeepEqual(check([selection, unknown]), check([selection, {...unknown, value: 'feedbeef'}]));
  for (const entries of [[selection, selection], [{...timestamp, value: -1n}, selection],
                         [{...timestamp, type: 5, value: 1}, selection]]) assert.throws(() => check(entries));
  assert.throws(() => importedHistoryVersionFields(encode([selection]) + '0000', dict.decodeKeyedDict, dict.encodeKeyedDict));
});
