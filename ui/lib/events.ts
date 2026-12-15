// Typed views of timeline event payloads (written by the agent and the correlator) and the
// stage of the investigation each event belongs to.
import type { TimelineEvent } from "./api";

export type Stage = "detection" | "triage" | "investigation" | "analysis" | "decision" | "mitigation" | "learning";

const STAGES: Record<string, Stage> = {
  incident_opened: "detection",
  alert_attached: "detection",
  alert_resolved: "detection",
  all_alerts_resolved: "detection",
  incident_merged: "detection",
  merged_into_incident: "detection",
  investigation_started: "triage",
  context_loaded: "triage",
  triage_completed: "triage",
  investigator_finished: "investigation",
  investigator_failed: "investigation",
  hypotheses_ranked: "analysis",
  critic_verdict: "analysis",
  action_proposed: "decision",
  decision_recorded: "decision",
  action_executed: "mitigation",
  action_execution_failed: "mitigation",
  verify_completed: "mitigation",
  postmortem_written: "learning",
  investigation_finished: "learning",
};

export const STAGE_LABELS: Record<Stage, string> = {
  detection: "Detection",
  triage: "Triage",
  investigation: "Investigation",
  analysis: "Analysis",
  decision: "Decision",
  mitigation: "Mitigation",
  learning: "Learning",
};

export function stageOf(event: TimelineEvent): Stage | null {
  return STAGES[event.type] ?? null;
}

export const str = (value: unknown): string => (typeof value === "string" ? value : "");
export const list = (value: unknown): string[] => (Array.isArray(value) ? value.map(String) : []);
export const num = (value: unknown): number | null => (typeof value === "number" && Number.isFinite(value) ? value : null);

export interface Hypothesis {
  statement: string;
  root_cause_service: string;
  category: string;
  confidence: number;
  supporting: string[];
  contradicting: string[];
}

export function hypotheses(payload: Record<string, unknown>): Hypothesis[] {
  const raw = Array.isArray(payload.hypotheses) ? (payload.hypotheses as Record<string, unknown>[]) : [];
  return raw.map((h) => ({
    statement: str(h.statement),
    root_cause_service: str(h.root_cause_service),
    category: str(h.category),
    confidence: num(h.confidence) ?? 0,
    supporting: list(h.supporting),
    contradicting: list(h.contradicting),
  }));
}

export interface Gap {
  domain: string;
  question: string;
}

export function gaps(payload: Record<string, unknown>): Gap[] {
  const raw = Array.isArray(payload.gaps) ? (payload.gaps as Record<string, unknown>[]) : [];
  return raw.map((g) => ({ domain: str(g.domain), question: str(g.question) }));
}

export interface Proposal {
  status?: string;
  action?: string;
  arguments?: Record<string, unknown>;
  rationale?: string;
  expected_effect?: string;
  reason?: string;
  preview?: { plan?: Record<string, unknown>; note?: string } & Record<string, unknown>;
}

export interface Postmortem {
  summary?: string;
  root_cause?: string;
  what_fixed_it?: string;
  prevent?: string;
  evidence?: string[];
}

export interface Report {
  complete?: boolean;
  halted?: string[];
  root_cause_service?: string | null;
  category?: string | null;
  confidence?: number | null;
  summary?: string;
  alternatives?: string[];
  proposal?: Proposal | null;
  action_outcome?: string;
  postmortem?: Postmortem | null;
  review?: { outcome?: string | null; final?: boolean | null; problems?: string[] | null } | null;
  evidence_count?: number;
  spend?: { llm_calls?: number; tool_calls?: number; tokens_in?: number; tokens_out?: number; cost_usd?: number };
}

/** A change as "what: from → to", from an action's dry-run plan when it has one. */
export function changeOf(proposal: Proposal): { target: string; from?: string; to?: string } | null {
  const plan = proposal.preview?.plan ?? (proposal as { result?: { plan?: Record<string, unknown> } }).result?.plan;
  if (plan && ("from" in plan || "to" in plan)) {
    const target = str(plan.flag) || str(plan.deployment) || proposal.action || "";
    const fmt = (v: unknown) => (v === undefined || v === null ? undefined : String(v));
    return {
      target,
      from: fmt(plan.from ?? plan.from_revision ?? plan.from_replicas),
      to: fmt(plan.to ?? plan.to_revision ?? plan.to_replicas),
    };
  }
  return null;
}

/** Round numbers the agent uses: 0 initial, small = review follow-up, 100+ = operator
 * question, 200+ = re-investigation after a fix that did not work. */
export function roundLabel(round: number): string {
  if (round === 0) return "Initial round";
  if (round >= 200) return "Re-investigation after the fix";
  if (round >= 100) return "Operator question";
  return `Follow-up ${round}`;
}

export type ReviewOutcome = "accepted" | "gaps" | "concerns" | "skipped" | "disabled" | "not re-reviewed";

/** What a review actually did. Runs recorded before `outcome` existed auto-accepted after the
 * follow-up round without calling the critic; those say so instead of "accepted". */
export function reviewOutcome(payload: Record<string, unknown>): ReviewOutcome {
  const outcome = str(payload.outcome);
  if (outcome) return outcome as ReviewOutcome;
  const problems = list(payload.problems);
  if (problems.includes("review loop limit reached")) return "not re-reviewed";
  if (problems.some((p) => p.startsWith("review skipped"))) return "skipped";
  if (payload.accept === true) return "accepted";
  return gaps(payload).length ? "gaps" : "concerns";
}

export const REVIEW_LABELS: Record<ReviewOutcome, { label: string; tone: string }> = {
  accepted: { label: "accepted", tone: "ok" },
  gaps: { label: "more evidence needed", tone: "warn" },
  concerns: { label: "concerns", tone: "bad" },
  skipped: { label: "not reviewed: review failed", tone: "neutral" },
  disabled: { label: "review off", tone: "neutral" },
  "not re-reviewed": { label: "not re-reviewed (follow-up limit)", tone: "neutral" },
};

export const pct = (value: number) => `${Math.round(value * 100)}%`;
export const humanize = (value: string) => value.replaceAll("_", " ");
