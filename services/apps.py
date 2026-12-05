"""Business routes for the five demo services.

gateway :8101 -> orders :8102 -> payments :8103 -> dbproxy :8105
                         orders -> inventory :8104
"""
from __future__ import annotations

import asyncio
import random
import sqlite3
import threading
import time
import uuid
from typing import Any

from fastapi import FastAPI, Request

from .common import VAR, ServiceError, ServiceRuntime, Limiter, make_app

ITEMS = {f"sku-{i:03d}": {"sku": f"sku-{i:03d}", "name": n, "price": p}
         for i, (n, p) in enumerate([("keyboard", 49.0), ("mouse", 19.0), ("monitor", 189.0), ("laptop stand", 39.0),
                                     ("usb-c hub", 29.0), ("webcam", 59.0), ("headset", 79.0), ("desk lamp", 25.0)])}


def _tid(request: Request) -> str:
    return getattr(request.state, "trace_id", uuid.uuid4().hex[:16])


# ---------------- gateway ----------------
def register_gateway(app: FastAPI, rt: ServiceRuntime) -> None:
    @app.post("/api/checkout")
    async def checkout(request: Request, body: dict | None = None):
        body = body or {}
        if rt.is_isolated("orders"):
            raise ServiceError(503, "orders isolated by circuit breaker; checkout unavailable", dep="orders")
        res = await rt.call("orders", "POST", "/orders", _tid(request), body)
        return {"ok": True, "order": res}

    @app.get("/api/catalog")
    async def catalog(request: Request):
        if rt.is_isolated("orders"):
            return {"items": list(ITEMS.values()), "stale": True}
        return await rt.call("orders", "GET", "/catalog", _tid(request))

    @app.get("/api/orders/{oid}")
    async def get_order(oid: str, request: Request):
        return await rt.call("orders", "GET", f"/orders/{oid}", _tid(request))


# ---------------- orders ----------------
def register_orders(app: FastAPI, rt: ServiceRuntime) -> None:
    store: dict[str, dict[str, Any]] = {}

    @app.post("/orders")
    async def create(request: Request, body: dict | None = None):
        body = body or {}
        tid = _tid(request)
        sku = body.get("sku") or random.choice(list(ITEMS))
        qty = int(body.get("qty") or 1)
        if rt.is_isolated("inventory"):
            reserved = {"reserved": True, "deferred": True}
        else:
            reserved = await rt.call("inventory", "POST", "/reserve", tid, {"sku": sku, "qty": qty})
        amount = ITEMS.get(sku, {"price": 10.0})["price"] * qty
        oid = uuid.uuid4().hex[:10]
        if rt.is_isolated("payments"):
            pay = {"status": "deferred"}
        else:
            pay = await rt.call("payments", "POST", "/charge", tid, {"order_id": oid, "amount": amount})
        order = {"id": oid, "sku": sku, "qty": qty, "amount": amount, "payment": pay.get("status", "ok"),
                 "reserved": reserved.get("reserved", True)}
        store[oid] = order
        if len(store) > 5000:
            store.pop(next(iter(store)))
        return order

    @app.get("/orders/{oid}")
    async def get(oid: str):
        o = store.get(oid)
        if o is None:
            return {"id": oid, "status": "unknown"}
        return o

    @app.get("/catalog")
    async def catalog(request: Request):
        if rt.is_isolated("inventory"):
            return {"items": list(ITEMS.values()), "stale": True}
        return await rt.call("inventory", "GET", "/items", _tid(request))


# ---------------- payments ----------------
def register_payments(app: FastAPI, rt: ServiceRuntime) -> None:
    @app.post("/charge")
    async def charge(request: Request, body: dict | None = None):
        body = body or {}
        if rt.is_isolated("dbproxy"):
            raise ServiceError(503, "dbproxy isolated; cannot persist payment", dep="dbproxy")
        sql = "INSERT INTO payments(order_id, amount, ts) VALUES (?, ?, ?)"
        await rt.call("dbproxy", "POST", "/query", _tid(request),
                      {"sql": sql, "params": [body.get("order_id", "x"), body.get("amount", 0), time.time()]})
        return {"status": "captured", "order_id": body.get("order_id")}


# ---------------- inventory ----------------
def register_inventory(app: FastAPI, rt: ServiceRuntime) -> None:
    stock = {k: 10_000 for k in ITEMS}

    @app.get("/items")
    async def items():
        if "items" not in rt.cache:
            await asyncio.sleep(0.02)  # cache miss -> "backing store" read
            rt.cache["items"] = [dict(v, stock=stock[k]) for k, v in ITEMS.items()]
        return {"items": rt.cache["items"]}

    @app.post("/reserve")
    async def reserve(body: dict | None = None):
        body = body or {}
        sku = body.get("sku", "sku-000")
        qty = int(body.get("qty", 1))
        if sku not in stock:
            return {"reserved": False, "reason": "unknown sku"}
        stock[sku] = max(0, stock[sku] - qty) or 10_000  # auto-restock for the demo
        rt.cache[f"stock:{sku}"] = stock[sku]
        return {"reserved": True, "sku": sku, "remaining": stock[sku]}


# ---------------- dbproxy ----------------
POOL_SIZE = 8
POOL_TIMEOUT_S = 1.0


def register_dbproxy(app: FastAPI, rt: ServiceRuntime) -> None:
    rt.pool_default = POOL_SIZE
    rt.pool = Limiter(int(rt.config("pool_size", POOL_SIZE)))
    dbfile = VAR / "db" / "app.sqlite"
    dbfile.parent.mkdir(parents=True, exist_ok=True)
    local = threading.local()

    def conn() -> sqlite3.Connection:
        c = getattr(local, "c", None)
        if c is None:
            c = sqlite3.connect(dbfile, timeout=2.0)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("CREATE TABLE IF NOT EXISTS payments(order_id TEXT, amount REAL, ts REAL)")
            local.c = c
        return c

    def run(sql: str, params: list[Any]) -> int:
        c = conn()
        cur = c.execute(sql, params)
        c.commit()
        if random.random() < 0.01:
            c.execute("DELETE FROM payments WHERE ts < ?", (time.time() - 3600,))
            c.commit()
        return cur.rowcount

    @app.post("/query")
    async def query(body: dict | None = None):
        body = body or {}
        assert rt.pool is not None
        t0 = time.perf_counter()
        ok = await rt.pool.acquire(timeout=POOL_TIMEOUT_S)
        if not ok:
            raise ServiceError(503, "pool exhausted: timed out waiting for connection",
                               pool_in_use=rt.pool.in_use, pool_size=rt.pool.capacity,
                               waiters=len(rt.pool._waiters), wait_ms=round((time.perf_counter() - t0) * 1000))
        try:
            sql = str(body.get("sql", "SELECT 1"))
            if not sql.lstrip().upper().startswith(("INSERT INTO PAYMENTS", "SELECT")):
                raise ServiceError(400, "statement not allowed")
            rows = await asyncio.to_thread(run, sql, list(body.get("params", [])))
            return {"ok": True, "rows": rows}
        finally:
            rt.pool.release()


REGISTRY = {
    "gateway": register_gateway,
    "orders": register_orders,
    "payments": register_payments,
    "inventory": register_inventory,
    "dbproxy": register_dbproxy,
}


def build(name: str) -> FastAPI:
    return make_app(name, REGISTRY[name])
