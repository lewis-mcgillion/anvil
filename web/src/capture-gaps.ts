export type GapEvidence = {
  reason?: string | null;
  expected_count?: number | null;
  recovery_evidence_events?: number | null;
};

export type GapRecovery = "recovered" | "partial" | "unrecovered";

// Only an exporter outage spools the events it loses, so only its gap can
// show recovery evidence. Every gap keeps the run incomplete: the evidence
// counts events a drain stored, not the events that were lost.
export function gapRecovery(gap: GapEvidence): GapRecovery {
  const delivered = gap.recovery_evidence_events ?? 0;
  if (gap.reason !== "exporter_failure" || !Number.isSafeInteger(delivered) || delivered <= 0) return "unrecovered";
  const expected = gap.expected_count;
  return typeof expected === "number" && Number.isSafeInteger(expected) && delivered >= expected
    ? "recovered" : "partial";
}

export function gapRecoveryLabel(gap: GapEvidence): string {
  const lost = typeof gap.expected_count === "number" ? `${gap.expected_count} reported lost` : "loss count unknown";
  const delivered = gap.recovery_evidence_events ?? 0;
  switch (gapRecovery(gap)) {
    case "recovered":
      return `Outage with recovery evidence (${lost}; ${delivered} events of this stream delivered later from a spool). ` +
        "Still incomplete: the server cannot confirm the lost events are among them.";
    case "partial":
      return `Outage with partial recovery evidence (${lost}; ${delivered} events of this stream delivered later from a spool). ` +
        "Still incomplete.";
    default:
      return `Unrecovered loss (${lost}; no events of this stream delivered from a spool). Still incomplete.`;
  }
}
