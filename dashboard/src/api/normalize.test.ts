import { describe, expect, it } from "vitest";
import { normIncident, normIncidentDetail, normOverview, normPoints, normRCA, normSeverity, toTs } from "./normalize";

describe("normalize", () => {
  it("parses timestamps in s, ms and ISO", () => {
    expect(toTs(1700000000)).toBe(1700000000);
    expect(toTs(1700000000000)).toBe(1700000000);
    expect(toTs("2023-11-14T22:13:20Z")).toBe(1700000000);
  });

  it("maps sev1..sev4 and words", () => {
    expect(normSeverity("sev1")).toBe("critical");
    expect(normSeverity("sev2")).toBe("high");
    expect(normSeverity("SEV3")).toBe("medium");
    expect(normSeverity("sev4")).toBe("low");
    expect(normSeverity("critical")).toBe("critical");
  });

  it("decodes JSON columns from the store", () => {
    const i = normIncident({
      id: 7, opened_ts: 1700000000, status: "open", severity: "sev1", title: "x",
      services_json: '["payments","orders"]',
      rca_json: JSON.stringify({ root_cause_service: "payments", fault: "bad_deploy", summary: "bad deploy", confidence: 87, evidence: [{ type: "metric", name: "error_rate", value: 0.2, svc: "payments" }] }),
      phase: "awaiting_approval",
    });
    expect(i.id).toBe("7");
    expect(i.services).toEqual(["payments", "orders"]);
    expect(i.severity).toBe("critical");
    expect(i.phase).toBe("awaiting_approval");
    expect(i.rca?.root_service).toBe("payments");
    expect(i.rca?.fault_type).toBe("bad_deploy");
    expect(i.rca?.confidence).toBeCloseTo(0.87);
    expect(i.rca?.evidence[0].kind).toBe("metric");
    expect(i.rca?.evidence[0].text).toContain("error_rate");
  });

  it("handles detail with actions, timeline and inferred verification", () => {
    const d = normIncidentDetail({
      incident: { id: "1", status: "resolved", severity: "high", title: "t", services: ["a"] },
      actions: [{ id: 3, kind: "rollback", svc: "a", risk: "medium", status: "succeeded", params_json: '{"to":"1.4.1"}' }],
      timeline: [{ ts: 2, actor: "verifier", kind: "verify", text: "service recovered" }, { ts: 1, actor: "monitor", kind: "anomaly", text: "x" }],
    });
    expect(d.actions[0].params).toEqual({ to: "1.4.1" });
    expect(d.timeline[0].ts).toBe(1);
    expect(d.verification?.status).toBe("success");
  });

  it("never throws on garbage", () => {
    expect(normRCA("not json")).toBeNull();
    expect(normOverview(null as any).services).toEqual([]);
    expect(normPoints({ points: [[1700000000, 3]] })).toEqual([{ ts: 1700000000, value: 3 }]);
    expect(normOverview({ services: [{ name: "a", error_rate: 12, status: "up" }] }).services[0]).toMatchObject({ error_rate: 0.12, status: "ok" });
  });
});

describe("normRCA causes", () => {
  it("orders the primary cause first and scales confidence", () => {
    const r = normRCA({ root_cause: "x", causes: [
      { svc: "payments", fault: "memory_leak", confidence: 82, why: "leak", evidence: ["rss up"] },
      { svc: "orders", fault: "bad_deploy", confidence: 0.9, primary: true },
    ] })!;
    expect(r.causes.map((c) => c.svc)).toEqual(["orders", "payments"]);
    expect(r.causes[1].confidence).toBeCloseTo(0.82);
    expect(r.causes[1].evidence.length).toBe(1);
  });
  it("defaults to no causes", () => {
    expect(normRCA({ root_cause: "x" })!.causes).toEqual([]);
  });
});
