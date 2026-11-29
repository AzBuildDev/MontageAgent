import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import test from 'node:test';
import { fusionTool } from '../server/tools/fusion.mjs';

const require = createRequire(import.meta.url);
const { specToApiCalls } = require('../vendor/fusion-codec/composition-generator.js');

test('position keys preserve the native Path modifier and ordered vector values', () => {
  const spec = {
    nodes: [{ name: 'Inset', type: 'Transform' }],
    keyframes: [
      { tool: 'Inset', input: 'Center', time: 0, value: [0.3, 0.5], modifier: 'Path' },
      { tool: 'Inset', input: 'Center', time: 49.5, value: [0.5, 0.5], modifier: 'Path' },
      { tool: 'Inset', input: 'Center', time: 99, value: [0.7, 0.5], modifier: 'Path' },
    ],
  };
  const before = structuredClone(spec);
  const calls = specToApiCalls(spec);
  assert.deepEqual(calls.slice(-4, -1), spec.keyframes.map(key => ({
    action: 'add_keyframe', params: { tool_name: key.tool, input_name: key.input,
      time: key.time, value: key.value, modifier: 'Path' },
  })));
  assert.deepEqual(spec, before);
});

test('historical scalar keys leave the native default untouched', () => {
  assert.deepEqual(specToApiCalls({ nodes: [], keyframes: [
    { tool: 'Inset', input: 'Size', time: 1.125, value: 0.4 },
  ] }), [
    { action: 'start_undo', params: { name: 'Composition' } },
    { action: 'add_keyframe', params: { tool_name: 'Inset', input_name: 'Size', time: 1.125, value: 0.4 } },
    { action: 'end_undo', params: { keep: true } },
  ]);
});

test('an explicitly chosen scalar modifier is preserved', () => {
  const calls = specToApiCalls({ nodes: [], keyframes: [
    { tool: 'Inset', input: 'Size', time: 0, value: 0.4, modifier: 'BezierSpline' },
  ] });
  assert.equal(calls[1].params.modifier, 'BezierSpline');
});

test('the existing Advanced action returns the point modifier without a caller rewrite', async () => {
  const result = await fusionTool.handler({ action: 'to_api_calls', args: { spec: {
    nodes: [], keyframes: [{ tool: 'Window', input: 'Center', time: 0,
      value: [0.5, 0.5], modifier: 'Path' }],
  } } });
  assert.deepEqual(result.apiCalls[1], { action: 'add_keyframe', params: {
    tool_name: 'Window', input_name: 'Center', time: 0, value: [0.5, 0.5], modifier: 'Path',
  } });
});
