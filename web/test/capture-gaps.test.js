import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { URL } from 'node:url';
import { runInNewContext } from 'node:vm';
import ts from 'typescript';

const source = readFileSync(new URL('../src/capture-gaps.ts', import.meta.url), 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText;
const call = (name, gap) => runInNewContext(`${compiled}\nexports.${name}(input)`, { input: gap, exports: {} });

test('an outage is recovered only on spool evidence covering its reported loss', () => {
  const outage = { reason: 'exporter_failure', expected_count: 3 };
  assert.equal(call('gapRecovery', { ...outage, recovery_evidence_events: 4 }), 'recovered');
  assert.equal(call('gapRecovery', { ...outage, recovery_evidence_events: 3 }), 'recovered');
  assert.equal(call('gapRecovery', { ...outage, recovery_evidence_events: 2 }), 'partial');
  assert.equal(call('gapRecovery', { ...outage, expected_count: null, recovery_evidence_events: 2 }), 'partial');
  assert.equal(call('gapRecovery', { ...outage, recovery_evidence_events: 0 }), 'unrecovered');
  assert.equal(call('gapRecovery', outage), 'unrecovered');
});

test('losses a spool never holds are never shown as recovered', () => {
  for (const reason of ['size_limit', 'buffer_overflow', 'unknown', null]) {
    assert.equal(call('gapRecovery', { reason, expected_count: 1, recovery_evidence_events: 9 }), 'unrecovered');
  }
});

test('every label still says the capture is incomplete', () => {
  for (const delivered of [0, 1, 5]) {
    const label = call('gapRecoveryLabel', { reason: 'exporter_failure', expected_count: 2,
      recovery_evidence_events: delivered });
    assert.match(label, /Still incomplete/);
  }
  assert.match(call('gapRecoveryLabel', { reason: 'exporter_failure', expected_count: 2,
    recovery_evidence_events: 2 }), /cannot confirm/);
});

const callWith = (name, ...args) => runInNewContext(`${compiled}\nexports.${name}(...input)`, { input: args, exports: {} });

test('the label states the spool count it was given, never "no events" above zero', () => {
  const sizeLimit = call('gapRecoveryLabel', { reason: 'size_limit', expected_count: 1, recovery_evidence_events: 9 });
  assert.doesNotMatch(sizeLimit, /no events/);
  assert.match(sizeLimit, /9 events of this stream delivered from a spool/);
  assert.match(sizeLimit, /Still incomplete/);
  assert.match(sizeLimit, /Unrecovered loss/);
  const none = call('gapRecoveryLabel', { reason: 'exporter_failure', expected_count: 2, recovery_evidence_events: 0 });
  assert.match(none, /no events of this stream delivered from a spool/);
  assert.match(none, /Still incomplete/);
});

test('gaps of one stream share its spool count, so two outages need both losses covered', () => {
  const stream = '0199b167-0000-7000-8000-000000000031';
  const other = '0199b167-0000-7000-8000-000000000032';
  const first = { stream_id: stream, reason: 'exporter_failure', expected_count: 3, recovery_evidence_events: 3 };
  const second = { stream_id: stream, reason: 'exporter_failure', expected_count: 3, recovery_evidence_events: 3 };
  const elsewhere = { stream_id: other, reason: 'exporter_failure', expected_count: 50, recovery_evidence_events: 0 };
  const gaps = [first, second, elsewhere];
  assert.equal(callWith('gapRecovery', first, gaps), 'partial');
  assert.equal(callWith('gapRecovery', second, gaps), 'partial');
  const drained = gaps.map((gap) => gap.stream_id === stream ? { ...gap, recovery_evidence_events: 6 } : gap);
  assert.equal(callWith('gapRecovery', drained[0], drained), 'recovered');
  assert.equal(callWith('gapRecovery', drained[1], drained), 'recovered');
  const unknown = [first, { ...second, expected_count: null, recovery_evidence_events: 9 }];
  assert.equal(callWith('gapRecovery', { ...first, recovery_evidence_events: 9 }, unknown), 'partial');
  assert.match(callWith('gapRecoveryLabel', first, gaps), /shared by every gap of this stream/);
  assert.match(callWith('gapRecoveryLabel', first, gaps), /6 reported lost on this stream/);
});

// Issue #539: the API lists gaps in stream and sequence order, 500 to a page.
// Two outages of one stream, 10 lost each, share a spool count of 15; when
// the second is on the next page, the first must not read as recovered.
test('a stream that may have gaps on an unloaded page never reads as recovered', () => {
  const stream = '0199b167-0000-7000-8000-000000000031';
  const earlier = '0199b167-0000-7000-8000-000000000030';
  const first = { stream_id: stream, reason: 'exporter_failure', expected_count: 10, recovery_evidence_events: 15 };
  const second = { ...first };
  assert.equal(callWith('gapRecovery', first, [first, second], false), 'partial');
  assert.equal(callWith('gapRecovery', first, [first], true), 'partial');
  assert.match(callWith('gapRecoveryLabel', first, [first], true),
    /^Outage with partial recovery evidence \(10 reported lost; more gaps of this stream may be on a page not loaded;/);
  assert.equal(callWith('gapRecovery', first, [first], false), 'recovered');
  // Only the last loaded stream can continue on the next page.
  const done = { ...first, stream_id: earlier };
  assert.equal(callWith('gapRecovery', done, [done, first], true), 'recovered');
  assert.doesNotMatch(callWith('gapRecoveryLabel', done, [done, first], true), /not loaded/);
});
