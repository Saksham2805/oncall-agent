"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";

import { ConnectionPill, SeverityDot, StatusBadge } from "@/components/StatusBadge";
import { fetchIncidents, type IncidentSummary } from "@/lib/api";
import { formatDuration, formatTime } from "@/lib/format";
import { useEventSource } from "@/lib/useEventSource";

type Filter = "active" | "all";

function upsert(list: IncidentSummary[], incident: IncidentSummary): IncidentSummary[] {
  const rest = list.filter((i) => i.id !== incident.id);
  return [incident, ...rest].sort((a, b) => b.opened_at.localeCompare(a.opened_at));
}

export default function IncidentsPage() {
  const [filter, setFilter] = useState<Filter>("active");
  const [incidents, setIncidents] = useState<IncidentSummary[] | null>(null);
  const [error, setError] = useState<string | null>(null);

  const load = useCallback(() => {
    fetchIncidents(filter === "active" ? "active" : undefined)
      .then((list) => {
        setIncidents(list);
        setError(null);
      })
      .catch((e: unknown) => setError(String(e)));
  }, [filter]);

  useEffect(load, [load]);

  const connection = useEventSource("/api/stream", {
    incident: (data) => {
      const incident = data as IncidentSummary;
      setIncidents((current) => {
        if (current === null) return current;
        const closed = incident.status === "resolved" || incident.status === "failed";
        if (filter === "active" && closed) return current.filter((i) => i.id !== incident.id);
        return upsert(current, incident);
      });
    },
    resync: () => load(),
  });

  return (
    <>
      <div className="toolbar">
        <h1>Incidents</h1>
        <div className="toolbar-right">
          <div className="segmented" role="tablist" aria-label="Filter">
            {(["active", "all"] as const).map((f) => (
              <button key={f} role="tab" aria-selected={filter === f} className={filter === f ? "on" : ""} onClick={() => setFilter(f)}>
                {f === "active" ? "Active" : "All"}
              </button>
            ))}
          </div>
          <ConnectionPill state={connection} />
        </div>
      </div>

      {error && <p className="error">Could not load incidents: {error}</p>}
      {incidents === null && !error && <p className="muted">Loading…</p>}
      {incidents?.length === 0 && (
        <div className="empty">
          <p>No {filter === "active" ? "active " : ""}incidents.</p>
          <p className="muted">Inject a fault with <code>uv run chaos inject F01</code> and one appears here within a few minutes.</p>
        </div>
      )}

      {incidents && incidents.length > 0 && (
        <div className="table-wrap">
        <table className="table">
          <thead>
            <tr>
              <th aria-label="Severity" />
              <th>Incident</th>
              <th>Status</th>
              <th>Services</th>
              <th className="num">Alerts</th>
              <th>Opened</th>
              <th className="num">Duration</th>
            </tr>
          </thead>
          <tbody>
            {incidents.map((i) => (
              <tr key={i.id}>
                <td><SeverityDot severity={i.severity} /></td>
                <td><Link href={`/incident/?id=${i.id}`}>{i.title}</Link></td>
                <td><StatusBadge status={i.status} /></td>
                <td className="services">{i.services.join(", ")}</td>
                <td className="num">{i.alerts_firing} / {i.alerts_total}</td>
                <td className="muted">{formatTime(i.opened_at)}</td>
                <td className="num muted">{formatDuration(i.opened_at, i.resolved_at)}</td>
              </tr>
            ))}
          </tbody>
        </table>
        </div>
      )}
    </>
  );
}
