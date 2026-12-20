// Retry rules for the recording export's idempotent reads (the job status and
// the archive), following docs/api-contract.md "Retries and throttling":
//
// - A failure the caller classifies as retryable (429, 5xx or a network drop)
//   is retried up to EXPORT_RETRIES times in a row.
// - Each wait is exponential backoff with jitter: attempt n waits between
//   EXPORT_BACKOFF_BASE_MS * 2^n and twice that.
// - A Retry-After (delay-seconds or HTTP-date) is a minimum: the wait is the
//   larger of Retry-After and the jittered backoff, never shorter.
// - The waits of one read's consecutive retries add up to at most
//   EXPORT_RETRY_BUDGET_MS. A wait that would pass it ends the read with an
//   ExportRetryLimitError instead of retrying early.
//
// Waits stop when the signal aborts: the timer is cleared and nothing retries.

export const EXPORT_POLL_MS = 500;
export const EXPORT_RETRIES = 5;
export const EXPORT_BACKOFF_BASE_MS = 1000;
export const EXPORT_RETRY_BUDGET_MS = 300_000;

// null: do not retry. Otherwise the failure's Retry-After header, if any.
export type RetryDecision = { retryAfter: string | null } | null;

export type RetryOptions = { random?: () => number; now?: () => number };

export class ExportRetryLimitError extends Error {
  constructor(public readonly waitMs: number, public readonly budgetMs: number, cause: unknown) {
    super(`the server asked to wait ${Math.ceil(waitMs / 1000)} s in all before retrying, longer than ` +
      `the dashboard waits (${Math.round(budgetMs / 1000)} s). Try the export again later.`, { cause });
    this.name = "ExportRetryLimitError";
  }
}

// Milliseconds a Retry-After header asks for, or null when absent or invalid.
export function retryAfterMs(header: string | null, now: number): number | null {
  const value = header?.trim();
  if (!value) return null;
  if (/^\d+(\.\d+)?$/.test(value)) return Number(value) * 1000;
  const date = Date.parse(value);
  return Number.isFinite(date) ? Math.max(0, date - now) : null;
}

export function exportRetryDelay(retryAfter: string | null, attempt: number,
                                 random: () => number, now: number): number {
  const base = EXPORT_BACKOFF_BASE_MS * 2 ** attempt;
  const jitter = Math.min(Math.max(random(), 0), 1);
  const backoff = Math.round(base * (1 + jitter));
  return Math.max(retryAfterMs(retryAfter, now) ?? 0, Math.min(backoff, 2 * base - 1));
}

export function pause(milliseconds: number, signal: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    if (signal.aborted) {
      reject(signal.reason);
      return;
    }
    // The listener is removed when the timer fires, so polling does not
    // accumulate one abort listener per pause.
    const onAbort = () => { clearTimeout(timer); reject(signal.reason); };
    const timer = setTimeout(() => { signal.removeEventListener("abort", onAbort); resolve(); }, milliseconds);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

export async function withRetry<T>(signal: AbortSignal, read: () => Promise<T>,
                                   classify: (failure: unknown) => RetryDecision,
                                   options: RetryOptions = {}): Promise<T> {
  const random = options.random ?? Math.random;
  const now = options.now ?? Date.now;
  let waited = 0;
  for (let attempt = 0; ; attempt++) {
    try {
      return await read();
    } catch (failure: unknown) {
      if (signal.aborted) throw signal.reason ?? failure;
      const decision = classify(failure);
      if (!decision || attempt >= EXPORT_RETRIES) throw failure;
      const delay = exportRetryDelay(decision.retryAfter, attempt, random, now());
      if (waited + delay > EXPORT_RETRY_BUDGET_MS) {
        throw new ExportRetryLimitError(waited + delay, EXPORT_RETRY_BUDGET_MS, failure);
      }
      waited += delay;
      await pause(delay, signal);
    }
  }
}
