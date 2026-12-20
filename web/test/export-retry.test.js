import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { URL } from 'node:url';
import { runInNewContext } from 'node:vm';
import { setImmediate } from 'node:timers';
import ts from 'typescript';

const { AbortController } = globalThis;

const source = readFileSync(new URL('../src/export-retry.ts', import.meta.url), 'utf8');
const compiled = ts.transpileModule(source, {
  compilerOptions: { target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.CommonJS },
}).outputText;

// Loads the module with a fake timer queue, so a test sees every requested
// wait and every timer still pending, without waiting in real time.
function load() {
  const timers = new Map();
  let nextId = 1;
  const waits = [];
  const context = {
    exports: {},
    setTimeout: (callback, milliseconds) => {
      const id = nextId++;
      waits.push(milliseconds);
      timers.set(id, callback);
      return id;
    },
    clearTimeout: (id) => { timers.delete(id); },
    AbortController,
  };
  runInNewContext(compiled, context);
  // Fires every pending timer until the retry loop settles.
  const drain = async (promise) => {
    let settled = false;
    promise.then(() => { settled = true; }, () => { settled = true; });
    for (let turn = 0; turn < 1000 && !settled; turn++) {
      await new Promise((resolve) => setImmediate(resolve));
      const [first] = timers.keys();
      if (first !== undefined) {
        const callback = timers.get(first);
        timers.delete(first);
        callback();
      }
    }
    return promise;
  };
  return { module: context.exports, timers, waits, drain };
}

class HttpFailure extends Error {
  constructor(status, retryAfter = null) {
    super(`HTTP ${status}`);
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

// The dashboard's rule: retry HTTP 429 and 5xx, and a network drop (TypeError).
const classify = (failure) => {
  if (failure instanceof HttpFailure && (failure.status === 429 || failure.status >= 500)) {
    return { retryAfter: failure.retryAfter };
  }
  if (failure instanceof TypeError) return { retryAfter: null };
  return null;
};

function failing(failures, result = 'ok') {
  const reader = async () => {
    reader.calls++;
    if (failures.length) throw failures.shift();
    return result;
  };
  reader.calls = 0;
  return reader;
}

test('a Retry-After above thirty seconds is honoured, not cut short', async () => {
  const { module, waits, drain } = load();
  const read = failing([new HttpFailure(429, '60')]);
  const signal = new AbortController().signal;
  assert.equal(await drain(module.withRetry(signal, read, classify, { random: () => 0.5 })), 'ok');
  assert.equal(read.calls, 2);
  assert.equal(waits.length, 1);
  assert.ok(waits[0] >= 60_000, `waited ${waits[0]} ms for Retry-After: 60`);
});

test('Retry-After as an HTTP date is honoured as a minimum', async () => {
  const { module, waits, drain } = load();
  const now = Date.parse('Sun, 20 Dec 2026 12:00:00 GMT');
  const read = failing([new HttpFailure(503, 'Sun, 20 Dec 2026 12:01:30 GMT')]);
  const signal = new AbortController().signal;
  await drain(module.withRetry(signal, read, classify, { random: () => 0, now: () => now }));
  assert.ok(waits[0] >= 90_000, `waited ${waits[0]} ms`);
});

test('backoff without Retry-After is exponential with jitter', async () => {
  const delays = (random) => {
    const { module } = load();
    return [0, 1, 2, 3, 4].map((attempt) => module.exportRetryDelay(null, attempt, random, Date.now()));
  };
  const low = delays(() => 0);
  const high = delays(() => 0.999);
  for (let attempt = 0; attempt < 5; attempt++) {
    const base = 1000 * 2 ** attempt;
    assert.ok(low[attempt] >= base && high[attempt] < 2 * base, `attempt ${attempt}: ${low[attempt]}..${high[attempt]}`);
    assert.ok(high[attempt] > low[attempt], `attempt ${attempt} has no jitter`);
  }
});

test('repeated retries do not all wait exact powers of two', async () => {
  const { module, waits, drain } = load();
  const read = failing([new HttpFailure(503), new HttpFailure(503), new HttpFailure(503)]);
  const signal = new AbortController().signal;
  await drain(module.withRetry(signal, read, classify, { random: () => 0.37 }));
  assert.equal(waits.length, 3);
  assert.ok(waits.some((wait) => !Number.isInteger(Math.log2(wait / 1000))), `waits ${waits}`);
  assert.ok(waits[1] > waits[0] && waits[2] > waits[1], `waits ${waits} do not grow`);
});

test('a short Retry-After does not undercut the backoff for repeated throttling', async () => {
  const { module, waits, drain } = load();
  const read = failing([new HttpFailure(429, '1'), new HttpFailure(429, '1'), new HttpFailure(429, '1')]);
  const signal = new AbortController().signal;
  await drain(module.withRetry(signal, read, classify, { random: () => 0 }));
  assert.deepEqual(waits, [1000, 2000, 4000]);
});

test('a network drop is retried within the same budget and the read succeeds', async () => {
  const { module, drain } = load();
  const read = failing([new TypeError('Failed to fetch')]);
  const signal = new AbortController().signal;
  assert.equal(await drain(module.withRetry(signal, read, classify)), 'ok');
  assert.equal(read.calls, 2);
});

test('repeated network drops give up after the retry limit with the network error', async () => {
  const { module, drain } = load();
  const drop = new TypeError('Failed to fetch');
  const read = failing(Array.from({ length: 10 }, () => drop));
  const signal = new AbortController().signal;
  await assert.rejects(drain(module.withRetry(signal, read, classify)), (error) => error === drop);
  assert.equal(read.calls, module.EXPORT_RETRIES + 1);
});

test('a failure the classifier rejects is not retried', async () => {
  const { module, waits, drain } = load();
  const failure = new HttpFailure(404);
  const read = failing([failure]);
  const signal = new AbortController().signal;
  await assert.rejects(drain(module.withRetry(signal, read, classify)), (error) => error === failure);
  assert.equal(read.calls, 1);
  assert.equal(waits.length, 0);
});

test('a Retry-After beyond the retry limit ends with a clear error instead of retrying early', async () => {
  const { module, waits, drain } = load();
  const failure = new HttpFailure(429, '3600');
  const read = failing([failure]);
  const signal = new AbortController().signal;
  await assert.rejects(drain(module.withRetry(signal, read, classify)), (error) => {
    assert.ok(error instanceof module.ExportRetryLimitError);
    assert.equal(error.cause, failure);
    assert.match(error.message, /3600 s/);
    assert.match(error.message, /300 s/);
    return true;
  });
  assert.equal(read.calls, 1);
  assert.equal(waits.length, 0);
});

test('the total wait across consecutive retries is bounded', async () => {
  const { module, waits, drain } = load();
  const read = failing(Array.from({ length: 5 }, () => new HttpFailure(429, '120')));
  const signal = new AbortController().signal;
  await assert.rejects(drain(module.withRetry(signal, read, classify, { random: () => 0 })),
    (error) => error instanceof module.ExportRetryLimitError);
  assert.ok(waits.reduce((sum, wait) => sum + wait, 0) <= module.EXPORT_RETRY_BUDGET_MS, `waits ${waits}`);
  assert.equal(waits.length, 2);
});

test('aborting during a retry wait rejects and leaves no timer running', async () => {
  const { module, timers } = load();
  const read = failing([new HttpFailure(429, '60')]);
  const controller = new AbortController();
  const pending = module.withRetry(controller.signal, read, classify);
  for (let turn = 0; turn < 10 && timers.size === 0; turn++) await new Promise((resolve) => setImmediate(resolve));
  assert.equal(timers.size, 1);
  controller.abort(new Error('left the overview'));
  await assert.rejects(pending, /left the overview/);
  assert.equal(timers.size, 0);
  assert.equal(read.calls, 1);
});

test('a failure after abort is not retried and schedules no timer', async () => {
  const { module, timers, waits } = load();
  const controller = new AbortController();
  const read = async () => { controller.abort(new Error('aborted')); throw new TypeError('Failed to fetch'); };
  await assert.rejects(module.withRetry(controller.signal, read, classify));
  assert.equal(timers.size, 0);
  assert.equal(waits.length, 0);
});
