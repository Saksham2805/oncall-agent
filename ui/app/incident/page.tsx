"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";

import { ConnectionPill, SeverityDot, StatusBadge } from "@/components/StatusBadge";
import { fetchIncident, type IncidentDetail, type IncidentSummary, type TimelineEvent } from "@/lib/api";
import { describeEvent, formatDuration, formatTime } from "@/lib/format";
import { useEventSource } from "@/lib/useEventSource";

function mergeEvents(current: TimelineEvent[], incoming: TimelineEvent[]): TimelineEvent[] {
  const seen = new Set(current.map((e) => e.id));
  const added = incoming.filter((e) => !seen.has(e.id));
  return added.length ? [...current, ...added].sort((a, b) => a.id - b.id) : current;
}

function IncidentView({ id }: { id: string }) {
  const [detail, setDetail] = useState<IncidentDetail | null>(null);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    fetchIncident(id).then(setDetail).catch((e: unknown) => setError(String(e)));
  }, [id]);

  // Start streaming after the first load, from the newest event we already have.
  const after = detail?.events.at(-1)?.id ?? 0;
  const streamUrl = detail ? `/api/incidents/${id}/stream?after=${after}` : null;
  const connection = useEventSource(streamUrl, {
    incident: (data) => {
      const summary = data as IncidentSummary;
      setDetail((d) => (d ? { ...d, ...summary } : d));
    },
    timeline: (data) => {
      const event = data as TimelineEvent;
      setDetail((d) => (d ? { ...d, events: mergeEvents(d.events, [event]) } : d));
      // Alert state lives on the alerts list; refresh it when an alert changes.
      if (event.type.startsWith("alert_")) {
        fetchIncident(id).then((fresh) => setDetail((d) => (d ? { ...d, alerts: fresh.alerts } : d)));
      }
    },
  });

  if (error) return <p className="error">Could not load incident: {error}</p>;
  if (!detail) return <p className="muted">Loading…</p>;

  return (
    <>
      <p className="crumb"><Link href="/">← Incidents</Link></p>
      <div className="toolbar">
        <h1><SeverityDot severity={detail.severity} /> {detail.title}</h1>
        <ConnectionPill state={connection} />
      </div>

      <dl className="facts">
        <div><dt>Status</dt><dd><StatusBadge status={detail.status} /></dd></div>
        <div><dt>Services</dt><dd>{detail.services.join(", ")}</dd></div>
        <div><dt>Opened</dt><dd>{formatTime(detail.opened_at)}</dd></div>
        <div><dt>Duration</dt><dd>{formatDuration(detail.opened_at, detail.resolved_at)}</dd></div>
        <div><dt>Alerts firing</dt><dd>{detail.alerts_firing} of {detail.alerts_total}</dd></div>
      </dl>

      <InvestigationCard events={detail.events} />

      <div className="columns">
        <section>
          <h2>Timeline</h2>
          <ol className="timeline">
            {detail.events.map((event) => {
              const { title, detail: extra } = describeEvent(event);
              return (
                <li key={event.id} className={`tl tl-${event.type}`}>
                  <time>{formatTime(event.ts)}</time>
                  <div>
                    <div className="tl-title">{title}</div>
                    {extra && <div className="muted tl-detail">{extra}</div>}
                  </div>
                </li>
              );
            })}
          </ol>
        </section>

        <section>
          <h2>Alerts</h2>
          <ul className="alerts">
            {detail.alerts.map((a) => (
              <li key={a.id} className={a.status === "firing" ? "firing" : "resolved"}>
                <div className="alert-head">
                  <SeverityDot severity={a.severity} />
                  <strong>{a.alertname}</strong>
                  <span className="muted">{a.service}</span>
                  <span className={`state state-${a.status}`}>{a.status}</span>
                </div>
                {a.summary && <div className="muted">{a.summary}</div>}
                <div className="muted small">since {formatTime(a.starts_at)}{a.ends_at ? ` · ended ${formatTime(a.ends_at)}` : ""}</div>
              </li>
            ))}
          </ul>
        </section>
      </div>
    </>
  );
}

type Report = {
  complete?: boolean;
  halted?: string[];
  root_cause_service?: string | null;
  category?: string | null;
  confidence?: number | null;
  summary?: string;
  alternatives?: string[];
  proposal?: { status?: string; action?: string; arguments?: Record<string, unknown>; rationale?: string; reason?: string } | null;
  evidence_count?: number;
  spend?: { llm_calls?: number; tool_calls?: number; cost_usd?: number };
};

/** The latest investigation result, from its investigation_finished event. */
function InvestigationCard({ events }: { events: TimelineEvent[] }) {
  const last = [...events].reverse().find((e) => e.type === "investigation_finished");
  if (!last) return null;
  const r = last.payload as Report;
  const proposal = r.proposal;
  return (
    <section className="report">
      <h2>Investigation {r.complete === false ? "(partial)" : ""}</h2>
      {r.root_cause_service ? (
        <p className="report-cause">
          <strong>{r.root_cause_service}</strong>
          <span className="muted"> · {r.category?.replaceAll("_", " ")} · {Math.round((r.confidence ?? 0) * 100)}% confidence</span>
        </p>
      ) : null}
      <p>{r.summary}</p>
      {r.alternatives && r.alternatives.length > 0 && (
        <p className="muted small">Alternatives considered: {r.alternatives.join("; ")}</p>
      )}
      {proposal && (
        <p className="report-action">
          {proposal.status === "proposed"
            ? <>Proposed fix: <code>{proposal.action}</code> <code>{JSON.stringify(proposal.arguments)}</code> <span className="muted">(awaiting approval, Phase 5)</span></>
            : <>No action proposed{proposal.reason ? `: ${proposal.reason}` : ""}</>}
        </p>
      )}
      {r.halted && r.halted.length > 0 && <p className="error small">Stopped early: {r.halted.join("; ")}</p>}
      <p className="muted small">
        {r.evidence_count ?? 0} verified evidence · {r.spend?.llm_calls ?? 0} model calls · {r.spend?.tool_calls ?? 0} tool calls · ${(r.spend?.cost_usd ?? 0).toFixed(4)}
      </p>
    </section>
  );
}

function IncidentPageInner() {
  const id = useSearchParams().get("id");
  if (!id) return <p className="error">Missing incident id.</p>;
  return <IncidentView id={id} />;
}

export default function IncidentPage() {
  return (
    <Suspense fallback={<p className="muted">Loading…</p>}>
      <IncidentPageInner />
    </Suspense>
  );
}
