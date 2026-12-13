import type { TimelineEvent } from "./api";

export function formatTime(iso: string): string {
  return new Date(iso).toLocaleString(undefined, {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
}

export function formatDuration(fromIso: string, toIso: string | null): string {
  const end = toIso ? new Date(toIso).getTime() : Date.now();
  const seconds = Math.max(0, Math.round((end - new Date(fromIso).getTime()) / 1000));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${seconds % 60}s`;
  return `${Math.floor(minutes / 60)}h ${minutes % 60}m`;
}

const str = (value: unknown): string => (typeof value === "string" ? value : "");
const list = (value: unknown): string[] => (Array.isArray(value) ? value.map(String) : []);

/** One human-readable line per timeline event. Unknown types fall back to their raw name. */
export function describeEvent(event: TimelineEvent): { title: string; detail?: string } {
  const p = event.payload;
  switch (event.type) {
    case "incident_opened":
      return { title: `Incident opened on ${str(p.service)}` };
    case "alert_attached":
      return { title: `${str(p.alertname)} firing on ${str(p.service)}`, detail: str(p.summary) || undefined };
    case "alert_resolved":
      return { title: `${str(p.alertname)} resolved on ${str(p.service)}` };
    case "all_alerts_resolved":
      return { title: "All alerts resolved" };
    case "incident_merged":
      return { title: "Merged in another incident", detail: `Also covers: ${list(p.absorbed_services).join(", ")}` };
    case "merged_into_incident":
      return { title: "Merged into another incident", detail: str(p.survivor_incident_id) || undefined };
    case "status_changed":
      return { title: `Status ${str(p.from)} → ${str(p.to)}`, detail: str(p.reason) || undefined };
    case "investigation_started":
      return { title: p.resumed ? "Investigation resumed" : "Investigation started" };
    case "context_loaded":
      return { title: "Context loaded", detail: list(p.runbooks).length ? `Runbooks: ${list(p.runbooks).join("; ")}` : undefined };
    case "triage_completed":
      return { title: `Triage: ${list(p.investigators).join(", ")}`, detail: str(p.summary) || undefined };
    case "investigator_finished": {
      const evidence = list(p.evidence);
      const rejected = typeof p.rejected === "number" && p.rejected > 0 ? ` (${p.rejected} rejected)` : "";
      return {
        title: `${str(p.domain)} investigator: ${evidence.length} evidence${rejected}`,
        detail: str(p.question) ? `Q: ${str(p.question)}${evidence.length ? " · " + evidence.join(" · ") : ""}` : evidence.join(" · ") || undefined,
      };
    }
    case "investigator_failed":
      return { title: `${str(p.domain)} investigator failed`, detail: str(p.reason) || undefined };
    case "hypotheses_ranked": {
      const hs = Array.isArray(p.hypotheses) ? (p.hypotheses as Record<string, unknown>[]) : [];
      return {
        title: "Hypotheses ranked",
        detail: hs.map((h, i) => `${i + 1}. ${str(h.statement)} (${str(h.root_cause_service)}, ${Math.round(Number(h.confidence) * 100)}%)`).join("  "),
      };
    }
    case "critic_verdict":
      return {
        title: p.accept ? "Review: accepted" : "Review: needs more evidence",
        detail: [...list(p.problems), ...(Array.isArray(p.gaps) ? (p.gaps as Record<string, unknown>[]).map((g) => `${str(g.domain)}: ${str(g.question)}`) : [])].join(" · ") || undefined,
      };
    case "action_proposed":
      return p.status === "proposed"
        ? { title: `Proposed: ${str(p.action)}`, detail: `${JSON.stringify(p.arguments)} · ${str(p.rationale)}` }
        : { title: "No action proposed", detail: str(p.reason) || str(p.rationale) || undefined };
    case "decision_recorded":
      return { title: `Decision: ${str(p.action)} by ${str(p.actor)}`, detail: str(p.reason) || str(p.question) || undefined };
    case "action_executed":
      return { title: `Executed: ${str(p.action)}`, detail: `${JSON.stringify(p.arguments)}${p.approved_by ? ` · approved by ${str(p.approved_by)}` : ""}` };
    case "action_execution_failed":
      return { title: `Execution failed: ${str(p.action)}`, detail: str(p.error) || undefined };
    case "verify_completed": {
      const ratios = p.error_ratios && typeof p.error_ratios === "object" ? Object.entries(p.error_ratios as Record<string, unknown>) : [];
      const measured = ratios.map(([s, r]) => `${s} ${r == null ? "no traffic" : `${(Number(r) * 100).toFixed(1)}%`}`).join(", ");
      return {
        title: p.recovered ? "Verified: recovered" : p.retry ? "Verified: not recovered, retrying" : "Verified: not recovered",
        detail: [`alerts firing: ${String(p.alerts_firing)}`, measured && `error ratio: ${measured}`, str(p.reason)].filter(Boolean).join(" · "),
      };
    }
    case "postmortem_written":
      return { title: "Postmortem written", detail: str(p.summary) || undefined };
    case "investigation_finished":
      return {
        title: p.complete === false ? "Investigation finished (partial)" : "Investigation finished",
        detail: str(p.summary) || list(p.halted).join("; ") || undefined,
      };
    default:
      return { title: event.type.replaceAll("_", " "), detail: JSON.stringify(p) };
  }
}
