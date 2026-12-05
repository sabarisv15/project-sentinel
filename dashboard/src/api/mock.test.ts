import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { MockBackend } from "./mock";
import { mergeSeries } from "../components/MetricsPanel";
import { layout } from "../components/TopologyGraph";

describe("MockBackend", () => {
  beforeEach(() => { vi.useFakeTimers(); });
  afterEach(() => { vi.useRealTimers(); });

  it("exposes the contract shapes", () => {
    const m = new MockBackend({ autostart: false });
    const o = m.overview();
    expect(o.services.map((s) => s.name)).toEqual(["gateway", "orders", "payments", "inventory", "dbproxy"]);
    expect(m.topology().edges).toContainEqual({ from: "orders", to: "payments" });
    expect(m.metrics("payments", "error_rate").length).toBeGreaterThan(50);
    expect(m.listIncidents("active").length).toBe(1);
  });

  it("runs chaos -> incident -> approval -> verification -> resolved -> KB", () => {
    const m = new MockBackend({ seed: false, autostart: false });
    m.chaos("inventory", "crash", 300);
    expect(m.overview().services.find((s) => s.name === "inventory")!.status).toBe("down");
    vi.advanceTimersByTime(6000);
    m.tick();
    const inc = m.incidents[0];
    expect(inc.title).toContain("inventory");
    vi.advanceTimersByTime(5000);
    m.tick();
    expect(inc.rca?.root_service).toBe("inventory");
    const a = inc.actions[0];
    expect(a.status).toBe("pending_approval");
    const kbBefore = m.listKB().length;
    expect(m.approve(a.id, "tester").ok).toBe(true);
    vi.advanceTimersByTime(9000);
    expect(inc.status).toBe("resolved");
    expect(inc.verification?.status).toBe("success");
    expect(m.listKB().length).toBe(kbBefore + 1);
    expect(m.overview().services.find((s) => s.name === "inventory")!.status).toBe("ok");
    expect(m.report(inc.id)).toContain("## Root cause");
  });

  it("kill switch blocks approvals; autonomous auto-executes low risk", () => {
    const m = new MockBackend({ seed: false, autostart: false });
    m.toggleKill();
    m.chaos("orders", "error_burst", 300);
    vi.advanceTimersByTime(6000); m.tick();
    vi.advanceTimersByTime(5000); m.tick();
    const a = m.incidents[0].actions[0];
    expect(m.approve(a.id, "x").ok).toBe(false);
    m.toggleKill();
    m.setMode("autonomous");
    m.chaos("gateway", "crash", 300);
    vi.advanceTimersByTime(6000); m.tick();
    vi.advanceTimersByTime(5000); m.tick();
    const auto = m.incidents.find((i) => i.title.startsWith("gateway"))!;
    expect(auto.actions[0].approved_by).toBe("policy");
  });

  it("db actions are high risk", () => {
    const m = new MockBackend({ seed: false, autostart: false });
    m.setMode("autonomous");
    m.chaos("dbproxy", "db_pool_exhaustion", 300);
    vi.advanceTimersByTime(6000); m.tick();
    vi.advanceTimersByTime(5000); m.tick();
    const a = m.incidents[0].actions[0];
    expect(a.risk).toBe("high");
    expect(a.status).toBe("pending_approval");
  });
});

describe("chart + topology helpers", () => {
  it("merges series into buckets", () => {
    const rows = mergeSeries({ a: [{ ts: 100, value: 1 }, { ts: 106, value: 2 }], b: [{ ts: 101, value: 3 }] }, 5);
    expect(rows[0]).toEqual({ ts: 100, a: 1, b: 3 });
    expect(rows[1]).toEqual({ ts: 105, a: 2 });
  });
  it("layers topology by depth", () => {
    const { pos } = layout({ nodes: [{ id: "g", status: "ok" }, { id: "o", status: "ok" }, { id: "p", status: "ok" }], edges: [{ from: "g", to: "o" }, { from: "o", to: "p" }] });
    expect(pos.g.y).toBeLessThan(pos.o.y);
    expect(pos.o.y).toBeLessThan(pos.p.y);
  });
});
