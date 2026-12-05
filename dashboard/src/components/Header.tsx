import { useEffect, useState } from "react";
import { api, getToken, setToken } from "../api/client";
import type { Mode } from "../api/types";
import { useApp } from "../state";
import { useFleet } from "./Fleet";

const MODES: { id: Mode; label: string; hint: string }[] = [
  { id: "observe", label: "Observe", hint: "Detect and diagnose only; never act" },
  { id: "assist", label: "Assist", hint: "Propose actions; a human approves each one" },
  { id: "autonomous", label: "Autonomous", hint: "ArcMates heal and verify on their own; critical actions still need approval" },
];

const NAV = [
  { id: "overview", label: "Overview" },
  { id: "teammates", label: "ArcMates" },
  { id: "incidents", label: "Incidents" },
  { id: "chaos", label: "Chaos lab" },
  { id: "kb", label: "Knowledge base" },
  { id: "ask", label: "Ask Sentinel" },
];

export function Header({ page }: { page: string }) {
  const { overview, source, refreshAll, toast, incidents } = useApp();
  const needs = useFleet().fleet.filter((t) => t.status === "waiting").length;
  const [busy, setBusy] = useState(false);
  const [auth, setAuth] = useState(false);
  const [hasToken, setHasToken] = useState(Boolean(getToken()));
  useEffect(() => { api.authRequired().then(setAuth).catch(() => undefined); }, [source]);
  const editToken = () => {
    const t = window.prompt("Sentinel admin token (stored in this browser only). Leave empty to clear.", getToken());
    if (t == null) return;
    setToken(t.trim());
    setHasToken(Boolean(t.trim()));
    toast(t.trim() ? "Admin token saved" : "Admin token cleared", "ok");
  };
  const mode = overview?.mode ?? "assist";
  const kill = overview?.killswitch ?? false;
  const active = incidents.filter((i) => !["resolved", "closed"].includes(i.status)).length;

  const setMode = async (m: Mode) => {
    setBusy(true);
    try { await api.setMode(m); toast(`Mode set to ${m}`, "ok"); refreshAll(); }
    catch (e) { toast(`Mode change failed: ${(e as Error).message}`, "err"); }
    finally { setBusy(false); }
  };
  const toggleKill = async () => {
    if (!kill && !window.confirm("Engage the kill switch? All autonomous actions will halt immediately.")) return;
    setBusy(true);
    try {
      await api.killswitch(!kill);
      toast(kill ? "Kill switch released" : "Kill switch engaged: automation halted", kill ? "ok" : "err");
      refreshAll();
    } catch (e) { toast(`Kill switch failed: ${(e as Error).message}`, "err"); }
    finally { setBusy(false); }
  };

  const srcLabel = source === "live" ? "Live API" : source === "mock" ? "Demo data" : "Connecting…";
  const srcColor = source === "live" ? "var(--ok)" : source === "mock" ? "var(--warn)" : "var(--faint)";

  return (
    <header className="topbar">
      <div className="brand">
        <svg width="26" height="26" viewBox="0 0 32 32" aria-hidden="true">
          <path d="M16 2 4 7v8c0 7.5 5.1 13.4 12 15 6.9-1.6 12-7.5 12-15V7z" fill="#0ea5e9" />
          <path d="M10 16.5l4 4 8-9" stroke="#04121c" strokeWidth="3" fill="none" strokeLinecap="round" strokeLinejoin="round" />
        </svg>
        <div>
          Sentinel<br />
          <small>Autonomous Operations</small>
        </div>
      </div>
      <nav className="nav" aria-label="Main">
        {NAV.map((n) => (
          <a key={n.id} href={`#/${n.id}`} aria-current={page === n.id ? "page" : undefined}>
            {n.label}
            {n.id === "teammates" && needs > 0 && <span className="count" aria-label={`${needs} need you`}>{needs}</span>}
            {n.id === "incidents" && active > 0 && <span className="count" aria-label={`${active} active`}>{active}</span>}
          </a>
        ))}
      </nav>
      <div className="spacer" />
      <div className="controls">
        <span className="source" title={source === "mock" ? "The Sentinel API is unreachable; showing a built-in simulation" : "Connected to the Sentinel API"}>
          <span className="dot" style={{ background: srcColor }} aria-hidden="true" />
          {srcLabel}
        </span>
        {overview?.llm && (
          <span className="source" title="LLM used for root-cause analysis">
            <span className="dot" style={{ background: overview.llm.enabled ? "var(--purple)" : "var(--faint)" }} aria-hidden="true" />
            {overview.llm.enabled ? overview.llm.model || "LLM" : "LLM off (rules)"}
          </span>
        )}
        {auth && (
          <button type="button" className="btn sm" onClick={editToken}
            title="Write actions (approve, chaos, mode, kill switch) require the admin token">
            {hasToken ? "Admin token set" : "Set admin token"}
          </button>
        )}
        <div className="seg" role="group" aria-label="Operating mode">
          {MODES.map((m) => (
            <button key={m.id} type="button" title={m.hint} aria-pressed={mode === m.id} disabled={busy} onClick={() => mode !== m.id && setMode(m.id)}>
              {m.label}
            </button>
          ))}
        </div>
        <button type="button" className="btn kill" aria-pressed={kill} disabled={busy} onClick={toggleKill}
          title="Immediately halt all automated remediation">
          {kill ? "■ Kill switch ON" : "Kill switch"}
        </button>
      </div>
    </header>
  );
}
