"""HTTP API for ArcMate teammates and onboarding (docs/TEAMMATES_API.md). Mounted by sentinel/api.py."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Body, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

from . import teammates as T

router = APIRouter()


def _auth(request: Request) -> None:
    from .api import require_token  # same admin-token rule as the rest of the API
    require_token(request)


AUTH = [Depends(_auth)]


def hub() -> T.TeammateHub:
    h = T.get_hub()
    if h is None:
        from .api import engine
        h = T.attach(engine())
    return h


def _get(tid: str) -> dict:
    t = hub().get(tid)
    if t is None:
        raise HTTPException(404, f"teammate {tid} not found")
    return t


@router.get("/api/teammates")
def list_teammates():
    h = hub()
    views = [h.view(t) for t in h.list()]
    return {"teammates": views, "summary": h.summary(views)}


@router.post("/api/teammates", dependencies=AUTH, status_code=201)
def create_teammate(body: dict = Body(...)):
    try:
        t = hub().create({**body, "created_by": body.get("created_by") or "operator"})
    except ValueError as e:
        raise HTTPException(422, str(e))
    return hub().view(t)


@router.get("/api/teammates/{tid}")
def get_teammate(tid: str, activity: int = 20):
    d = hub().detail(tid, activity)
    if d is None:
        raise HTTPException(404, f"teammate {tid} not found")
    return d


@router.patch("/api/teammates/{tid}", dependencies=AUTH)
def patch_teammate(tid: str, body: dict = Body(...)):
    _get(tid)
    try:
        return hub().view(hub().update(tid, body))
    except ValueError as e:
        raise HTTPException(422, str(e))


@router.delete("/api/teammates/{tid}", dependencies=AUTH)
def delete_teammate(tid: str):
    if not hub().delete(tid):
        raise HTTPException(404, f"teammate {tid} not found")
    return {"deleted": tid}


@router.post("/api/teammates/{tid}/message", dependencies=AUTH)
async def message_teammate(tid: str, body: dict = Body(...)):
    _get(tid)
    text = str(body.get("text") or body.get("message") or "").strip()
    if not text:
        raise HTTPException(422, "text required")
    return await asyncio.to_thread(hub().message, tid, text[:4000])


@router.post("/api/teammates/{tid}/interrupt", dependencies=AUTH)
def interrupt_teammate(tid: str):
    _get(tid)
    return {"interrupted": hub().interrupt(tid)}


@router.post("/api/teammates/{tid}/pause", dependencies=AUTH)
def pause_teammate(tid: str):
    _get(tid)
    return hub().view(hub().set_paused(tid, True))


@router.post("/api/teammates/{tid}/resume", dependencies=AUTH)
def resume_teammate(tid: str):
    _get(tid)
    return hub().view(hub().set_paused(tid, False))


@router.post("/api/teammates/{tid}/run", dependencies=AUTH)
async def run_job(tid: str, body: dict = Body(default={})):
    _get(tid)
    try:
        out = await asyncio.to_thread(hub().run_job, tid, str(body.get("job") or "predictive"), bool(body.get("llm")))
    except ValueError as e:
        raise HTTPException(422, str(e))
    return {"insights": out}


@router.get("/api/teammates/{tid}/activity")
def teammate_activity(tid: str, limit: int = 50, after: int | None = None):
    _get(tid)
    return {"activity": hub().activities(tid, limit, after)}


@router.get("/api/insights")
def list_insights(teammate: str | None = None, kind: str | None = None, limit: int = 50):
    return {"insights": hub().insights(teammate, kind, limit)}


@router.get("/api/incidents/{iid}/assignment")
def incident_assignment(iid: int):
    a = hub().assignment(iid)
    if a is None:
        return JSONResponse({"detail": "no teammate assignment"}, status_code=404)
    return a


# ---------------------------------------------------------------------------------------------- onboarding
@router.post("/api/teammates/onboard", dependencies=AUTH)
async def onboard_start(body: dict = Body(...)):
    from . import onboarding
    goal = str(body.get("goal") or "").strip()
    if not goal:
        raise HTTPException(422, "goal required")
    return await asyncio.to_thread(onboarding.start, hub(), goal[:1000], str(body.get("created_by") or "operator"))


@router.get("/api/teammates/onboard/{sid}")
def onboard_get(sid: str):
    from . import onboarding
    s = onboarding.get(hub(), sid)
    if s is None:
        raise HTTPException(404, "onboarding session not found")
    return s


@router.post("/api/teammates/onboard/{sid}/answer", dependencies=AUTH)
async def onboard_answer(sid: str, body: dict = Body(...)):
    from . import onboarding
    try:
        return await asyncio.to_thread(onboarding.answer, hub(), sid, body)
    except KeyError:
        raise HTTPException(404, "onboarding session not found")
    except ValueError as e:
        raise HTTPException(409, str(e))


@router.post("/api/teammates/onboard/{sid}/confirm", dependencies=AUTH)
def onboard_confirm(sid: str, body: dict = Body(default={})):
    from . import onboarding
    try:
        return onboarding.confirm(hub(), sid, body)
    except KeyError:
        raise HTTPException(404, "onboarding session not found")
    except ValueError as e:
        raise HTTPException(409, str(e))
