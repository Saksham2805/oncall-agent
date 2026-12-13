import type { ReactNode } from "react";

export function Chip({ children, tone = "neutral", title }: { children: ReactNode; tone?: string; title?: string }) {
  return (
    <span className={`chip chip-${tone}`} title={title}>
      {children}
    </span>
  );
}

/** A 0..1 value as a bar. `tone` picks the fill: confidence uses the accent gradient. */
export function Meter({ value, tone = "accent", label }: { value: number; tone?: "accent" | "ok" | "warn" | "bad"; label?: string }) {
  const width = `${Math.max(2, Math.min(100, value * 100))}%`;
  return (
    <span className="meter" role="meter" aria-valuemin={0} aria-valuemax={1} aria-valuenow={value} aria-label={label}>
      <span className={`meter-fill meter-${tone}`} style={{ width }} />
    </span>
  );
}

const EVIDENCE = /\b(E\d+)\b/g;

/** Text with evidence references (E12) rendered as small chips. */
export function EvidenceText({ text }: { text: string }) {
  const parts = text.split(EVIDENCE);
  return (
    <>
      {parts.map((part, i) =>
        i % 2 === 1 ? (
          <span key={i} className="ref">
            {part}
          </span>
        ) : (
          part
        ),
      )}
    </>
  );
}

export function Refs({ ids, tone }: { ids: string[]; tone?: "for" | "against" }) {
  if (!ids.length) return null;
  return (
    <span className={`refs refs-${tone ?? "for"}`}>
      {ids.map((id) => (
        <span key={id} className="ref">
          {id}
        </span>
      ))}
    </span>
  );
}

/** "target: from → to", the shape of every remediation's plan. */
export function Change({ target, from, to }: { target: string; from?: string; to?: string }) {
  return (
    <span className="change">
      <code className="change-target">{target}</code>
      {from !== undefined && <code className="change-from">{from}</code>}
      <span className="change-arrow" aria-hidden>
        →
      </span>
      {to !== undefined && <code className="change-to">{to}</code>}
    </span>
  );
}

/** Up to `visible` items, the rest behind a "show more" disclosure. */
export function ClampedList({ items, visible = 3, render }: { items: string[]; visible?: number; render?: (item: string) => ReactNode }) {
  const show = render ?? ((item: string) => <EvidenceText text={item} />);
  const head = items.slice(0, visible);
  const rest = items.slice(visible);
  return (
    <ul className="bullets">
      {head.map((item, i) => (
        <li key={i}>{show(item)}</li>
      ))}
      {rest.length > 0 && (
        <li className="more">
          <details>
            <summary>{rest.length} more</summary>
            <ul className="bullets">
              {rest.map((item, i) => (
                <li key={i}>{show(item)}</li>
              ))}
            </ul>
          </details>
        </li>
      )}
    </ul>
  );
}

export function Label({ children }: { children: ReactNode }) {
  return <div className="label">{children}</div>;
}
