import { useCallback, useEffect, useRef, useState } from "react";

/** Polls an async loader every `ms`; `refresh()` forces an immediate reload. */
export function usePoll<T>(loader: () => Promise<T>, ms: number, deps: unknown[] = []) {
  const [data, setData] = useState<T | null>(null);
  const [error, setError] = useState<string | null>(null);
  const ref = useRef(loader);
  ref.current = loader;
  const alive = useRef(true);
  const refresh = useCallback(async () => {
    try {
      const v = await ref.current();
      if (alive.current) { setData(v); setError(null); }
    } catch (e) {
      if (alive.current) setError(e instanceof Error ? e.message : String(e));
    }
  }, []);
  useEffect(() => {
    alive.current = true;
    refresh();
    const t = setInterval(refresh, ms);
    return () => { alive.current = false; clearInterval(t); };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [ms, refresh, ...deps]);
  return { data, error, refresh, setData };
}

export function useHashRoute(): string[] {
  const parse = () => (location.hash.replace(/^#\/?/, "") || "overview").split("/").filter(Boolean);
  const [route, setRoute] = useState(parse);
  useEffect(() => {
    const on = () => setRoute(parse());
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}
