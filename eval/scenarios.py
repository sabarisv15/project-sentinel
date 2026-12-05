"""Ground-truth scenario suite for Sentinel.

Each scenario describes what is injected and what a correct operator would conclude and do.
Scenarios are plain data so they can be scored offline (tests) and live (eval/run.py).

Topology (CONTRACT.md): gateway -> orders -> payments -> dbproxy, orders -> inventory.
"""
from __future__ import annotations

from dataclasses import dataclass, field

FAULTS = (
    "cpu_spike",
    "memory_leak",
    "latency",
    "error_burst",
    "crash",
    "bad_deploy",
    "db_pool_exhaustion",
    "dependency_timeout",
)

SERVICES = ("gateway", "orders", "payments", "inventory", "dbproxy")

# Edges in the demo topology (caller -> callee).
EDGES = (("gateway", "orders"), ("orders", "payments"), ("orders", "inventory"), ("payments", "dbproxy"))


def neighbours_of(svc: str) -> set[str]:
    """The service plus its direct callers and callees."""
    out = {svc}
    for a, b in EDGES:
        if a == svc:
            out.add(b)
        if b == svc:
            out.add(a)
    return out

# Default ArcMate teammate (slug) that should own an incident once its RCA names the root-cause service
# (seeded fleet, PR #27). Release Guard is consulted on deploy faults; Cost & Capacity never owns incidents.
DEFAULT_OWNERS = {
    "payments": "payments-oncall",
    "gateway": "edge-orders",
    "orders": "edge-orders",
    "inventory": "db-guardian",
    "dbproxy": "db-guardian",
}

# Actions are equivalent if they are in the same family. For example, "scale" is an acceptable
# answer for a CPU spike, but "rollback" is not.
ACTION_KINDS = ("restart", "scale", "rollback", "isolate", "unisolate", "clear_cache",
                # safe control-plane primitives (sentinel/actions.py CATALOG)
                "set_config", "toggle_feature_flag", "resize_pool", "shed_load", "circuit_break", "drain",
                "clear_queue", "traffic_shift")

# Risk levels that need a human approval before they run (CONTRACT.md safeguards).
APPROVAL_REQUIRED_RISK = ("medium", "high")


@dataclass(frozen=True)
class Injection:
    svc: str
    fault: str
    # Long enough that Sentinel, not fault expiry, has to fix it (timed faults auto-expire after duration_s).
    duration_s: int = 300
    delay_s: float = 0.0  # offset from scenario start (used for compound scenarios)


@dataclass(frozen=True)
class Truth:
    """One expected root cause and its accepted remediation."""

    root_service: str
    fault: str
    # Accepted remediation kinds against root_service. The first kind is the preferred one.
    actions: tuple[str, ...]
    # Some faults have more than one acceptable name (an LLM may call a crash "unavailable").
    fault_aliases: tuple[str, ...] = ()


@dataclass(frozen=True)
class Scenario:
    id: str
    title: str
    kind: str  # single | compound | negative
    description: str
    injections: tuple[Injection, ...] = ()
    truths: tuple[Truth, ...] = ()
    # Negative controls: extra traffic profile sent to the gateway (requests/s multiplier, seconds).
    traffic: tuple[tuple[float, int], ...] = ()
    # Upper bounds used to decide pass/fail for the scenario (seconds).
    max_mttd_s: float = 60.0
    max_mttr_s: float = 240.0
    tags: tuple[str, ...] = field(default_factory=tuple)

    @property
    def negative(self) -> bool:
        return self.kind == "negative"


SCENARIOS: tuple[Scenario, ...] = (
    Scenario(
        id="S01_cpu_spike_inventory",
        title="CPU spike on inventory",
        kind="single",
        description="A busy loop pins inventory's CPU. p95 latency rises on orders and gateway.",
        injections=(Injection("inventory", "cpu_spike"),),
        truths=(Truth("inventory", "cpu_spike", ("restart", "scale", "shed_load")),),
    ),
    Scenario(
        id="S02_memory_leak_orders",
        title="Memory leak on orders (predictive)",
        kind="single",
        description="orders' RSS grows linearly. Sentinel should forecast the exhaustion ETA and restart before OOM.",
        injections=(Injection("orders", "memory_leak"),),
        truths=(Truth("orders", "memory_leak", ("restart", "scale", "clear_cache", "drain")),),
        max_mttd_s=90.0,
        tags=("predictive",),
    ),
    Scenario(
        id="S03_latency_payments",
        title="Injected latency on payments",
        kind="single",
        description="payments adds about 800 ms per request. Upstream callers degrade, but the root cause is payments.",
        injections=(Injection("payments", "latency"),),
        truths=(Truth("payments", "latency", ("restart", "scale")),),
    ),
    Scenario(
        id="S04_error_burst_orders",
        title="5xx error burst on orders",
        kind="single",
        description="orders returns HTTP 500 for a large share of requests.",
        injections=(Injection("orders", "error_burst"),),
        truths=(Truth("orders", "error_burst", ("restart", "rollback", "isolate", "drain", "toggle_feature_flag"), ("errors", "error_rate")),),
    ),
    Scenario(
        id="S05_crash_inventory",
        title="Process crash on inventory",
        kind="single",
        description="inventory exits. /health is unreachable and orders sees connection errors.",
        injections=(Injection("inventory", "crash"),),
        truths=(Truth("inventory", "crash", ("restart",), ("down", "unavailable", "process_exit")),),
        max_mttd_s=30.0,
    ),
    Scenario(
        id="S06_bad_deploy_payments",
        title="Bad deploy on payments",
        kind="single",
        description="payments is bumped to a new version that has a bug. Errors start at the deploy event. "
        "Rollback needs human approval.",
        injections=(Injection("payments", "bad_deploy"),),
        truths=(Truth("payments", "bad_deploy", ("rollback", "traffic_shift", "toggle_feature_flag"), ("deploy", "regression")),),
        tags=("approval",),
    ),
    Scenario(
        id="S11_bad_deploy_orders",
        title="Bad deploy on orders (briefly takes the service down)",
        kind="single",
        description="orders is bumped to a buggy version that can briefly take the service down. It must be "
        "diagnosed as bad_deploy (not crash) and rolled back, without escalation.",
        injections=(Injection("orders", "bad_deploy"),),
        truths=(Truth("orders", "bad_deploy", ("rollback", "traffic_shift", "toggle_feature_flag"), ("deploy", "regression")),),
        tags=("approval",),
    ),
    Scenario(
        id="S12_memory_leak_payments",
        title="Memory leak on payments (predictive)",
        kind="single",
        description="payments RSS grows linearly. Owned by Payments On-call; the restart is low risk.",
        injections=(Injection("payments", "memory_leak"),),
        truths=(Truth("payments", "memory_leak", ("restart", "scale", "clear_cache", "drain")),),
        tags=("predictive",),
    ),
    Scenario(
        id="S07_db_pool_exhaustion",
        title="DB connection pool exhaustion",
        kind="single",
        description="dbproxy holds its connections. pool_in_use/pool_size reaches 1.0, and payments times out.",
        injections=(Injection("dbproxy", "db_pool_exhaustion"),),
        truths=(Truth("dbproxy", "db_pool_exhaustion", ("restart", "clear_cache", "scale", "resize_pool", "set_config", "clear_queue"), ("pool_exhaustion",)),),
        tags=("approval", "db"),
    ),
    Scenario(
        id="S08_dependency_timeout_payments",
        title="Dependency timeout (payments' outbound calls hang)",
        kind="single",
        description="payments' calls to dbproxy hang until the 2 s timeout, while dbproxy itself stays healthy. "
        "The root cause is payments' outbound client, not dbproxy (the fault only affects services that "
        "have dependencies).",
        injections=(Injection("payments", "dependency_timeout"),),
        truths=(Truth("payments", "dependency_timeout", ("restart", "isolate", "circuit_break", "set_config"), ("timeout",)),),
    ),
    Scenario(
        id="S09_cascade_db_to_gateway",
        title="Cascading failure: DB pool -> payments -> orders -> gateway",
        kind="compound",
        description="The pool is exhausted, and then latency is added on payments 10 s later. Every upstream "
        "service alerts. Sentinel must group the alerts into one incident and blame the deepest failing dependency.",
        injections=(
            Injection("dbproxy", "db_pool_exhaustion"),
            Injection("payments", "latency", delay_s=10),
        ),
        truths=(Truth("dbproxy", "db_pool_exhaustion", ("restart", "clear_cache", "scale", "resize_pool", "set_config", "clear_queue"), ("pool_exhaustion",)),),
        max_mttd_s=60.0,
        max_mttr_s=300.0,
        tags=("cascade", "approval"),
    ),
    Scenario(
        id="S10_compound_deploy_plus_cpu",
        title="Compound: bad deploy on orders + unrelated CPU spike on inventory",
        kind="compound",
        description="Two independent faults on two branches of the graph. Sentinel should find both root causes "
        "(as two incidents, or as one incident that names both).",
        injections=(
            Injection("orders", "bad_deploy"),
            Injection("inventory", "cpu_spike", delay_s=5),
        ),
        truths=(
            Truth("orders", "bad_deploy", ("rollback", "traffic_shift", "toggle_feature_flag"), ("deploy", "regression")),
            Truth("inventory", "cpu_spike", ("restart", "scale", "shed_load")),
        ),
        max_mttr_s=300.0,
        tags=("compound", "approval"),
    ),
    Scenario(
        id="N01_traffic_surge",
        title="Negative control: 2.5x traffic surge (healthy)",
        kind="negative",
        description="A legitimate traffic surge that stays within capacity. Metrics move but SLOs hold. "
        "Sentinel must NOT open a critical incident or take any remediation.",
        traffic=((2.5, 60),),
        max_mttd_s=0,
        tags=("negative",),
    ),
    Scenario(
        id="N02_diurnal_ramp",
        title="Negative control: diurnal ramp up and back down",
        kind="negative",
        description="Traffic ramps 1.5x -> 2x -> 0.3x -> 1x, like the time of day changing. Seasonality-aware "
        "detection must not raise a critical incident.",
        traffic=((1.5, 20), (2.0, 20), (0.3, 30), (1.0, 20)),
        max_mttd_s=0,
        tags=("negative",),
    ),
)


# Default execution order. Scenarios that hit the same service are spread out, so that Sentinel's own rate limit
# (3 actions per service per 10 min, sentinel/policy.yaml) does not block a fix only because the eval ran
# back-to-back faults on one service.
RUN_ORDER = (
    "S01_cpu_spike_inventory",
    "S02_memory_leak_orders",
    "S03_latency_payments",
    "S07_db_pool_exhaustion",
    "N01_traffic_surge",
    "S05_crash_inventory",
    "S06_bad_deploy_payments",
    "S04_error_burst_orders",
    "N02_diurnal_ramp",
    "S08_dependency_timeout_payments",
    "S09_cascade_db_to_gateway",
    "S10_compound_deploy_plus_cpu",
    "S11_bad_deploy_orders",
    "S12_memory_leak_payments",
)


def ordered() -> list[Scenario]:
    return [by_id(i) for i in RUN_ORDER]


def by_id(sid: str) -> Scenario:
    for s in SCENARIOS:
        if s.id == sid:
            return s
    raise KeyError(sid)


def validate() -> list[str]:
    """Static sanity checks on the suite. Returns a list of problems (empty means OK)."""
    problems: list[str] = []
    ids = [s.id for s in SCENARIOS]
    if sorted(RUN_ORDER) != sorted(ids):
        problems.append("RUN_ORDER must list every scenario exactly once")
    if len(set(ids)) != len(ids):
        problems.append("duplicate scenario ids")
    covered = {i.fault for s in SCENARIOS if s.kind == "single" for i in s.injections}
    missing = set(FAULTS) - covered
    if missing:
        problems.append(f"faults without a single-fault scenario: {sorted(missing)}")
    if sum(s.kind == "compound" for s in SCENARIOS) < 2:
        problems.append("need >= 2 compound scenarios")
    if sum(s.kind == "negative" for s in SCENARIOS) < 2:
        problems.append("need >= 2 negative controls")
    for s in SCENARIOS:
        for i in s.injections:
            if i.svc not in SERVICES or i.fault not in FAULTS:
                problems.append(f"{s.id}: bad injection {i}")
        for t in s.truths:
            if t.root_service not in SERVICES or t.fault not in FAULTS:
                problems.append(f"{s.id}: bad truth {t}")
            if not t.actions or any(a not in ACTION_KINDS for a in t.actions):
                problems.append(f"{s.id}: bad actions {t.actions}")
        if s.negative and (s.injections or s.truths or not s.traffic):
            problems.append(f"{s.id}: negative control must have traffic only")
        if not s.negative and not (s.injections and s.truths):
            problems.append(f"{s.id}: fault scenario needs injections and truths")
    return problems
