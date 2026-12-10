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
    case "status_changed":
      return { title: `Status ${str(p.from)} → ${str(p.to)}`, detail: str(p.reason) || undefined };
    case "investigation_finished":
      return { title: "Investigation finished", detail: str(p.summary) || undefined };
    default:
      return { title: event.type.replaceAll("_", " "), detail: JSON.stringify(p) };
  }
}
