"""Live check for the safe action catalog: inject a fault, propose a new primitive/plan, approve, verify.
Usage (stack running in assist mode): python scripts/live_actions_check.py 1|2
  1 = db_pool_exhaustion -> resize_pool dbproxy; 2 = dependency_timeout on orders -> plan(set_config timeout + circuit_break x2)"""
import httpx, time, json, sys
A="http://127.0.0.1:8000/api"; c=httpx.Client(timeout=30)
def probe(n=20):
    bad=0; t0=time.time()
    for _ in range(n):
        try: r=c.post("http://127.0.0.1:8101/api/checkout", json={})
        except Exception: bad+=1; continue
        bad += r.status_code>=500
    return {"error_rate": bad/n, "avg_s": round((time.time()-t0)/n,3)}
def incident_for(svc, since):
    for _ in range(40):
        for i in c.get(A+"/incidents").json():
            if i.get("status")!="resolved" and i["opened_ts"]>=since-5: return i
        time.sleep(2)
def run(fault, svc, kind, target, params):
    t=time.time(); out={"fault":fault,"svc":svc}
    print(c.post(A+"/chaos", json={"svc":svc,"fault":fault,"duration_s":600}).json().get("ok"))
    time.sleep(8); out["before"]=probe()
    inc=incident_for(svc,t); out["incident"]=inc and {k:inc[k] for k in ("id","title","services")}
    r=c.post(A+"/actions/propose", json={"incident_id":inc["id"],"kind":kind,"svc":target,"params":params,
            "reason":"live check","proposed_by":"live-check"}).json()
    out["proposed"]={k:r.get(k) for k in ("action_id","status","risk")}
    if r["status"]=="pending_approval":
        c.post(A+f"/actions/{r['action_id']}/approve", json={"by":"live-check"})
    for _ in range(90):
        a=c.get(A+f"/actions/{r['action_id']}").json()
        if a["status"] not in ("approved","pending_approval","executing"): break
        time.sleep(1)
    res=a.get("result") or {}
    out["verification"]=(res.get("verification") or {}).get("detail")
    out["action"]={"status":a["status"],"ok":res.get("ok"),"detail":res.get("detail"),
                   "steps":[(s["kind"],s["svc"],s.get("ok")) for s in res.get("steps",[])]}
    time.sleep(3); out["after"]=probe()
    print(json.dumps(out)); return out
which=sys.argv[1]
if which=="1": r=run("db_pool_exhaustion","payments","resize_pool","dbproxy",{"size":24})
else: r=run("dependency_timeout","orders","remediation_plan","orders",{"steps":[
  {"kind":"set_config","params":{"key":"upstream_timeout_s","value":0.3}},
  {"kind":"circuit_break","params":{"dep":"payments"}},
  {"kind":"circuit_break","params":{"dep":"inventory"}}]})
json.dump(r,open(f"var/live_actions_{which}.json","w"),indent=1)
