"""The Train app: a Telegram Mini App for the gym. It opens from 📝 Log in
the app on the 🏋 Train card (and the bot's menu button) as a page on the
website (jonnybot.xyz/train), which proxies to these endpoints.

He types what he lifted, weight and reps per set, instead of tapping
✓/⤴/↓ per lift. The reps turn into the same outcomes the buttons give
(every set at the target: hit; two or more over: easy; any set under:
missed; fewer sets than planned: no change), so progression, deloads and
the Physique bar work exactly as before. Finish posts the summary in the
Telegram chat. The page also shows the week, his lifts and his bar, and
takes a weigh-in.

Auth: the website's bearer token (like every brain endpoint) plus the
Mini App's initData, signed by Telegram with the bot token, which must
belong to the owner's Telegram account.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import time
from datetime import date, timedelta
from typing import Callable
from urllib.parse import parse_qsl

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel

from .clock import to_iso, utc_now
from .coach import LIB, RUN_TITLE, monday

INIT_MAX_AGE_S = 7 * 86400  # the app can stay open a while; Telegram re-signs on every open


# ---------------------------------------------------------------- auth


def verify_init_data(init_data: str, bot_token: str, now: float | None = None,
                     max_age: int = INIT_MAX_AGE_S) -> dict:
    """The Telegram user who opened the Mini App, once the signature checks
    out (HMAC-SHA256 keyed with the bot token, per Telegram's docs)."""
    if not init_data or not bot_token:
        raise ValueError("open this from Telegram")
    fields = dict(parse_qsl(init_data, keep_blank_values=True))
    got = fields.pop("hash", "")
    secret = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()

    def sign(f: dict) -> str:
        check = "\n".join(f"{k}={v}" for k, v in sorted(f.items()))
        return hmac.new(secret, check.encode(), hashlib.sha256).hexdigest()

    # newer clients add an Ed25519 `signature` field: try with and without it
    without = {k: v for k, v in fields.items() if k != "signature"}
    if not got or not any(hmac.compare_digest(sign(f), got) for f in (fields, without)):
        raise ValueError("bad Telegram signature")
    age = (now or time.time()) - int(fields.get("auth_date") or 0)
    if age > max_age:
        raise ValueError("this link is old: close the app and open it again from Telegram")
    return json.loads(fields.get("user") or "{}")


# ---------------------------------------------------------------- reps -> outcome


def outcome(target: int, reps: list[int | None], planned_sets: int) -> str | None:
    """What the logged sets mean for progression (None: no change)."""
    done = [int(r) for r in reps if r is not None and int(r) >= 0]
    if not done:
        return None
    if min(done) < target:
        return "missed"
    if len(done) < planned_sets:
        return None  # short on sets, all at the target: hold
    return "easy" if min(done) >= target + 2 else "hit"


# ---------------------------------------------------------------- the app


class TrainApp:
    def __init__(self, coach, lean, store, clock):
        self.coach, self.lean, self.store, self.clock = coach, lean, store, clock
        with store._db() as c:
            c.executescript("""
create table if not exists coach_sets (
  session_id integer not null,
  exercise text not null,
  set_no integer not null,
  kg real,
  reps integer,
  logged_at text not null,
  primary key (session_id, exercise, set_no)
);
""")

    # -------- reading

    def _sets(self, sid: int) -> dict[str, list[dict]]:
        with self.store._db() as c:
            rows = c.execute("select exercise, set_no, kg, reps from coach_sets where session_id = ? "
                             "order by exercise, set_no", (sid,)).fetchall()
        out: dict[str, list[dict]] = {}
        for r in rows:
            out.setdefault(r["exercise"], []).append({"kg": r["kg"], "reps": r["reps"]})
        return out

    def _title(self, s: dict) -> str:
        if s["kind"] == "lift":
            return self.coach.tpl(s["template"])[0]
        return f"{RUN_TITLE.get(s['template'], s['template'])} {s['minutes'] or ''}′".strip()

    def week(self) -> list[dict]:
        mon = monday(self.clock.today())
        rows = self.coach.plan_week(mon)
        return [{"id": s["id"], "day": s["day"], "weekday": f"{date.fromisoformat(s['day']):%a}",
                 "kind": s["kind"], "title": self._title(s), "status": s["status"]} for s in rows]

    def _pick(self, week: list[dict], sid: int | None) -> int | None:
        if sid:
            return sid
        today = self.clock.today().isoformat()
        for pick in (lambda s: s["day"] == today and s["kind"] == "lift" and s["status"] == "planned",
                     lambda s: s["day"] == today and s["status"] == "planned",
                     lambda s: s["day"] < today and s["kind"] == "lift" and s["status"] == "planned",
                     lambda s: s["day"] > today and s["kind"] == "lift" and s["status"] == "planned"):
            hit = [s for s in week if pick(s)]
            if hit:
                return hit[-1]["id"] if hit[0]["day"] < today else hit[0]["id"]
        return None

    def session(self, sid: int) -> dict | None:
        s = self.coach.session(sid)
        if s is None:
            return None
        day = date.fromisoformat(s["day"])
        level, reasons = self.coach.readiness()
        out = {"id": s["id"], "day": s["day"], "date": f"{day:%a %-d %b}", "kind": s["kind"], "status": s["status"],
               "title": self._title(s), "readiness": level, "readiness_why": reasons}
        if s["kind"] == "run":
            out["plan"] = self.coach.run_plan(s, level)
            return out
        out["note"] = self.coach.day_note(s["template"]) if hasattr(self.coach, "day_note") else ""
        logged = self._sets(sid)
        out["exercises"] = []
        for x in self.coach.lift_plan(s["template"], day, level):
            ex = LIB[x["key"]]
            out["exercises"].append({
                "key": x["key"], "name": x["name"], "sets": x["sets"], "reps": x["reps"], "lo": ex.lo, "hi": ex.hi,
                "kg": x["load"], "loadable": ex.inc is not None, "bodyweight": x["bodyweight"], "rir": x["rir"],
                "deload": x["deload"], "cue": x["cue"], "logged": logged.get(x["key"], []),
                "outcome": s["results"].get(x["key"])})
        return out

    def lifts(self) -> list[dict]:
        with self.store._db() as c:
            rows = c.execute("select exercise, load, reps, history from coach_lifts").fetchall()
        out = []
        for r in rows:
            if r["exercise"] not in LIB:
                continue
            hist = json.loads(r["history"] or "[]")
            out.append({"key": r["exercise"], "name": LIB[r["exercise"]].name, "kg": r["load"], "reps": r["reps"],
                        "last": hist[-1]["day"] if hist else None,
                        "trend": [h.get("load") for h in hist[-8:]]})
        return sorted(out, key=lambda x: x["last"] or "", reverse=True)

    def body(self) -> dict:
        out: dict = {"weight": None, "physique": None, "targets": None, "kind": None}
        w = self.store.get_logs(None, "weight", 60, limit=1)
        if w:
            out["weight"] = {"kg": w[0]["value"], "when": w[0].get("logged_at")}
        if self.lean is not None and self.lean.active():
            ph = self.lean.physique()
            if ph:
                out["physique"] = {"pct": ph["pct"], "parts": ph["parts"], "bf": ph["progress"]["bf"],
                                   "target_bf": ph["progress"]["target_bf"]}
            out["kind"] = self.lean.day_kind()
            t = self.lean.targets()
            if t:
                out["targets"] = {k: t[k] for k in ("kcal", "protein_g", "carbs_g", "fat_g") if k in t}
        return out

    def state(self, sid: int | None = None) -> dict:
        if not self.coach.profile():
            return {"ready": False}
        week = self.week()
        pick = self._pick(week, sid)
        return {"ready": True, "today": self.clock.today().isoformat(), "week": week,
                "session": self.session(pick) if pick else None, "lifts": self.lifts(), "body": self.body()}

    # -------- writing

    def log_lift(self, sid: int, key: str, kg: float | None, reps: list[int | None]) -> dict:
        s = self.coach.session(sid)
        if s is None or s["kind"] != "lift":
            raise ValueError("no such lifting session")
        if s["status"] == "done":
            raise ValueError("that session is finished")
        plan = next((x for x in self.coach.lift_plan(s["template"], date.fromisoformat(s["day"])) if x["key"] == key), None)
        if plan is None:
            raise ValueError("that lift isn't in this session")
        ex = LIB[key]
        if len(reps) > 10 or any(r is not None and not 0 <= int(r) <= 100 for r in reps):
            raise ValueError("reps look wrong")
        if kg is not None and ex.inc is not None and kg > 0 and not plan["deload"] and kg != plan["load"]:
            self.coach.set_weight(key, kg)  # he used another weight: that's the weight now (not on deload weeks)
        now = to_iso(utc_now())
        with self.store._db() as c:
            c.execute("delete from coach_sets where session_id = ? and exercise = ?", (sid, key))
            c.executemany("insert into coach_sets (session_id, exercise, set_no, kg, reps, logged_at) "
                          "values (?, ?, ?, ?, ?, ?)",
                          [(sid, key, i + 1, kg if kg and kg > 0 else None, r, now)
                           for i, r in enumerate(reps) if r is not None])
        result = outcome(plan["reps"], reps, plan["sets"])
        if result:
            self.coach.record(sid, key, result)
        elif key in s["results"]:
            s["results"].pop(key)
            self.coach._update_session(sid, results=s["results"])
        return self.state(sid)

    def finish(self, sid: int) -> tuple[str, dict]:
        s = self.coach.session(sid)
        if s is None:
            raise ValueError("no such session")
        if s["kind"] == "run":
            self.coach.complete_run(sid, "done")
            return f"✅ {self._title(s)} done.", self.state(sid)
        if not s["results"]:
            raise ValueError("log at least one lift first")
        summary = self.coach.finish(sid)
        return f"🏋 {self._title(s)} logged in the app. {summary}", self.state(sid)

    def skip(self, sid: int) -> dict:
        s = self.coach.session(sid)
        if s is None or s["status"] != "planned":
            raise ValueError("no planned session to skip")
        if s["kind"] == "run":
            self.coach.complete_run(sid, "skipped")
        else:
            self.coach._update_session(sid, status="skipped", completed_at=to_iso(utc_now()))
        return self.state()

    def weigh_in(self, kg: float) -> dict:
        if self.lean is None:
            raise ValueError("no lean goal here")
        self.lean.log_weight(kg)
        return self.state()


# ---------------------------------------------------------------- HTTP


class LiftIn(BaseModel):
    sid: int
    key: str
    kg: float | None = None
    reps: list[int | None] = []


class SidIn(BaseModel):
    sid: int


class WeightIn(BaseModel):
    kg: float


def make_router(get_service: Callable, require_token: Callable) -> APIRouter:
    router = APIRouter(prefix="/life/train", dependencies=[Depends(require_token)])

    def app_for(x_telegram_init_data: str = Header(default="")) -> tuple[object, TrainApp]:
        svc = get_service()
        coach = getattr(getattr(svc, "life", None), "coach", None) if svc else None
        if svc is None or coach is None:
            raise HTTPException(503, "Life HQ isn't running")
        try:
            user = verify_init_data(x_telegram_init_data, os.environ.get("TELEGRAM_BOT_TOKEN", ""))
        except ValueError as e:
            raise HTTPException(401, str(e))
        if not svc.owner_chat or user.get("id") != svc.owner_chat:
            raise HTTPException(403, "this app is only for Jarvis's owner")
        if not hasattr(svc, "train_app"):
            svc.train_app = TrainApp(coach, getattr(svc.life, "lean", None), svc.store, svc.clock)
        return svc, svc.train_app

    def run(fn, *args):
        try:
            return fn(*args)
        except ValueError as e:
            raise HTTPException(400, str(e))

    @router.get("/state")
    async def state(sid: int | None = None, ctx=Depends(app_for)):
        return await asyncio.to_thread(run, ctx[1].state, sid)

    @router.post("/lift")
    async def lift(body: LiftIn, ctx=Depends(app_for)):
        return await asyncio.to_thread(run, ctx[1].log_lift, body.sid, body.key, body.kg, body.reps)

    @router.post("/finish")
    async def finish(body: SidIn, ctx=Depends(app_for)):
        svc, app = ctx
        text, st = await asyncio.to_thread(run, app.finish, body.sid)
        try:  # the chat keeps the record, as if he'd tapped Finish there
            await svc.notify(text, "train-app", getattr(svc.life.coach, "area", None))
        except Exception:
            pass
        return {**st, "message": text}

    @router.post("/skip")
    async def skip(body: SidIn, ctx=Depends(app_for)):
        return await asyncio.to_thread(run, ctx[1].skip, body.sid)

    @router.post("/weight")
    async def weight(body: WeightIn, ctx=Depends(app_for)):
        return await asyncio.to_thread(run, ctx[1].weigh_in, body.kg)

    return router
