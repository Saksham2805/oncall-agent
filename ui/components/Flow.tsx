import type { TimelineEvent } from "@/lib/api";
import {
  changeOf,
  gaps,
  humanize,
  hypotheses,
  list,
  num,
  pct,
  type Postmortem,
  type Proposal,
  roundLabel,
  REVIEW_LABELS,
  reviewOutcome,
  STAGE_LABELS,
  stageOf,
  str,
} from "@/lib/events";
import { describeEvent, formatTime } from "@/lib/format";

import { Change, Chip, ClampedList, EvidenceText, Label, Meter, Refs } from "./ui";

type Item =
  | { kind: "event"; event: TimelineEvent }
  | { kind: "round"; round: number; events: TimelineEvent[]; first: TimelineEvent };

const INVESTIGATOR = new Set(["investigator_finished", "investigator_failed"]);

/** Events in order, with each round's investigators gathered at the round's first event. */
function buildFlow(events: TimelineEvent[]): Item[] {
  const rounds = new Map<number, TimelineEvent[]>();
  for (const e of events) {
    if (INVESTIGATOR.has(e.type)) {
      const round = num(e.payload.round) ?? 0;
      rounds.set(round, [...(rounds.get(round) ?? []), e]);
    }
  }
  const placed = new Set<number>();
  const items: Item[] = [];
  for (const e of events) {
    if (!INVESTIGATOR.has(e.type)) {
      items.push({ kind: "event", event: e });
      continue;
    }
    const round = num(e.payload.round) ?? 0;
    if (!placed.has(round)) {
      placed.add(round);
      items.push({ kind: "round", round, events: rounds.get(round) ?? [], first: e });
    }
  }
  return items;
}

export function Flow({ events }: { events: TimelineEvent[] }) {
  const items = buildFlow(events);
  return (
    <ol className="flow">
      {items.map((item) => {
        const event = item.kind === "round" ? item.first : item.event;
        const stage = stageOf(event);
        const rich = item.kind === "round" || RICH[event.type] !== undefined;
        return (
          <li key={event.id} className={`flow-item stage-${stage ?? "status"} ${rich ? "is-rich" : "is-compact"}`}>
            <time className="flow-time">{formatTime(event.ts)}</time>
            <div className="flow-body">
              {item.kind === "round" ? <RoundCard round={item.round} events={item.events} /> : <EventView event={event} />}
            </div>
          </li>
        );
      })}
    </ol>
  );
}

function EventView({ event }: { event: TimelineEvent }) {
  const View = RICH[event.type] ?? ROWS[event.type];
  if (View) return <View payload={event.payload} stage={stageOf(event)} />;
  const { title, detail } = describeEvent(event);
  return (
    <div className="compact">
      <span className="compact-title">{title}</span>
      {detail && <span className="compact-detail">{detail}</span>}
    </div>
  );
}

type P = { payload: Record<string, unknown>; stage?: ReturnType<typeof stageOf> };

function CardHead({ stage, title, children }: { stage?: P["stage"]; title: string; children?: React.ReactNode }) {
  return (
    <header className="card-head">
      {stage && <span className="stage-tag">{STAGE_LABELS[stage]}</span>}
      <h3>{title}</h3>
      {children && <div className="card-head-right">{children}</div>}
    </header>
  );
}

function ContextCard({ payload, stage }: P) {
  const runbooks = list(payload.runbooks);
  const similar = num(payload.similar_incidents) ?? 0;
  return (
    <article className="card">
      <CardHead stage={stage} title="Context loaded" />
      <div className="row">
        <Label>Runbooks</Label>
        <div className="chips">{runbooks.length ? runbooks.map((r) => <Chip key={r}>{r}</Chip>) : <span className="muted">none matched</span>}</div>
      </div>
      <div className="row">
        <Label>Past incidents</Label>
        <span>{similar ? `${similar} similar` : "none"}</span>
      </div>
    </article>
  );
}

function TriageCard({ payload, stage }: P) {
  return (
    <article className="card">
      <CardHead stage={stage} title="Triage plan" />
      {str(payload.summary) && <p className="lead">{str(payload.summary)}</p>}
      <div className="row">
        <Label>Investigators</Label>
        <div className="chips">
          {list(payload.investigators).map((d) => (
            <Chip key={d} tone="stage">
              {d}
            </Chip>
          ))}
        </div>
      </div>
      <div className="row">
        <Label>Focus</Label>
        <div className="chips">
          {list(payload.focus_services).map((s) => (
            <Chip key={s}>{s}</Chip>
          ))}
        </div>
      </div>
      {list(payload.initial_hypotheses).length > 0 && (
        <div className="row row-top">
          <Label>Initial ideas</Label>
          <ClampedList items={list(payload.initial_hypotheses)} visible={2} />
        </div>
      )}
    </article>
  );
}

function RoundCard({ round, events }: { round: number; events: TimelineEvent[] }) {
  const question = events.map((e) => str(e.payload.question)).find(Boolean);
  const evidence = events.reduce((n, e) => n + list(e.payload.evidence).length, 0);
  return (
    <article className="card">
      <CardHead stage="investigation" title={roundLabel(round)}>
        <span className="muted small">
          {events.length} investigators · {evidence} evidence
        </span>
      </CardHead>
      {question && round > 0 && (
        <p className="callout">
          <EvidenceText text={question} />
        </p>
      )}
      <div className="tiles">
        {events.map((e) => (
          <InvestigatorTile key={e.id} event={e} />
        ))}
      </div>
    </article>
  );
}

function InvestigatorTile({ event }: { event: TimelineEvent }) {
  const p = event.payload;
  const evidence = list(p.evidence);
  const rejected = num(p.rejected) ?? 0;
  const failed = event.type === "investigator_failed";
  return (
    <section className={`tile ${failed ? "tile-failed" : ""}`}>
      <header className="tile-head">
        <span className="tile-name">{str(p.domain)}</span>
        {failed ? (
          <Chip tone="bad">failed</Chip>
        ) : (
          <span className="muted small">
            {num(p.tool_calls) ?? 0} calls · {evidence.length} evidence
          </span>
        )}
        {rejected > 0 && (
          <Chip tone="warn" title="Claims whose quote was not found in any tool result">
            {rejected} rejected
          </Chip>
        )}
      </header>
      {failed ? <p className="muted small">{str(p.reason)}</p> : evidence.length ? <ClampedList items={evidence} visible={3} /> : <p className="muted small">No verified evidence.</p>}
    </section>
  );
}

function HypothesesCard({ payload, stage }: P) {
  const hs = hypotheses(payload);
  const timeline = list(payload.timeline);
  return (
    <article className="card">
      <CardHead stage={stage} title="Hypotheses ranked" />
      <ol className="hypotheses">
        {hs.map((h, i) => (
          <li key={i} className={i === 0 ? "top" : ""}>
            <span className="rank">{i + 1}</span>
            <div className="hyp">
              <p className="hyp-statement">
                <EvidenceText text={h.statement} />
              </p>
              <div className="hyp-meta">
                <Chip tone="stage">{h.root_cause_service}</Chip>
                <Chip>{humanize(h.category)}</Chip>
                <span className="confidence">
                  <Meter value={h.confidence} label="confidence" />
                  <span className="small">{pct(h.confidence)}</span>
                </span>
                <Refs ids={h.supporting} />
                <Refs ids={h.contradicting} tone="against" />
              </div>
            </div>
          </li>
        ))}
      </ol>
      {timeline.length > 0 && (
        <details className="disclosure">
          <summary>Timeline · {timeline.length} entries</summary>
          <ol className="mini-timeline">
            {timeline.map((t, i) => (
              <li key={i}>
                <EvidenceText text={t} />
              </li>
            ))}
          </ol>
        </details>
      )}
    </article>
  );
}

function CriticCard({ payload, stage }: P) {
  const outcome = reviewOutcome(payload);
  const { label, tone } = REVIEW_LABELS[outcome];
  const accepted = outcome === "accepted";
  const problems = list(payload.problems).filter((p) => p !== "review loop limit reached");
  const gs = gaps(payload);
  return (
    <article className="card">
      <CardHead stage={stage} title={payload.final === true ? "Final review" : "Review"}>
        <Chip tone={tone}>{label}</Chip>
      </CardHead>
      {outcome === "concerns" && payload.final === true && (
        <p className="muted small">No further investigation runs; these concerns are shown to the operator with the proposal.</p>
      )}
      {problems.length > 0 && <ClampedList items={problems} visible={2} />}
      {gs.length > 0 && (
        <ul className="gaps">
          {gs.map((g, i) => (
            <li key={i}>
              <Chip tone="stage">{g.domain}</Chip>
              <span>
                <EvidenceText text={g.question} />
              </span>
            </li>
          ))}
        </ul>
      )}
      {accepted && !problems.length && !gs.length && <p className="muted small">The evidence supports the top hypothesis.</p>}
    </article>
  );
}

const PROPOSAL_STATUS: Record<string, { label: string; tone: string }> = {
  proposed: { label: "awaiting approval", tone: "wait" },
  invalid: { label: "invalid", tone: "bad" },
  none: { label: "no action", tone: "neutral" },
};

export function ActionSummary({ proposal }: { proposal: Proposal }) {
  const change = changeOf(proposal);
  return (
    <div className="action">
      <div className="action-line">
        <code className="action-name">{proposal.action}</code>
        {change ? <Change {...change} /> : proposal.arguments && <code className="args">{JSON.stringify(proposal.arguments)}</code>}
      </div>
      {proposal.rationale && (
        <p className="small">
          <EvidenceText text={proposal.rationale} />
        </p>
      )}
      {proposal.expected_effect && <p className="muted small">Expected: {proposal.expected_effect}</p>}
    </div>
  );
}

function ProposedCard({ payload, stage }: P) {
  const proposal = payload as Proposal;
  const status = PROPOSAL_STATUS[proposal.status ?? ""] ?? { label: proposal.status ?? "", tone: "neutral" };
  return (
    <article className="card">
      <CardHead stage={stage} title={proposal.status === "proposed" ? "Fix proposed" : "No fix proposed"}>
        <Chip tone={status.tone}>{status.label}</Chip>
      </CardHead>
      {proposal.action && proposal.status !== "none" ? <ActionSummary proposal={proposal} /> : <p className="muted">{proposal.reason || proposal.rationale}</p>}
    </article>
  );
}

function ExecutedCard({ payload, stage }: P) {
  const change = changeOf({ ...(payload as Proposal), preview: (payload.result as Proposal["preview"]) ?? undefined });
  return (
    <article className="card">
      <CardHead stage={stage} title="Fix applied">
        <Chip tone="ok">approved by {str(payload.approved_by) || "?"}</Chip>
      </CardHead>
      <div className="action-line">
        <code className="action-name">{str(payload.action)}</code>
        {change && <Change {...change} />}
      </div>
    </article>
  );
}

function FailedCard({ payload, stage }: P) {
  return (
    <article className="card card-bad">
      <CardHead stage={stage} title="Fix failed">
        <Chip tone="bad">{str(payload.action)}</Chip>
      </CardHead>
      <p className="small">{str(payload.error)}</p>
    </article>
  );
}

const ratioTone = (ratio: number) => (ratio <= 0.02 ? "ok" : ratio < 0.05 ? "warn" : "bad");

function VerifyCard({ payload, stage }: P) {
  const ratios = (payload.error_ratios && typeof payload.error_ratios === "object" ? payload.error_ratios : {}) as Record<string, number | null>;
  const recovered = payload.recovered === true;
  return (
    <article className="card">
      <CardHead stage={stage} title="Recovery check">
        {recovered ? <Chip tone="ok">recovered</Chip> : <Chip tone="bad">not recovered</Chip>}
        {payload.retry === true && <Chip tone="warn">re-investigating</Chip>}
      </CardHead>
      <div className="ratios">
        {Object.entries(ratios).map(([service, ratio]) => (
          <div className="ratio" key={service}>
            <span className="ratio-name">{service}</span>
            {ratio === null ? (
              <span className="muted small">no traffic</span>
            ) : (
              <>
                <Meter value={Math.max(ratio, 0.002)} tone={ratioTone(ratio)} label={`${service} error ratio`} />
                <span className="small num">{(ratio * 100).toFixed(1)}%</span>
              </>
            )}
          </div>
        ))}
      </div>
      <p className="muted small">
        {num(payload.alerts_firing) ?? 0} alerts firing · checked for {num(payload.elapsed_s) ?? 0}s{str(payload.reason) ? ` · ${str(payload.reason)}` : ""}
      </p>
    </article>
  );
}

export function PostmortemSections({ postmortem }: { postmortem: Postmortem }) {
  const sections: [string, string | undefined][] = [
    ["Root cause", postmortem.root_cause],
    ["What fixed it", postmortem.what_fixed_it],
    ["Prevention", postmortem.prevent],
  ];
  return (
    <div className="pm">
      {postmortem.summary && (
        <p className="lead">
          <EvidenceText text={postmortem.summary} />
        </p>
      )}
      <div className="pm-grid">
        {sections
          .filter(([, text]) => text)
          .map(([title, text]) => (
            <section key={title} className="pm-section">
              <Label>{title}</Label>
              <p>
                <EvidenceText text={text ?? ""} />
              </p>
            </section>
          ))}
      </div>
    </div>
  );
}

function PostmortemCard({ payload, stage }: P) {
  const postmortem = payload as Postmortem;
  return (
    <article className="card">
      <CardHead stage={stage} title="Postmortem written" />
      {postmortem.summary && (
        <p className="small">
          <EvidenceText text={postmortem.summary} />
        </p>
      )}
      <details className="disclosure">
        <summary>Root cause, fix and prevention</summary>
        <PostmortemSections postmortem={{ ...postmortem, summary: undefined }} />
      </details>
    </article>
  );
}

function FinishedRow({ payload }: P) {
  const spend = (payload.spend ?? {}) as Record<string, number>;
  return (
    <div className="compact">
      <span className="compact-title">Investigation finished</span>
      {payload.complete === false ? <Chip tone="warn">partial</Chip> : <Chip tone="ok">complete</Chip>}
      <span className="compact-detail">
        {spend.llm_calls ?? 0} model calls · {spend.tool_calls ?? 0} tool calls
        {list(payload.halted).length ? ` · ${list(payload.halted).join("; ")}` : ""}
      </span>
    </div>
  );
}

const RICH: Record<string, (props: P) => React.ReactNode> = {
  context_loaded: ContextCard,
  triage_completed: TriageCard,
  hypotheses_ranked: HypothesesCard,
  critic_verdict: CriticCard,
  action_proposed: ProposedCard,
  action_executed: ExecutedCard,
  action_execution_failed: FailedCard,
  verify_completed: VerifyCard,
  postmortem_written: PostmortemCard,
};

// One-line events that still need more than plain text.
const ROWS: Record<string, (props: P) => React.ReactNode> = { investigation_finished: FinishedRow };
