import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { api, getSource, onSource, subscribeEvents, type Source } from "./api/client";
import type { Incident, Overview, SentinelEvent } from "./api/types";
import { usePoll } from "./lib/hooks";

interface Toast { id: number; text: string; tone: "info" | "ok" | "err" }

interface Ctx {
  source: Source;
  overview: Overview | null;
  incidents: Incident[];
  refreshAll: () => void;
  toast: (text: string, tone?: Toast["tone"]) => void;
  onEvent: (fn: (e: SentinelEvent) => void) => () => void;
  eventTick: number;
  operator: string;
  setOperator: (s: string) => void;
}

const AppCtx = createContext<Ctx | null>(null);
export const useApp = () => {
  const c = useContext(AppCtx);
  if (!c) throw new Error("AppProvider missing");
  return c;
};

export function AppProvider({ children }: { children: ReactNode }) {
  const [source, setSource] = useState<Source>(getSource());
  const [toasts, setToasts] = useState<Toast[]>([]);
  const [eventTick, setEventTick] = useState(0);
  const [operator, setOperatorState] = useState(() => localStorage.getItem("sentinel.operator") || "on-call");
  const setOperator = (s: string) => { setOperatorState(s); localStorage.setItem("sentinel.operator", s); };
  const ov = usePoll(() => api.overview(), 3000);
  const inc = usePoll(() => api.incidents(), 3000);
  const listeners = useRef(new Set<(e: SentinelEvent) => void>());

  useEffect(() => onSource(setSource), []);

  const refreshAll = useCallback(() => { ov.refresh(); inc.refresh(); setEventTick((t) => t + 1); }, [ov.refresh, inc.refresh]);

  useEffect(() => {
    let pending: ReturnType<typeof setTimeout> | null = null;
    return subscribeEvents((e) => {
      listeners.current.forEach((l) => l(e));
      if (e.type !== "metric" && !pending) {
        pending = setTimeout(() => { pending = null; refreshAll(); }, 300);
      }
    });
  }, [refreshAll]);

  const toast = useCallback((text: string, tone: Toast["tone"] = "info") => {
    const id = Date.now() + Math.random();
    setToasts((t) => [...t.slice(-3), { id, text, tone }]);
    setTimeout(() => setToasts((t) => t.filter((x) => x.id !== id)), 4500);
  }, []);

  const onEvent = useCallback((fn: (e: SentinelEvent) => void) => {
    listeners.current.add(fn);
    return () => { listeners.current.delete(fn); };
  }, []);

  const value = useMemo<Ctx>(() => ({
    source, overview: ov.data, incidents: inc.data ?? [], refreshAll, toast, onEvent, eventTick, operator, setOperator,
  }), [source, ov.data, inc.data, refreshAll, toast, onEvent, eventTick, operator]);

  return (
    <AppCtx.Provider value={value}>
      {children}
      <div className="toast-wrap" role="status" aria-live="polite">
        {toasts.map((t) => <div key={t.id} className={`toast ${t.tone}`}>{t.text}</div>)}
      </div>
    </AppCtx.Provider>
  );
}
