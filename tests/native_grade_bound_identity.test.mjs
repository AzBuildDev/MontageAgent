import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import zlib from 'node:zlib';
import {spawnSync} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {createRequire} from 'node:module';
import {fields, canonicalBody} from '../scripts/native_grade_body.mjs';
import {compareBoundNativeGalleryGrades as compare, comparePreservedVersionTable} from '../scripts/native_grade_bound_identity.mjs';

const fixture = JSON.parse(fs.readFileSync(new URL('fixtures/native-bound-gallery-grades.json', import.meta.url)));
const binding = p => ({native_version_id: p.native_version_id, gallery_version_id: p.gallery_version_id});
const check = (p, gallery = p.gallery, b = binding(p)) => compare(p.native, gallery, b, zlib.zstdDecompressSync);
function varint(value) {
  let n = BigInt(value); const out = [];
  do { const low = Number(n & 127n); n >>= 7n; out.push(low | (n ? 128 : 0)); } while (n);
  return Buffer.from(out);
}
function pack(rows) {
  return Buffer.concat(rows.flatMap(([field, wire, value]) => {
    const tag = varint(BigInt(field) * 8n + BigInt(wire));
    if (wire === 0) return [tag, varint(value)];
    const bytes = Buffer.from(value, 'hex');
    return wire === 2 ? [tag, varint(bytes.length), bytes] : [tag, bytes];
  }));
}
function mutate(hex, path, change) {
  const b = Buffer.from(hex, 'hex');
  const raw = b[0] === 0x80 ? b.subarray(1) : zlib.zstdDecompressSync(b.subarray(1));
  function walk(bytes, remaining) {
    const rows = fields(bytes);
    if (!remaining.length) change(rows);
    else {
      const row = rows.find(r => r[0] === remaining[0] && r[1] === 2);
      row[2] = walk(Buffer.from(row[2], 'hex'), remaining.slice(1)).toString('hex');
    }
    return pack(rows);
  }
  return '80' + walk(raw, path).toString('hex');
}
function reject(p, value, b) {
  try { assert.equal(check(p, value, b).matches, false); }
  catch (e) { if (e.code === 'ERR_ASSERTION' && e.actual === true) throw e; }
}

test('all nine actual checkpoint/Gallery pairs preserve full content after exact identity binding', () => {
  assert.equal(fixture.pairs.length, 9);
  for (const p of fixture.pairs) {
    const r = check(p);
    assert.equal(r.matches, true, `cut ${p.cut}`);
    assert.equal(r.native_node_count, 3); assert.equal(r.gallery_node_count, 3);
    assert.equal(r.unknown_fields_ignored, false);
    assert.equal(r.picture_approval, false); assert.equal(r.write_authorized, false);
    assert.deepEqual(r.native_identity_bindings, r.gallery_identity_bindings);
    assert.equal(r.native_identity_bindings.length, [2,5,6,7,9].includes(p.cut) ? 1 : 0);
  }
});
test('ordinary canonical recovery remains strict on all five OFX instance differences', () => {
  for (const p of fixture.pairs.filter(p => [2,5,6,7,9].includes(p.cut)))
    assert.notDeepEqual(canonicalBody(p.native, zlib.zstdDecompressSync), canonicalBody(p.gallery, zlib.zstdDecompressSync));
});
test('only a single Gallery selection header can differ after bound identity comparison', () => {
  const add = (hex, ...values) => mutate(hex, [1], rows => {
    const existing = rows.findIndex(row => row[0] === 11);
    if (existing >= 0) rows.splice(existing, 1);
    rows.push(...values.map(value => [11, 0, value]));
  });
  for (const p of [fixture.pairs[0], fixture.pairs[1]]) {
    const native = {...p, native: add(p.native)};
    assert.equal(check(native, add(p.gallery, '1')).matches, true);
    reject(native, add(p.gallery, '2'));
    reject(native, add(p.gallery, '1', '1'));
    assert.equal(check({...p, native: add(p.native, '1')}, add(p.gallery)).matches, false);
    reject(native, mutate(add(p.gallery, '1'), [1, 7, 10], rows => rows.push([100, 2, 'ff'])));
  }
});
test('wrong, swapped, malformed or missing externally bound version IDs cannot accept an OFX pair', () => {
  const p = fixture.pairs[1];
  for (const b of [
    {...binding(p), native_version_id: p.gallery_version_id},
    {...binding(p), gallery_version_id: p.native_version_id},
    {...binding(p), gallery_version_id: '00000000-0000-0000-0000-000000000000'},
    {...binding(p), native_version_id: 'arbitrary'},
    {native_version_id: p.native_version_id}, {...binding(p), allow_unknown: true},
  ]) assert.throws(() => check(p, p.gallery, b));
});
test('full unknown root/header/node/viewer and tool bytes remain comparison boundaries', () => {
  for (const p of [fixture.pairs[0], fixture.pairs[1]])
    for (const path of [[], [1], [1,7], [3], [1,7,10]])
      reject(p, mutate(p.gallery, path, rows => rows.push([500000000,2,'abcdef'])));
});
test('CST parameter changes and extra instance wrapper bytes are never discarded', () => {
  const p = fixture.pairs[1];
  const altered = mutate(p.gallery, [1,7,10], rows => {
    const entry = rows.find(row => fields(Buffer.from(row[2], 'hex')).some(r => r[0] === 1 && r[2] === String(0xc0000087)));
    const nested = fields(Buffer.from(entry[2], 'hex'));
    const wrapper = nested.find(r => r[0] === 2);
    const data = fields(Buffer.from(wrapper[2], 'hex'));
    const container = data.find(r => r[0] === 21);
    container[2] += 'a00601'; wrapper[2] = pack(data).toString('hex'); entry[2] = pack(nested).toString('hex');
  });
  reject(p, altered);
  const extra = mutate(p.gallery, [1,7,10], rows => {
    const entry = rows.find(row => fields(Buffer.from(row[2], 'hex')).some(r => r[0] === 1 && r[2] === String(0xc000005e)));
    const nested = fields(Buffer.from(entry[2], 'hex')); nested.push([100,2,'ff']); entry[2] = pack(nested).toString('hex');
  });
  reject(p, extra);
});
test('node binding, duplicate node IDs, wrong tool marker and duplicate instance text are rejected', () => {
  const p = fixture.pairs[1];
  reject(p, mutate(p.gallery, [1,7], rows => { rows.find(r => r[0] === 1)[2] = '999'; }));
  reject(p, mutate(p.gallery, [1], rows => { rows.push([...rows.find(r => r[0] === 7)]); }));
  for (const duplicate of [false, true]) {
    reject(p, mutate(p.gallery, [1,7,10], rows => {
      const entry = rows.find(row => fields(Buffer.from(row[2], 'hex')).some(r => r[0] === 1 && r[2] === String(0xc000005e)));
      const nested = fields(Buffer.from(entry[2], 'hex'));
      if (!duplicate) nested.find(r => r[0] === 1)[2] = String(0xc000005f);
      else {
        const wrapper = nested.find(r => r[0] === 2), content = fields(Buffer.from(wrapper[2], 'hex'));
        content.push([...content.find(r => r[0] === 5)]); wrapper[2] = pack(content).toString('hex');
      }
      entry[2] = pack(nested).toString('hex');
    }));
  }
});
test('noncanonical wire and truncated bodies cannot become equivalent', () => {
  const p = fixture.pairs[1];
  for (const bad of ['80', '81ff', 'not hex', p.gallery.slice(0,-2)]) assert.throws(() => check(p,bad));
  const raw = zlib.zstdDecompressSync(Buffer.from(p.gallery,'hex').subarray(1));
  assert.equal(raw[0],10);
  const noncanonical = '80' + Buffer.concat([Buffer.from([0x8a,0]),raw.subarray(1)]).toString('hex');
  assert.throws(() => check(p,noncanonical), /round-trip/);
});
test('ambiguous save-time fields cannot hide differing unknown duplicate values', () => {
  const p = fixture.pairs[1];
  for (const path of [[1], [1,7], [3]]) {
    const native = mutate(p.native, path, rows => rows.push([12,0,'111']));
    const gallery = mutate(p.gallery, path, rows => rows.push([12,0,'222']));
    assert.throws(() => compare(native,gallery,binding(p),zlib.zstdDecompressSync), /ambiguous native field/);
    assert.throws(() => check(p,mutate(p.gallery,path,rows => { rows.find(r => r[0] === 12)[1] = 2; rows.find(r => r[0] === 12)[2] = '00'; })), /unexpected native wire/);
    assert.throws(() => check(p,mutate(p.gallery,path,rows => { rows.splice(rows.findIndex(r => r[0] === 12),1); })), /ambiguous native field/);
  }
});
test('fixed bounded stdin facade returns complete proof without a native capability', () => {
  const helper = fileURLToPath(new URL('../scripts/native_grade_bound_identity.mjs', import.meta.url));
  const pairs = fixture.pairs.map(p => ({native:p.native,gallery:p.gallery,binding:binding(p)}));
  const run = input => spawnSync(process.execPath,[helper],{input:JSON.stringify(input),encoding:'utf8'});
  const result = run({operation:'compare_bound_native_gallery',pairs});
  assert.equal(result.status,0,result.stderr);
  assert.equal(JSON.parse(result.stdout).length,9);
  for (const bad of [{operation:'other',pairs},{operation:'compare_bound_native_gallery',pairs:[]},
    {operation:'compare_bound_native_gallery',pairs:[...pairs,...Array(64).fill(pairs[0])]},
    {operation:'compare_bound_native_gallery',pairs,allow_unknown:true}]) {
    const r = run(bad); assert.notEqual(r.status,0); assert.equal(r.stdout,'');
  }
});
test('compressed payloads cannot exceed the decoded grade limit', () => {
  const p = fixture.pairs[1];
  const bomb = '81' + zlib.zstdCompressSync(Buffer.alloc(2 * 1024 * 1024)).toString('hex');
  assert.throws(() => check(p,bomb));
});
test('actual timeline source/parent/duplicate local grades preserve non-bookkeeping content', () => {
  const pairs = JSON.parse(fs.readFileSync(new URL('fixtures/native-preserved-timeline-grades.json',import.meta.url)));
  for (const {label,...pair} of pairs) {
    const r = comparePreservedVersionTable(pair,zlib.zstdDecompressSync);
    assert.equal(r.body_matches,true,label);assert.equal(r.version_fields_match,true,label);
    const changed = {...pair,after_body:mutate(pair.after_body,[1],rows=>rows.push([99,2,'abcdef']))};
    assert.equal(comparePreservedVersionTable(changed,zlib.zstdDecompressSync).body_matches,false);
    assert.throws(()=>comparePreservedVersionTable({...pair,after_fields:pair.after_fields+'0000'},zlib.zstdDecompressSync));
  }
});
test('unknown typed Qt controls and remote-version selection remain strict boundaries', () => {
  const {label,...pair} = JSON.parse(fs.readFileSync(new URL('fixtures/native-preserved-timeline-grades.json',import.meta.url)))[0];
  const codec=createRequire(new URL('../vendor/davinci-resolve-mcp/resolve-advanced/package.json',import.meta.url))('./vendor/drp-format/keyed-dict.js');
  const value=codec.decodeKeyedDict(Buffer.from(pair.after_fields,'hex'));
  value.entries.push({key:'UnknownControl',type:2,subType:0,value:7});
  const changed=codec.encodeKeyedDict(value).toString('hex');
  assert.equal(comparePreservedVersionTable({...pair,after_fields:changed},zlib.zstdDecompressSync).version_fields_match,false);
  value.entries.find(e=>e.key==='ActiveVersionType').value=1;
  assert.throws(()=>comparePreservedVersionTable({...pair,after_fields:codec.encodeKeyedDict(value).toString('hex')},zlib.zstdDecompressSync));
});
