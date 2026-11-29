import {parseDRXBody} from '../vendor/davinci-resolve-mcp/resolve-advanced/vendor/drx-codec/drx-parser.js';

let input = '';
for await (const chunk of process.stdin) {
  input += chunk;
  if (Buffer.byteLength(input) > 530_000) throw Error('Bounded native grade input required');
}
const bodies = JSON.parse(input);
if (!Array.isArray(bodies) || bodies.length !== 2
    || !bodies.every(body => typeof body === 'string' && /^(?:80|81)(?:[0-9a-f]{2}){1,131072}$/i.test(body))) {
  throw Error('Expected two bounded native grade bodies');
}
const originalLog = console.log;
let results;
try {
  console.log = () => {};
  results = await Promise.all(bodies.map(body => parseDRXBody(body)));
} finally {
  console.log = originalLog;
}
process.stdout.write(JSON.stringify(results));
