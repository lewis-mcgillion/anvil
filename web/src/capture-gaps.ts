export type GapEvidence = {
  stream_id?: string;
  reason?: string | null;
  expected_count?: number | null;
  recovery_evidence_events?: number | null;
};

export type GapRecovery = "recovered" | "partial" | "unrecovered";

const count = (value: number | null | undefined) =>
  typeof value === "number" && Number.isSafeInteger(value) && value >= 0 ? value : undefined;

// The server counts spool deliveries once per stream and reports that same
// count on every gap of the stream, so the losses it is weighed against are
// those of all the stream's outages among `gaps` (the gaps loaded with it).
function streamLoss(gap: GapEvidence, gaps: readonly GapEvidence[]): number | undefined {
  const outages = gaps.filter((peer) => peer !== gap && peer.reason === "exporter_failure" &&
    peer.stream_id === gap.stream_id);
  let total = 0;
  for (const outage of [gap, ...outages]) {
    const expected = count(outage.expected_count);
    if (expected === undefined) return undefined;
    total += expected;
  }
  return total;
}

// `more` says the API has gaps after `gaps`. It lists them in stream and
// sequence order, so only the stream of the last loaded gap can have more on
// a page not loaded, and its loss total may be larger than the one loaded.
function streamUnloaded(gap: GapEvidence, gaps: readonly GapEvidence[], more: boolean): boolean {
  return more && gap.stream_id === gaps[gaps.length - 1]?.stream_id;
}

// Only an exporter outage spools the events it loses, so only its gap can
// show recovery evidence. Every gap keeps the run incomplete: the evidence
// counts events a drain stored, not the events that were lost.
export function gapRecovery(gap: GapEvidence, gaps: readonly GapEvidence[] = [gap], more = false): GapRecovery {
  const delivered = count(gap.recovery_evidence_events) ?? 0;
  if (gap.reason !== "exporter_failure" || delivered <= 0) return "unrecovered";
  const expected = streamLoss(gap, gaps);
  return expected !== undefined && delivered >= expected && !streamUnloaded(gap, gaps, more)
    ? "recovered" : "partial";
}

export function gapRecoveryLabel(gap: GapEvidence, gaps: readonly GapEvidence[] = [gap], more = false): string {
  const lost = typeof gap.expected_count === "number" ? `${gap.expected_count} reported lost` : "loss count unknown";
  const shared = streamLoss(gap, gaps);
  const outages = gaps.filter((peer) => peer.reason === "exporter_failure" && peer.stream_id === gap.stream_id &&
    peer !== gap).length + 1;
  const streamLost = (outages > 1 ? (shared !== undefined ? `; ${shared} reported lost on this stream` :
    "; loss count of this stream unknown") : "") +
    (streamUnloaded(gap, gaps, more) ? "; more gaps of this stream may be on a page not loaded" : "");
  const delivered = count(gap.recovery_evidence_events) ?? 0;
  const evidence = delivered > 0
    ? `${delivered} events of this stream delivered from a spool, a count shared by every gap of this stream`
    : "no events of this stream delivered from a spool";
  switch (gapRecovery(gap, gaps, more)) {
    case "recovered":
      return `Outage with recovery evidence (${lost}${streamLost}; ${evidence}). ` +
        "Still incomplete: the server cannot confirm the lost events are among them.";
    case "partial":
      return `Outage with partial recovery evidence (${lost}${streamLost}; ${evidence}). Still incomplete.`;
    default:
      return gap.reason === "exporter_failure" || delivered === 0
        ? `Unrecovered loss (${lost}; ${evidence}). Still incomplete.`
        : `Unrecovered loss (${lost}; ${evidence}; a loss of this kind is never spooled, so they are not ` +
          "evidence of its recovery). Still incomplete.";
  }
}
