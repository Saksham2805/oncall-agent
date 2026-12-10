"use client";

import { useEffect, useRef, useState } from "react";

export type Connection = "connecting" | "live" | "reconnecting";

/**
 * Subscribe to a server-sent-event stream. The browser reconnects on its own and sends
 * Last-Event-ID, so the server replays anything missed; handlers must tolerate repeats.
 */
export function useEventSource(
  url: string | null,
  handlers: Record<string, (data: unknown) => void>,
): Connection {
  const [connection, setConnection] = useState<Connection>("connecting");
  const handlersRef = useRef(handlers);
  handlersRef.current = handlers;

  useEffect(() => {
    if (!url) return;
    const source = new EventSource(url);
    source.onopen = () => setConnection("live");
    source.onerror = () => setConnection("reconnecting");
    const names = Object.keys(handlersRef.current);
    const listeners = names.map((name) => {
      const listener = (event: MessageEvent<string>) => {
        handlersRef.current[name]?.(JSON.parse(event.data));
      };
      source.addEventListener(name, listener);
      return [name, listener] as const;
    });
    return () => {
      for (const [name, listener] of listeners) source.removeEventListener(name, listener);
      source.close();
    };
  }, [url]);

  return connection;
}
