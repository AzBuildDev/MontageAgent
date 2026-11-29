// Directional checkpoint/Gallery proof. This does not change ordinary recovery
// comparisons and cannot authorize a write, publication or visual acceptance.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import zlib from 'node:zlib';
import {fileURLToPath} from 'node:url';
import {createRequire} from 'node:module';
import {isDeepStrictEqual} from 'node:util';
import {fields, canonicalBody, nativeGalleryPayloadMatches, styleVersionFields} from './native_grade_body.mjs';
import {compositeIdentity} from './source_color_native_verify.mjs';

const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
function varint(value) {
  let n = BigInt(value); const out = [];
  do { const low = Number(n & 127n); n >>= 7n; out.push(low | (n ? 128 : 0)); } while (n);
  return Buffer.from(out);
}
function encode(rows) {
  return Buffer.concat(rows.flatMap(([field, wire, value]) => {
    const tag = varint(BigInt(field) * 8n + BigInt(wire));
    if (wire === 0) return [tag, varint(value)];
    const bytes = Buffer.from(value, 'hex');
    return wire === 2 ? [tag, varint(bytes.length), bytes] : [tag, bytes];
  }));
}
function checked(bytes) {
  const rows = fields(bytes);
  assert.ok(encode(rows).equals(bytes), 'native wire must round-trip without loss');
  return rows;
}
function single(rows, field, wire) {
  const found = rows.filter(row => row[0] === field);
  assert.equal(found.length, 1, 'ambiguous native field');
  assert.equal(found[0][1], wire, 'unexpected native wire');
  return found[0];
}
function decoded(hex, decompress) {
  assert.equal(typeof hex, 'string');
  assert.ok(hex.length <= 2 * 1024 * 1024, 'unbounded encoded grade');
  assert.match(hex, /^(80|81)(?:[a-fA-F0-9]{2})+$/);
  const bytes = Buffer.from(hex, 'hex');
  const raw = bytes[0] === 0x80 ? bytes.subarray(1)
    : Buffer.from(decompress(bytes.subarray(1), {maxOutputLength: 1024 * 1024}));
  assert.ok(raw.length <= 1024 * 1024, 'unbounded decoded grade');
  return raw;
}
function inspect(hex, version, decompress) {
  assert.equal(typeof version, 'string'); assert.match(version, uuid);
  const raw = decoded(hex, decompress);
  const root = checked(raw), header = checked(Buffer.from(single(root, 1, 2)[2], 'hex'));
  single(header, 12, 0);
  const viewer = checked(Buffer.from(single(root, 3, 2)[2], 'hex'));
  single(viewer, 12, 0);
  const nodes = header.filter(row => row[0] === 7);
  assert.ok(nodes.length > 0 && nodes.length <= 64, 'unsupported node coverage');
  const ids = new Set(), identities = [];
  for (const row of nodes) {
    assert.equal(row[1], 2);
    const node = checked(Buffer.from(row[2], 'hex'));
    single(node, 12, 0);
    const id = Number(single(node, 1, 0)[2]);
    assert.ok(Number.isSafeInteger(id) && id > 0 && !ids.has(id), 'ambiguous node identity');
    ids.add(id);
    const tool = single(node, 10, 2);
    const entries = checked(Buffer.from(tool[2], 'hex'));
    let hasInstance = false;
    for (const entry of entries) {
      assert.deepEqual(entry.slice(0, 2), [1, 2]);
      const nested = checked(Buffer.from(entry[2], 'hex'));
      const marker = single(nested, 1, 0)[2];
      if (marker !== String(0xc000005e)) continue;
      hasInstance = true;
      const wrapper = single(nested, 2, 2);
      const instance = checked(Buffer.from(wrapper[2], 'hex'));
      const text = single(instance, 5, 2);
      assert.equal(Buffer.from(text[2], 'hex').toString('utf8'),
        `OfxImageEffectContextFilter_${version}_${id}`, 'instance must bind its own version and node');
    }
    if (hasInstance) {
      // Existing six-tool contract preserves every nonidentity byte, including
      // the entire CST parameter container and any unknown wrapper fields.
      const bound = compositeIdentity(Buffer.from(tool[2], 'hex'), version, id);
      identities.push({node_id: id, canonical: bound.canonical,
        parameter_container_sha256: bound.parameter_container_sha256});
    }
  }
  const canonical = canonicalBody(hex, () => raw);
  assert.equal(canonical[0], 'native-grade-wire-content', 'not a complete graded node scaffold');
  const canonicalHeader = single(canonical[1], 1, 2)[2];
  for (const row of canonicalHeader.filter(row => row[0] === 7 && row[1] === 2)) {
    const id = Number(single(row[2], 1, 0)[2]);
    const identity = identities.find(value => value.node_id === id);
    if (identity) single(row[2], 10, 2)[2] = ['exact-version-and-node-bound-tools', identity.canonical];
  }
  return {canonical, identities, node_count: nodes.length};
}

export function compareBoundNativeGalleryGrades(nativeHex, galleryHex, binding, decompress) {
  assert.deepEqual(Object.keys(binding).sort(), ['gallery_version_id', 'native_version_id']);
  const native = inspect(nativeHex, binding.native_version_id, decompress);
  const gallery = inspect(galleryHex, binding.gallery_version_id, decompress);
  return {
    matches: nativeGalleryPayloadMatches(native.canonical, gallery.canonical),
    native_node_count: native.node_count, gallery_node_count: gallery.node_count,
    native_identity_bindings: native.identities.map(({canonical, ...identity}) => identity),
    gallery_identity_bindings: gallery.identities.map(({canonical, ...identity}) => identity),
    unknown_fields_ignored: false, picture_approval: false, write_authorized: false,
  };
}

export function comparePreservedVersionTable(pair, decompress) {
  assert.deepEqual(Object.keys(pair).sort(), ['after_active_index','after_body','after_fields',
    'before_active_index','before_body','before_fields']);
  function body(hex) {
    const raw = decoded(hex, decompress), root = checked(raw);
    const header = checked(Buffer.from(single(root,1,2)[2],'hex'));
    single(header,12,0);
    for (const n of header.filter(r=>r[0]===7)) {
      assert.equal(n[1],2);single(checked(Buffer.from(n[2],'hex')),12,0);
    }
    const viewers = root.filter(r=>r[0]===3);
    assert.ok(viewers.length<=1);
    for (const v of viewers) {
      assert.equal(v[1],2);single(checked(Buffer.from(v[2],'hex')),12,0);
    }
    return canonicalBody(hex,()=>raw);
  }
  const codec = createRequire(new URL('../vendor/davinci-resolve-mcp/resolve-advanced/package.json',import.meta.url))('./vendor/drp-format/keyed-dict.js');
  function selection(hex,index) {
    assert.equal(typeof hex,'string'); assert.match(hex,/^(?:[a-fA-F0-9]{2})+$/);
    assert.ok(hex.length<=65536 && Number.isSafeInteger(index) && index>=0 && index<64);
    return styleVersionFields(hex,index,codec.decodeKeyedDict,codec.encodeKeyedDict);
  }
  return {body_matches:isDeepStrictEqual(body(pair.before_body),body(pair.after_body)),
    version_fields_match:isDeepStrictEqual(selection(pair.before_fields,pair.before_active_index),
      selection(pair.after_fields,pair.after_active_index)), unknown_fields_ignored:false,
    write_authorized:false};
}

function compareGroup(input) {
  assert.deepEqual(Object.keys(input).sort(), ['operation', 'pairs']);
  assert.ok(Buffer.byteLength(JSON.stringify(input)) <= 8 * 1024 * 1024, 'bounded comparison group required');
  assert.ok(Array.isArray(input.pairs) && input.pairs.length > 0 && input.pairs.length <= 64);
  const output = input.pairs.map(pair => {
    if (input.operation === 'compare_preserved_version_tables')
      return comparePreservedVersionTable(pair, zlib.zstdDecompressSync);
    assert.equal(input.operation, 'compare_bound_native_gallery');
    assert.deepEqual(Object.keys(pair).sort(), ['binding', 'gallery', 'native']);
    return compareBoundNativeGalleryGrades(pair.native, pair.gallery, pair.binding, zlib.zstdDecompressSync);
  });
  assert.ok(Buffer.byteLength(JSON.stringify(output)) <= 128 * 1024, 'bounded comparison result required');
  return output;
}

if (process.argv[1] && fs.realpathSync(fileURLToPath(import.meta.url)) === fs.realpathSync(process.argv[1])) {
  try {
    assert.equal(process.argv.length, 2, 'only the fixed stdin operation is supported');
    const chunks = [], buffer = Buffer.alloc(8192); let total = 0, size;
    while ((size = fs.readSync(0, buffer, 0, buffer.length, null)) > 0) {
      total += size; assert.ok(total <= 3 * 8 * 1024 * 1024 + 32, 'bounded input required');
      chunks.push(Buffer.from(buffer.subarray(0, size)));
    }
    const input = JSON.parse(Buffer.concat(chunks).toString('utf8'));
    const batched = Object.keys(input).length === 1 && Array.isArray(input.operations);
    if (batched) assert.ok(input.operations.length > 0 && input.operations.length <= 3);
    const output = batched ? input.operations.map(compareGroup) : compareGroup(input);
    process.stdout.write(JSON.stringify(output) + '\n');
  } catch {
    process.stderr.write('Bound native/Gallery grade verification failed\n');
    process.exitCode = 1;
  }
}
