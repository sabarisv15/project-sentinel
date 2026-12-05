import { describe, expect, it } from "vitest";
import { normTeammate, normActivity, summarize, threadFromActivity } from "./teammates";
import { incidentOwners } from "./normalize";

describe("teammate normalizers", () => {
  it("accepts the fleet backend shape", () => {
    const t = normTeammate({ id: 3, name: "Database Guardian", color: "#f59e0b", scope: { services: ["dbproxy"], signals: [] }, autonomy: "recommend", status: "waiting_on_you", enabled: true, current_incident_id: 7, stats: { incidents_handled: 2, auto_resolved: 1, mttr_s: 90, success_rate: 1, spend_usd: 0.5 } });
    expect(t.id).toBe("3");
    expect(t.status).toBe("waiting");
    expect(t.autonomy).toBe("propose");
    expect(t.avatar.letters).toBe("DG");
    expect(t.current_task?.incident_id).toBe("7");
    expect(t.stats.spend_usd).toBe(0.5);
    expect(normTeammate({ name: "x", status: "paused", enabled: false }).status).toBe("paused");
    expect(normTeammate({ name: "x", scope: { services: [] } }).scope).toEqual(["*"]);
  });
  it("accepts the arcmate shape and summary aliases", () => {
    const t = normTeammate({ id: "db-guardian", name: "Database Guardian", avatar: "DB", scope: { services: ["*"] }, autonomy: "auto-low-risk", status: "investigating", stats: { spend: { usd: 1.2, tokens_in: 10, tokens_out: 5, estimated: true } } });
    expect(t.avatar.letters).toBe("DB");
    expect(t.stats.tokens).toBe(15);
    expect(summarize([t], { waiting_on_you: 2, auto_resolved_today: 4 })).toMatchObject({ waiting: 2, auto_resolved_today: 4, investigating: 1 });
  });
  it("builds the chat thread oldest first and reads assignment", () => {
    const th = threadFromActivity([normActivity({ id: 2, ts: 20, kind: "reply", text: "hi", data: { evidence: ["e"] } }), normActivity({ id: 1, ts: 10, kind: "message", text: "yo" }), normActivity({ id: 3, ts: 15, kind: "sweep", text: "x" })]);
    expect(th.map((m) => m.role)).toEqual(["user", "teammate"]);
    expect(th[1].evidence).toEqual(["e"]);
    const o = incidentOwners({ assignment: { owner: { id: 1, name: "Payments On-call", color: "#7c3aed" }, consults: [{ id: 3, name: "Database Guardian" }] } });
    expect(o.owner?.id).toBe("1");
    expect(o.consulted.map((c) => c.name)).toEqual(["Database Guardian"]);
  });
});
