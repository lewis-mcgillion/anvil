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
