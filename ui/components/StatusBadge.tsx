import type { IncidentStatus } from "@/lib/api";

const LABELS: Record<IncidentStatus, string> = {
  open: "Open",
  investigating: "Investigating",
  awaiting_approval: "Awaiting approval",
  mitigating: "Mitigating",
  monitoring: "Monitoring",
  resolved: "Resolved",
  failed: "Failed",
  merged: "Merged",
};

export function StatusBadge({ status }: { status: IncidentStatus }) {
  return <span className={`badge badge-${status}`}>{LABELS[status] ?? status}</span>;
}

export function SeverityDot({ severity }: { severity: string }) {
  return <span className={`dot dot-${severity}`} title={severity} aria-label={severity} />;
}

export function ConnectionPill({ state }: { state: "connecting" | "live" | "reconnecting" }) {
  return <span className={`pill pill-${state}`}>{state === "live" ? "Live" : state === "connecting" ? "Connecting" : "Reconnecting"}</span>;
}
