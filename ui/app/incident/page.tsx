"use client";

import Link from "next/link";
import { useSearchParams } from "next/navigation";
import { Suspense, useEffect, useState } from "react";

import { ActionSummary, Flow, PostmortemSections } from "@/components/Flow";
import { ConnectionPill, SeverityDot, StatusBadge } from "@/components/StatusBadge";
import { Chip, Label, Meter } from "@/components/ui";
import { fetchIncident, postDecision, type IncidentDetail, type IncidentStatus, type IncidentSummary, type TimelineEvent } from "@/lib/api";
import { humanize, list, pct, type Proposal, type Report, reviewOutcome, STAGE_LABELS, stageOf } from "@/lib/events";
import { formatDuration, formatTime } from "@/lib/format";
import { useEventSource } from "@/lib/useEventSource";

function mergeEvents(current: TimelineEvent[], incoming: TimelineEvent[]): TimelineEvent[] {
  const seen = new Set(current.map((e) => e.id));
  const added = incoming.filter((e) => !seen.has(e.id));
  return added.length ? [...current, ...added].sort((a, b) => a.id - b.id) : current;
}

const ACTIVE: IncidentStatus[] = ["open", "investigating", "awaiting_approval", "mitigating"];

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

  const finished = [...detail.events].reverse().find((e) => e.type === "investigation_finished");
  const report = finished?.payload as Report | undefined;

  return (
    <>
      <p className="crumb">
        <Link href="/">← Incidents</Link>
      </p>
      <header className="incident-head">
        <div className="incident-title">
          <SeverityDot severity={detail.severity} />
          <h1>{detail.title}</h1>
          <StatusBadge status={detail.status} />
        </div>
        <ConnectionPill state={connection} />
      </header>
      <div className="chips incident-services">
        {detail.services.map((s) => (
          <Chip key={s}>{s}</Chip>
        ))}
      </div>

      <dl className="stats">
        <Stat label="Opened" value={formatTime(detail.opened_at)} />
        <Stat label="Duration" value={formatDuration(detail.opened_at, detail.resolved_at)} />
        <Stat label="Alerts firing" value={`${detail.alerts_firing} of ${detail.alerts_total}`} />
        <Stat label="Verified evidence" value={report ? String(report.evidence_count ?? 0) : "—"} />
        <Stat label="Model / tool calls" value={report?.spend ? `${report.spend.llm_calls ?? 0} / ${report.spend.tool_calls ?? 0}` : "—"} />
      </dl>

      <Headline detail={detail} report={report} incidentId={id} />

      <div className="layout">
        <section className="panel">
          <h2>Investigation flow</h2>
          <Flow events={detail.events} />
        </section>
        <aside className="panel aside">
          <h2>Alerts</h2>
          <ul className="alerts">
            {detail.alerts.map((a) => (
              <li key={a.id} className={a.status === "firing" ? "firing" : "resolved"}>
                <div className="alert-head">
                  <SeverityDot severity={a.severity} />
                  <strong>{a.service}</strong>
                  <span className={`state state-${a.status}`}>{a.status}</span>
                </div>
                <div className="muted small">{a.alertname}</div>
                {a.summary && <div className="small">{a.summary}</div>}
                <div className="muted small">
                  {formatTime(a.starts_at)}
                  {a.ends_at ? ` → ${formatTime(a.ends_at)}` : ""}
                </div>
              </li>
            ))}
          </ul>
        </aside>
      </div>
    </>
  );
}

function Stat({ label, value }: { label: string; value: string }) {
  return (
    <div className="stat">
      <dt>{label}</dt>
      <dd>{value}</dd>
    </div>
  );
}

/** The decision card while paused, a progress card while running, else the result. */
function Headline({ detail, report, incidentId }: { detail: IncidentDetail; report?: Report; incidentId: string }) {
  const proposed = [...detail.events].reverse().find((e) => e.type === "action_proposed");
  if (detail.status === "awaiting_approval" && proposed) {
    const review = [...detail.events].reverse().find((e) => e.type === "critic_verdict");
    const concerns = review && reviewOutcome(review.payload) === "concerns" ? list(review.payload.problems) : [];
    return <DecisionPanel incidentId={incidentId} proposal={proposed.payload as Proposal} concerns={concerns} />;
  }
  // Running: the incident is active and something happened after the last finished run
  // (a first run, or a new round after an operator question or a failed fix).
  const events = detail.events;
  const lastIndex = (test: (e: TimelineEvent) => boolean) => {
    for (let i = events.length - 1; i >= 0; i--) if (test(events[i])) return i;
    return -1;
  };
  const lastStep = lastIndex((e) => stageOf(e) !== null && e.type !== "investigation_finished");
  const lastFinish = lastIndex((e) => e.type === "investigation_finished");
  if (ACTIVE.includes(detail.status) && lastStep > lastFinish) {
    const stage = stageOf(events[lastStep]);
    return (
      <section className="hero hero-running">
        <span className="pulse" aria-hidden />
        <div>
          <Label>{detail.status === "mitigating" ? "Mitigating" : "Investigating"}</Label>
          <p className="lead">{stage ? `${STAGE_LABELS[stage]} in progress…` : "Working…"}</p>
        </div>
      </section>
    );
  }
  return report ? <ResultCard report={report} /> : null;
}

const OUTCOMES: Record<string, { label: string; tone: string }> = {
  resolved: { label: "resolved the incident", tone: "ok" },
  not_resolved: { label: "did not resolve it", tone: "bad" },
  rejected: { label: "rejected", tone: "neutral" },
  execution_failed: { label: "failed to apply", tone: "bad" },
  skipped: { label: "skipped", tone: "neutral" },
};

function ResultCard({ report: r }: { report: Report }) {
  const outcome = OUTCOMES[r.action_outcome ?? ""];
  const proposal = r.proposal;
  return (
    <section className="hero">
      <div className="hero-top">
        <div>
          <Label>Root cause</Label>
          <div className="hero-cause">{r.root_cause_service ?? "not found"}</div>
          <div className="chips">
            {r.category && <Chip tone="stage">{humanize(r.category)}</Chip>}
            {r.complete === false ? <Chip tone="warn">partial</Chip> : <Chip tone="ok">complete</Chip>}
          </div>
        </div>
        {r.confidence != null && (
          <div className="hero-confidence">
            <Label>Confidence</Label>
            <div className="big">{pct(r.confidence)}</div>
            <Meter value={r.confidence} label="confidence" />
          </div>
        )}
      </div>
      {r.summary && <p className="lead">{r.summary}</p>}

      {proposal && proposal.action && proposal.status !== "none" && (
        <div className="hero-block">
          <div className="hero-block-head">
            <Label>Fix</Label>
            {outcome && <Chip tone={outcome.tone}>{outcome.label}</Chip>}
          </div>
          <ActionSummary proposal={proposal} />
        </div>
      )}

      {r.review?.outcome === "concerns" && (r.review.problems ?? []).length > 0 && (
        <div className="hero-block">
          <div className="hero-block-head">
            <Label>Review</Label>
            <Chip tone="bad">concerns</Chip>
          </div>
          <ul className="bullets">
            {(r.review.problems ?? []).map((c, i) => (
              <li key={i}>{c}</li>
            ))}
          </ul>
        </div>
      )}
      {r.postmortem && (
        <div className="hero-block">
          <Label>Postmortem</Label>
          <PostmortemSections postmortem={r.postmortem} />
        </div>
      )}

      {r.alternatives && r.alternatives.length > 0 && (
        <details className="disclosure">
          <summary>Alternatives considered · {r.alternatives.length}</summary>
          <ul className="bullets">
            {r.alternatives.map((a, i) => (
              <li key={i}>{a}</li>
            ))}
          </ul>
        </details>
      )}
      {r.halted && r.halted.length > 0 && <p className="error small">Stopped early: {r.halted.join("; ")}</p>}
    </section>
  );
}

function DecisionPanel({ incidentId, proposal, concerns }: { incidentId: string; proposal: Proposal; concerns: string[] }) {
  const [actor, setActor] = useState("");
  const [note, setNote] = useState("");
  const [submitting, setSubmitting] = useState<"approve" | "reject" | "ask" | null>(null);
  const [error, setError] = useState<string | null>(null);

  async function decide(action: "approve" | "reject" | "ask") {
    if (!actor.trim()) {
      setError("Enter your name first.");
      return;
    }
    if (action === "ask" && !note.trim()) {
      setError("Enter a question.");
      return;
    }
    setSubmitting(action);
    setError(null);
    try {
      await postDecision(incidentId, {
        action,
        actor: actor.trim(),
        reason: action === "reject" ? note.trim() || undefined : undefined,
        question: action === "ask" ? note.trim() : undefined,
      });
      // The SSE stream delivers the resulting status and timeline changes; nothing else to do.
    } catch (e) {
      setError(String(e));
      setSubmitting(null);
    }
  }

  return (
    <section className="hero hero-decision">
      <div className="hero-block-head">
        <Label>Approval needed</Label>
        <Chip tone="wait">awaiting your decision</Chip>
      </div>
      <ActionSummary proposal={proposal} />
      {concerns.length > 0 && (
        <div className="concerns">
          <Label>The final review was not convinced</Label>
          <ul className="bullets">
            {concerns.map((c, i) => (
              <li key={i}>{c}</li>
            ))}
          </ul>
        </div>
      )}
      <div className="decision-form">
        <input className="input" placeholder="Your name" value={actor} onChange={(e) => setActor(e.target.value)} disabled={submitting !== null} />
        <textarea
          className="input"
          placeholder="Reason (optional, for reject) or question (for ask)"
          value={note}
          onChange={(e) => setNote(e.target.value)}
          disabled={submitting !== null}
        />
      </div>
      <div className="decision-actions">
        <button className="btn btn-primary" onClick={() => decide("approve")} disabled={submitting !== null}>
          {submitting === "approve" ? "Approving…" : "Approve"}
        </button>
        <button className="btn" onClick={() => decide("reject")} disabled={submitting !== null}>
          {submitting === "reject" ? "Rejecting…" : "Reject"}
        </button>
        <button className="btn btn-ghost" onClick={() => decide("ask")} disabled={submitting !== null}>
          {submitting === "ask" ? "Asking…" : "Ask a question"}
        </button>
      </div>
      {error && <p className="error small">{error}</p>}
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
