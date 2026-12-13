// Types mirror oncall_control_api.views. Paths are relative: the UI and the API share an origin.

export type IncidentStatus =
  | "open"
  | "investigating"
  | "awaiting_approval"
  | "mitigating"
  | "monitoring"
  | "resolved"
  | "failed"
  | "merged";

export interface IncidentSummary {
  id: string;
  title: string;
  status: IncidentStatus;
  severity: string;
  services: string[];
  opened_at: string;
  updated_at: string;
  resolved_at: string | null;
  alerts_firing: number;
  alerts_total: number;
}

export interface AlertView {
  id: string;
  alertname: string;
  service: string;
  severity: string;
  status: "firing" | "resolved";
  summary: string | null;
  starts_at: string;
  ends_at: string | null;
  labels: Record<string, string>;
}

export interface TimelineEvent {
  id: number;
  ts: string;
  type: string;
  payload: Record<string, unknown>;
}

export interface IncidentDetail extends IncidentSummary {
  alerts: AlertView[];
  events: TimelineEvent[];
}

async function getJson<T>(path: string): Promise<T> {
  const response = await fetch(path, { cache: "no-store" });
  if (!response.ok) {
    throw new Error(`${response.status} ${response.statusText}`);
  }
  return (await response.json()) as T;
}

export const fetchIncidents = (status?: string) =>
  getJson<IncidentSummary[]>(`/api/incidents${status ? `?status=${encodeURIComponent(status)}` : ""}`);

export const fetchIncident = (id: string) =>
  getJson<IncidentDetail>(`/api/incidents/${encodeURIComponent(id)}`);

export interface DecisionRequest {
  action: "approve" | "reject" | "ask";
  actor: string;
  reason?: string;
  question?: string;
}

export async function postDecision(id: string, body: DecisionRequest): Promise<void> {
  const response = await fetch(`/api/incidents/${encodeURIComponent(id)}/decision`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!response.ok) {
    const detail = await response.json().catch(() => null);
    throw new Error((detail && typeof detail === "object" && "detail" in detail && String(detail.detail)) || `${response.status} ${response.statusText}`);
  }
}
