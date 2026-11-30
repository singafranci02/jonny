"""The lean goal: one percentage for how far he is toward the body he's
after, and one for how well today's eating and training served it.

Built from his body scans (InBody, DEXA...) and fed by ~30 seconds a day,
inside messages he already gets (no new ones):

- Morning brief: one tap for this morning's weight (buttons around his last
  weight); on Sundays a second row for the waist. Plus today's targets.
- Evening check-in: five rows (protein, eating, training, sleep, salt and
  alcohol). Each tap updates the score line in the same message.
- Optional detail: a meal photo, voice note or text is estimated by Jarvis
  and logged with meal_log; the evening rows then pre-tick themselves.

Goal %: fat lost since the first scan, over the fat to lose to reach the
target body fat while keeping his lean mass. Between scans the fat is
estimated from the 7-day average weight (85% of weight lost counts as fat
when protein and lifting hold the muscle) blended with the waist (the change
in relative fat mass, RFM = 64 - 20 x height / waist, applied to his last
scan). A new scan re-anchors everything.

Day %: protein 30, eating 30, training 20, sleep 10, salt and alcohol 10
(the face holds water from both), scored over the rows answered.

Physique %: the bar he sees. Lean (the goal % above) 50%, Strength 30%
(his chest and arm lifts' estimated 1-rep max against +10% from where he
started: lifts that climb on a cut mean muscle kept and built), Engine 20%
(his longest run of the last 3 weeks against the target, 75 min). Parts
without data yet are left out of the average.

Usual meals: his routine (e.g. the weekday breakfast) is counted on its
days without him logging it; logging a meal for that slot replaces it.

Deterministic, no model calls. Data: settings body_scans and lean_goal;
logs weight, waist_cm, protein_g and kcal (meals), lean_protein,
lean_eating, trained, sleep_hours, lean_clean; settings usual_meals.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta

from ..tools import Tool
from .clock import utc_now
from .strava import day_targets

TARGET_BF = 11.0  # % body fat: lean enough for a defined face and visible abs on most men
FAT_SHARE_LOSS = 0.85  # of weight lost on a high-protein, lifting cut
FAT_SHARE_GAIN = 0.6
PLANNED_FAT_KG_WEEK = 0.45  # what a 500 kcal/day deficit gives
RESCAN_WEEKS = 8
STRENGTH_GAIN = 0.10  # the Strength bar's goal: +10% on his chest and arm lifts
ENGINE_MIN = 75  # the Engine bar's goal: a 75-minute easy run
PARTS = {"lean": ("Lean", 0.5), "strength": ("Strength", 0.3), "engine": ("Engine", 0.2)}
KEY_LIFTS = {"bench", "db_bench", "incline_db", "dip", "landmine", "fly", "curl", "db_curl", "hammer", "cable_curl",
             "pushdown", "oh_ext", "oh_cable_ext"}  # chest and arms
SLOTS = ("breakfast", "lunch", "dinner", "snack")
DAYSETS = {"weekdays": range(0, 5), "weekends": range(5, 7), "daily": range(0, 7)}
TRAIN_DAY = {"minutes": 45, "intensity": 5}  # +300 kcal in day_targets
HARD_DAY = {"minutes": 60, "intensity": 7}  # +500 kcal

# row -> (label, max points); the card shows them in this order
ROWS = {
    "p": ("Protein", 30),
    "e": ("Eating", 30),
    "t": ("Training", 20),
    "s": ("Sleep", 10),
    "c": ("Salt & alcohol", 10),
}
PROTEIN_POINTS = (0, 12, 22, 30)  # bands: <65%, 65-85%, 85-100%, target hit
EATING = (("Light", 24), ("On plan", 30), ("Over", 10), ("Way over", 0))  # <85%, 85-110%, 110-130%, more
CLEAN = (("Alcohol", 0), ("Salty/junk", 5), ("Clean", 10))  # value = index
SLEEP_CHOICES = (5, 6, 7, 8, 9)
METRIC = {"p": "lean_protein", "e": "lean_eating", "t": "trained", "s": "sleep_hours", "c": "lean_clean"}
PREFER_AREA = {"p": "fitness", "e": "fitness", "t": "fitness", "s": "health", "c": "health",
               "weight": "fitness", "waist": "fitness", "meal": "fitness"}

SCAN_FIELDS = ("weight_kg", "body_fat_pct", "fat_kg", "ffm_kg", "smm_kg", "bmr", "visceral", "waist_cm",
               "height_cm", "trunk_fat_pct", "limb_fat_pct")
SCAN_RANGES = {"weight_kg": (30, 300), "body_fat_pct": (2, 60), "fat_kg": (1, 150), "ffm_kg": (20, 150),
               "smm_kg": (10, 90), "bmr": (800, 4000), "visceral": (1, 30), "waist_cm": (40, 200),
               "height_cm": (120, 230), "trunk_fat_pct": (20, 500), "limb_fat_pct": (20, 500)}


def bar(pct: float | None, width: int = 10) -> str:
    n = 0 if pct is None else max(0, min(width, round(pct / 100 * width)))
    return "▓" * n + "░" * (width - n)


def _r5(x: float) -> int:
    return int(5 * round(x / 5))


def _fmt_date(d: str) -> str:
    return date.fromisoformat(d).strftime("%-d %b %Y")


class Lean:
    def __init__(self, store, clock, area_ids: list[str], coach=None):
        self.store = store
        self.clock = clock
        self.area_ids = area_ids
        self.coach = coach

    def _area(self, key: str) -> str:
        pref = PREFER_AREA.get(key, "fitness")
        return pref if pref in self.area_ids else self.area_ids[0]

    # ---------------------------------------------------------------- scans and goal

    def scans(self) -> list[dict]:
        return sorted(self.store.get_setting("body_scans") or [], key=lambda s: s["date"])

    def active(self) -> bool:
        return bool(self.scans())

    def add_scan(self, day: str, source: str = "", **fields) -> dict:
        """Record a body scan. Missing fat/lean/BMR values are derived from
        the ones given; a scan on the same date replaces the old one."""
        d = date.fromisoformat(str(day)[:10]).isoformat()
        s = {"date": d, "source": (source or "").strip()[:40]}
        for k in SCAN_FIELDS:
            v = fields.get(k)
            if v in (None, ""):
                continue
            v = float(v)
            lo, hi = SCAN_RANGES[k]
            if not lo <= v <= hi:
                raise ValueError(f"{k} {v:g} looks wrong (expected {lo}-{hi})")
            s[k] = round(v, 2)
        w = s.get("weight_kg")
        if not w:
            raise ValueError("a scan needs weight_kg")
        if "fat_kg" not in s and "body_fat_pct" in s:
            s["fat_kg"] = round(w * s["body_fat_pct"] / 100, 2)
        if "fat_kg" not in s and "ffm_kg" in s:
            s["fat_kg"] = round(w - s["ffm_kg"], 2)
        if "fat_kg" not in s:
            raise ValueError("a scan needs body_fat_pct, fat_kg or ffm_kg")
        s.setdefault("body_fat_pct", round(s["fat_kg"] / w * 100, 1))
        s.setdefault("ffm_kg", round(w - s["fat_kg"], 2))
        s.setdefault("bmr", round(370 + 21.6 * s["ffm_kg"]))  # Katch-McArdle, what InBody uses
        if not s.get("height_cm"):
            prev = [x for x in self.scans() if x.get("height_cm")]
            if prev:
                s["height_cm"] = prev[-1]["height_cm"]
        scans = [x for x in self.scans() if x["date"] != d] + [s]
        self.store.set_setting("body_scans", sorted(scans, key=lambda x: x["date"]))
        return s

    def goal(self) -> dict:
        g = self.store.get_setting("lean_goal") or {}
        scans = self.scans()
        start = g.get("start") if any(x["date"] == g.get("start") for x in scans) else (scans[0]["date"] if scans else None)
        return {"target_bf": float(g.get("target_bf") or TARGET_BF), "start": start}

    def set_goal(self, target_bf: float) -> dict:
        t = float(target_bf)
        if not 4 <= t <= 30:
            raise ValueError("target body fat should be between 4 and 30%")
        g = self.store.get_setting("lean_goal") or {}
        g["target_bf"] = round(t, 1)
        self.store.set_setting("lean_goal", g)
        return self.goal()

    # ---------------------------------------------------------------- measurements

    def _local_day(self, iso: str) -> date:
        return self.clock.local(iso).date()

    def _since(self, metric: str, after: str, days: int = 60) -> list[dict]:
        """Logs of a metric on or after the date `after` (YYYY-MM-DD), oldest first."""
        rows = [r for r in self.store.get_logs(None, metric, days, limit=500) if r["value"] is not None]
        return sorted((r for r in rows if self._local_day(r["logged_at"]).isoformat() >= after),
                      key=lambda r: r["logged_at"])

    def weight_now(self, after: str) -> tuple[float, int] | None:
        """(average of the last 7 days' weigh-ins, how many), or the latest
        weigh-in of the last 30 days; only weigh-ins since `after` count."""
        rows = self._since("weight", after, 30)
        if not rows:
            return None
        week = [r["value"] for r in rows if (utc_now() - datetime.fromisoformat(r["logged_at"].replace("Z", "+00:00"))).days < 7]
        if week:
            return round(sum(week) / len(week), 2), len(week)
        return float(rows[-1]["value"]), 1

    def waist_now(self, after: str) -> float | None:
        rows = self._since("waist_cm", after, 21)
        return float(rows[-1]["value"]) if rows else None

    def estimate(self) -> dict | None:
        """Where his body is now: the last scan, moved by weigh-ins and the
        waist since. Keys: weight, fat_kg, bf, sources (what it rests on)."""
        scans = self.scans()
        if not scans:
            return None
        a = scans[-1]
        w = self.weight_now(a["date"])
        weight = w[0] if w else a["weight_kg"]
        estimates, sources = [], []
        if w:
            dw = weight - a["weight_kg"]
            estimates.append(a["fat_kg"] + dw * (FAT_SHARE_LOSS if dw < 0 else FAT_SHARE_GAIN))
            sources.append(f"{w[1]} weigh-in{'s' if w[1] != 1 else ''} (avg {weight:g} kg)")
        waist = self.waist_now(a["date"])
        if waist and a.get("waist_cm") and a.get("height_cm"):
            bf = a["body_fat_pct"] + 20 * a["height_cm"] * (1 / a["waist_cm"] - 1 / waist)
            estimates.append(bf / 100 * weight)
            sources.append(f"waist {waist:g} cm")
        fat = sum(estimates) / len(estimates) if estimates else a["fat_kg"]
        fat = max(0.5, fat)
        return {"weight": round(weight, 1), "fat_kg": round(fat, 1), "bf": round(fat / weight * 100, 1),
                "sources": sources, "scan": a, "fat_exact": fat}

    def progress(self) -> dict | None:
        est = self.estimate()
        if est is None:
            return None
        g = self.goal()
        start = next(x for x in self.scans() if x["date"] == g["start"])
        t = g["target_bf"] / 100
        ffm = est["scan"]["ffm_kg"]
        target_fat = ffm * t / (1 - t)
        to_lose = start["fat_kg"] - target_fat
        pct = 100.0 if to_lose <= 0 else (start["fat_kg"] - est["fat_exact"]) / to_lose * 100
        return {**est, "pct": max(0, min(100, round(pct))), "target_bf": g["target_bf"], "start": start,
                "target_fat": round(target_fat, 1), "target_weight": round(ffm / (1 - t), 1),
                "remaining": round(max(0.0, est["fat_exact"] - target_fat), 1)}

    def fat_rate(self) -> float | None:
        """Fat lost per week (kg) from the weigh-in trend of the last 5
        weeks: a least-squares line through 4+ weigh-ins spanning 10+ days."""
        scans = self.scans()
        if not scans:
            return None
        rows = self._since("weight", max(scans[-1]["date"], (self.clock.today() - timedelta(days=35)).isoformat()), 36)
        if len(rows) < 4:
            return None
        t0 = datetime.fromisoformat(rows[0]["logged_at"].replace("Z", "+00:00"))
        xs = [(datetime.fromisoformat(r["logged_at"].replace("Z", "+00:00")) - t0).total_seconds() / 86400 for r in rows]
        ys = [r["value"] for r in rows]
        if xs[-1] - xs[0] < 10:
            return None
        mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
        slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=True)) / sum((x - mx) ** 2 for x in xs)
        week = slope * 7
        return round(-week * (FAT_SHARE_LOSS if week < 0 else FAT_SHARE_GAIN), 2)

    # ---------------------------------------------------------------- usual meals

    def usual_meals(self) -> list[dict]:
        return self.store.get_setting("usual_meals") or []

    def save_usual(self, name: str, protein_g: float, kcal: float, slot: str = "snack", days: str = "daily",
                   assume: bool = False) -> dict:
        """A meal he has often. assume: count it on its days without him
        logging it (his routine), unless he logs another meal for that slot."""
        name = " ".join(str(name).split())[:80]
        if not name or slot not in SLOTS or days not in DAYSETS:
            raise ValueError(f"needs a name, slot one of {', '.join(SLOTS)}, days one of {', '.join(DAYSETS)}")
        if not 0 <= protein_g <= 300 or not 0 <= kcal <= 4000:
            raise ValueError("protein 0-300 g and kcal 0-4000")
        meal = {"name": name, "protein_g": round(float(protein_g)), "kcal": round(float(kcal)), "slot": slot,
                "days": days, "assume": bool(assume)}
        meals = [m for m in self.usual_meals() if m["name"].lower() != name.lower()] + [meal]
        self.store.set_setting("usual_meals", meals)
        return meal

    def forget_usual(self, name: str) -> bool:
        meals = self.usual_meals()
        keep = [m for m in meals if m["name"].lower() != str(name).strip().lower()]
        self.store.set_setting("usual_meals", keep)
        return len(keep) < len(meals)

    def assumed_meals(self, day: date, logs: dict) -> list[dict]:
        """His routine meals for the day that he hasn't replaced by logging that slot."""
        logged = {(r.get("note") or "")[1:].split("]")[0] for r in logs.get("protein_g", [])
                  if (r.get("note") or "").startswith("[")}
        return [m for m in self.usual_meals() if m.get("assume") and day.weekday() in DAYSETS[m["days"]]
                and m["slot"] not in logged]

    # ---------------------------------------------------------------- physique

    def strength(self) -> dict | None:
        """His chest and arm lifts: the average change in estimated 1-rep
        max (Epley) from the first logged session to the latest one that
        wasn't missed, against STRENGTH_GAIN."""
        if self.coach is None:
            return None
        with self.store._db() as c:
            rows = c.execute("select exercise, history from coach_lifts").fetchall()
        gains = []
        for r in rows:
            if r["exercise"] not in KEY_LIFTS:
                continue
            hist = [h for h in json.loads(r["history"] or "[]") if h.get("load") and h.get("outcome") != "missed"]
            if len(hist) >= 2:
                e1 = [h["load"] * (1 + h["reps"] / 30) for h in (hist[0], hist[-1])]
                gains.append(e1[1] / e1[0] - 1)
        if not gains:
            return None
        gain = sum(gains) / len(gains)
        return {"pct": max(0, min(100, round(gain / STRENGTH_GAIN * 100))), "gain": round(gain * 100, 1),
                "lifts": len(gains)}

    def engine(self) -> dict | None:
        """His longest run of the last 3 weeks (Strava, or a coach run he
        ticked off) against the target minutes."""
        longest = 0.0
        if self.coach is not None:
            longest = max([m for _, m in self.coach.run_minutes_by_day(21)] or [0])
            if self.coach.profile():
                today = self.clock.today()
                for s in self.coach.sessions(today - timedelta(days=21), today):
                    if s["kind"] == "run" and s["status"] == "done":
                        longest = max(longest, (s["results"] or {}).get("strava_minutes") or s["minutes"] or 0)
        if not longest:
            return None
        target = int((self.store.get_setting("lean_goal") or {}).get("engine_min") or ENGINE_MIN)
        return {"pct": min(100, round(longest / target * 100)), "longest": round(longest), "target": target}

    def physique(self) -> dict | None:
        """The bar: lean, strength and engine weighted 50/30/20 over the parts with data."""
        p = self.progress()
        if p is None:
            return None
        parts = {"lean": p["pct"]}
        st, en = self.strength(), self.engine()
        if st:
            parts["strength"] = st["pct"]
        if en:
            parts["engine"] = en["pct"]
        w = sum(PARTS[k][1] for k in parts)
        return {"pct": round(sum(PARTS[k][1] * v for k, v in parts.items()) / w), "parts": parts,
                "progress": p, "strength": st, "engine": en}

    # ---------------------------------------------------------------- targets

    def day_kind(self, day: date | None = None) -> str:
        """rest / train / hard for the day, from the coach's plan."""
        day = day or self.clock.today()
        c = self.coach
        if c is None or not c.profile():
            return "rest"
        kinds = [s for s in c.sessions(day, day) if s["status"] != "skipped"]
        if any(s["kind"] == "run" and s["template"] == "long" for s in kinds):
            return "hard"
        return "train" if kinds else "rest"

    def targets(self, kind: str | None = None) -> dict | None:
        est = self.estimate()
        if est is None:
            return None
        kind = kind or self.day_kind()
        a = est["scan"]
        adjust = int(((self.store.get_setting("coach_profile") or {}).get("kcal_adjust")) or 0)
        feature = {"train": TRAIN_DAY, "hard": HARD_DAY}.get(kind)
        t = day_targets("cut", est["weight"], feature, adjust, bmr=a.get("bmr"), ffm=a["ffm_kg"])
        return {**t, "kind": kind}

    # ---------------------------------------------------------------- the day

    def _day_logs(self, days: int) -> dict[str, dict[str, list[dict]]]:
        """date -> metric -> logs (newest first) for the last `days` days."""
        out: dict[str, dict[str, list[dict]]] = {}
        for r in self.store.get_logs(None, None, days + 1, limit=2000):
            d = self._local_day(r["logged_at"]).isoformat()
            out.setdefault(d, {}).setdefault(r["metric"], []).append(r)
        return out

    def day_values(self, day: date, logs: dict | None = None) -> dict:
        """The day's answers per row, the meal totals and which rows were
        filled in automatically (from meals, Strava or the coach)."""
        logs = (logs if logs is not None else self._day_logs((self.clock.today() - day).days + 1)).get(day.isoformat(), {})

        def tapped(key):
            rows = logs.get(METRIC[key]) or []
            return rows[0]["value"] if rows and rows[0]["value"] is not None else None

        protein = sum(r["value"] or 0 for r in logs.get("protein_g", []))
        kcal = sum(r["value"] or 0 for r in logs.get("kcal", []))
        assumed = self.assumed_meals(day, logs) if (protein or kcal) else []  # alone they'd always read "low"
        protein += sum(m["protein_g"] for m in assumed)
        kcal += sum(m["kcal"] for m in assumed)
        vals = {k: tapped(k) for k in ROWS}
        auto = set()
        t = self.targets(self.day_kind(day)) if (protein or kcal) else None
        if vals["p"] is None and protein and t:
            r = protein / t["protein_g"]
            vals["p"], auto = (3 if r >= 1 else 2 if r >= 0.85 else 1 if r >= 0.65 else 0), auto | {"p"}
        if vals["e"] is None and kcal and t and day < self.clock.today():  # today isn't over yet
            r = kcal / t["kcal"]
            vals["e"], auto = (0 if r < 0.85 else 1 if r <= 1.1 else 2 if r <= 1.3 else 3), auto | {"e"}
        if vals["t"] is None and (logs.get("workout") or self._coach_done(day)):
            vals["t"], auto = 1, auto | {"t"}
        return {"values": vals, "protein_g": round(protein), "kcal": round(kcal), "auto": auto,
                "assumed": [m["name"] for m in assumed]}

    def _coach_done(self, day: date) -> bool:
        c = self.coach
        return bool(c and c.profile() and any(s["status"] == "done" for s in c.sessions(day, day)))

    def _training_points(self, value: float, day: date, logs: dict) -> int:
        if value:
            return 20
        c = self.coach
        if c is not None and c.profile():
            planned = [s for s in c.sessions(day, day) if s["status"] != "skipped"]
            return 5 if planned else 20  # skipped a planned session / a planned rest day
        trained = sum(1 for i in range(1, 7)
                      if (logs.get((day - timedelta(days=i)).isoformat(), {}).get("trained") or [{}])[0].get("value")
                      or logs.get((day - timedelta(days=i)).isoformat(), {}).get("workout"))
        return 20 if trained >= 3 else 10

    def score(self, day: date | None = None, logs: dict | None = None) -> dict:
        """{pct, parts: row -> (points, max), values, ...}; pct None when nothing is answered."""
        day = day or self.clock.today()
        logs = logs if logs is not None else self._day_logs((self.clock.today() - day).days + 8)
        dv = self.day_values(day, logs)
        parts = {}
        for k, v in dv["values"].items():
            if v is None:
                continue
            if k == "p":
                pts = PROTEIN_POINTS[int(max(0, min(3, v)))]
            elif k == "e":
                pts = EATING[int(max(0, min(3, v)))][1]
            elif k == "t":
                pts = self._training_points(v, day, logs)
            elif k == "s":
                pts = 10 if v >= 7 else 6 if v >= 6 else 2
            else:
                pts = CLEAN[int(max(0, min(2, v)))][1]
            parts[k] = (pts, ROWS[k][1])
        got, out_of = sum(p for p, _ in parts.values()), sum(m for _, m in parts.values())
        return {**dv, "parts": parts, "pct": round(got / out_of * 100) if out_of else None}

    def week(self, days: int = 7) -> dict:
        """Average day % over the last `days` days that have answers, and the
        row that cost the most points."""
        today = self.clock.today()
        logs = self._day_logs(days + 8)
        scores = [self.score(today - timedelta(days=i), logs) for i in range(days)]
        scored = [s for s in scores if s["pct"] is not None]
        if not scored:
            return {"pct": None, "days": 0, "weakest": None}
        lost: dict[str, float] = {}
        for s in scored:
            for k, (p, m) in s["parts"].items():
                lost[k] = lost.get(k, 0) + (m - p)
        weakest = max(lost, key=lost.get) if lost and max(lost.values()) > 0 else None
        return {"pct": round(sum(s["pct"] for s in scored) / len(scored)), "days": len(scored), "weakest": weakest}

    def set(self, key: str, value: float) -> None:
        if key not in ROWS:
            raise ValueError(f"unknown row {key}")
        self.store.set_today_log(self._area(key), METRIC[key], float(value),
                                 "hours" if key == "s" else None)

    def log_weight(self, kg: float) -> None:
        if not 30 <= kg <= 300:
            raise ValueError("that doesn't look like a weight in kg")
        self.store.set_today_log(self._area("weight"), "weight", round(kg, 2), "kg")

    def log_waist(self, cm: float) -> None:
        if not 40 <= cm <= 200:
            raise ValueError("that doesn't look like a waist in cm")
        self.store.set_today_log(self._area("waist"), "waist_cm", round(cm, 1), "cm")

    def log_meal(self, description: str, protein_g: float, kcal: float, carbs_g: float | None = None,
                 fat_g: float | None = None, slot: str | None = None) -> str:
        if not 0 <= protein_g <= 400 or not 0 <= kcal <= 6000:
            raise ValueError("protein 0-400 g and kcal 0-6000 per meal")
        note = (description or "meal").strip()[:200]
        if slot in SLOTS:
            note = f"[{slot}] {note}"
        extra = ", ".join(f"{n} {v:g} g" for n, v in (("carbs", carbs_g), ("fat", fat_g)) if v is not None)
        if extra:
            note += f" ({extra})"
        area = self._area("meal")
        self.store.add_log(area, "protein_g", round(protein_g), "g", note)
        self.store.add_log(area, "kcal", round(kcal), "kcal", note)
        dv = self.day_values(self.clock.today())
        t = self.targets()
        usual = f" (plus your usual {', '.join(dv['assumed'])})" if dv["assumed"] else ""
        if not t:
            return (f"Logged ~{protein_g:.0f} g protein, ~{kcal:.0f} kcal. Today: {dv['protein_g']} g, "
                    f"{dv['kcal']:,} kcal{usual}.")
        return (f"Logged ~{protein_g:.0f} g protein, ~{kcal:.0f} kcal. Today {dv['protein_g']}/{t['protein_g']} g "
                f"protein, {dv['kcal']:,}/{t['kcal']:,} kcal{usual}.")

    # ---------------------------------------------------------------- words

    def typology(self, s: dict | None = None) -> list[str]:
        s = s or (self.scans() or [None])[-1]
        if not s:
            return []
        out = []
        if s.get("smm_kg") and s["smm_kg"] / s["weight_kg"] >= 0.45:
            out.append(f"Muscular base: {s['smm_kg']:g} kg of skeletal muscle ({s['smm_kg'] / s['weight_kg']:.0%} of "
                       "body weight). Keeping it is the priority: lift heavy 3+ times a week, protein every day, a "
                       "moderate deficit rather than a crash.")
        trunk, limbs = s.get("trunk_fat_pct"), s.get("limb_fat_pct")
        if trunk and limbs and trunk >= 150 and trunk >= 1.4 * limbs:
            out.append(f"Stores fat centrally (trunk {trunk:g}% of normal, limbs ~{limbs:g}%): the waist and face "
                       "lean out last, so trust the waist tape over the mirror. Alcohol and short sleep feed central "
                       "fat, and salt and alcohol puff the face up overnight.")
        elif trunk and trunk >= 150:
            out.append(f"Trunk fat {trunk:g}% of normal: the waist is the number to watch.")
        if s.get("visceral") and s["visceral"] >= 5:
            out.append(f"Visceral fat level {s['visceral']:g}: easy zone-2 cardio and intervals both bring it down.")
        return out

    def summary(self, day: date | None = None) -> str:
        """The score line that goes under the evening check-in."""
        p = self.progress()
        if p is None:
            return ""
        sc, ph = self.score(day), self.physique()
        line = f"🎯 Physique {bar(ph['pct'])} {ph['pct']}%" + (f" · today {sc['pct']}%" if sc["pct"] is not None else "")
        t = self.targets()
        if (sc["protein_g"] or sc["kcal"]) and t:
            usual = " (incl. usual " + ", ".join(sc["assumed"]) + ")" if sc["assumed"] else ""
            line += (f"\nMeals: {sc['protein_g']}/{t['protein_g']} g protein · {sc['kcal']:,}/{t['kcal']:,} kcal"
                     + usual)
        return line

    def morning(self) -> str:
        p, t = self.progress(), self.targets()
        if p is None or t is None:
            return ""
        today = self.store.today_value(self._area("weight"), "weight")
        kind = {"rest": "rest day", "train": "training day", "hard": "hard day"}[t["kind"]]
        ph = self.physique()
        head = f" · ⚖ {today:g} kg" if today else ""
        return (f"🎯 Physique {bar(ph['pct'])} {ph['pct']}%{head}\n{kind.capitalize()}: {t['kcal']:,} kcal, "
                f"{t['protein_g']} g protein")

    def status(self) -> str:
        p = self.progress()
        if p is None:
            return ("No body scan yet. Send a body composition scan (InBody, DEXA, smart scale) as a photo or "
                    "PDF, or give its numbers, and body_scan_add records it.")
        a, start = p["scan"], p["start"]
        ph = self.physique()
        lines = [f"Physique {bar(ph['pct'])} {ph['pct']}% (lean 50%, strength 30%, engine 20%, over the parts "
                 "with data):"]
        st, en = ph["strength"], ph["engine"]
        lines.append(f"- Lean {bar(p['pct'])} {p['pct']}%: body fat toward the target (below).")
        lines.append(f"- Strength {bar(st['pct'])} {st['pct']}%: chest and arm lifts {st['gain']:+g}% on estimated "
                     f"1-rep max across {st['lifts']} lifts, aiming for +{STRENGTH_GAIN:.0%}." if st else
                     "- Strength: no data yet; it starts once he logs his chest and arm lifts in 🏋 Train.")
        lines.append(f"- Engine {bar(en['pct'])} {en['pct']}%: longest run in 3 weeks {en['longest']} min, aiming "
                     f"for {en['target']} min." if en else
                     "- Engine: no runs logged in the last 3 weeks (Strava, or ticking runs off in 🏋 Train).")
        lines.append(f"Lean goal: {p['pct']}% of the way. Target {p['target_bf']:g}% body fat, about "
                     f"{p['target_weight']:g} kg if he keeps his {a['ffm_kg']:g} kg of lean mass "
                     f"({start['fat_kg']:g} kg of fat at the start, {p['target_fat']:g} kg at the goal).")
        lines.append(f"Now: about {p['bf']:g}% body fat, {p['fat_kg']:g} kg of fat, {p['remaining']:g} kg to go"
                     + (f" (from {', '.join(p['sources'])} since the scan)." if p["sources"]
                        else " (no weigh-ins since the scan, so this is the scan itself)."))
        lines.append(f"Last scan {_fmt_date(a['date'])}{' (' + a['source'] + ')' if a.get('source') else ''}: "
                     f"{a['weight_kg']:g} kg, {a['body_fat_pct']:g}% body fat"
                     + (f", muscle {a['smm_kg']:g} kg" if a.get("smm_kg") else "")
                     + (f", waist {a['waist_cm']:g} cm" if a.get("waist_cm") else "") + ".")
        rate = self.fat_rate()
        if p["remaining"] <= 0:
            lines.append("Goal reached: hold it (maintenance calories), or set a new target with lean_goal.")
        elif rate and rate > 0.05:
            eta = self.clock.today() + timedelta(weeks=p["remaining"] / rate)
            lines.append(f"Pace: losing about {rate:g} kg of fat a week (weigh-in trend), so the goal around "
                         f"{eta.strftime('%-d %b %Y')}.")
        elif rate is not None:
            lines.append(f"Pace: weight is flat or rising ({-rate:+g} kg fat/week): tighten eating before anything else.")
        else:
            weeks = math.ceil(p["remaining"] / PLANNED_FAT_KG_WEEK)
            lines.append(f"Pace: not enough weigh-ins for a trend yet; at the planned {PLANNED_FAT_KG_WEEK:g} kg of "
                         f"fat a week, about {weeks} weeks.")
        sc, wk = self.score(), self.week()
        if sc["pct"] is not None:
            parts = ", ".join(f"{ROWS[k][0].lower()} {pts}/{m}" for k, (pts, m) in sc["parts"].items())
            lines.append(f"Today {sc['pct']}% ({parts}).")
        if wk["pct"] is not None:
            lines.append(f"Last 7 days {wk['pct']}% over {wk['days']} day{'s' if wk['days'] != 1 else ''} logged"
                         + (f"; the most points lost on {ROWS[wk['weakest']][0].lower()}." if wk["weakest"] else "."))
        meals = self.usual_meals()
        if meals:
            lines.append("Usual meals: " + "; ".join(
                f"{m['name']} ({m['slot']}, {m['days']}{', counted automatically' if m.get('assume') else ''}: "
                f"~{m['protein_g']} g protein, ~{m['kcal']} kcal)" for m in meals) + ".")
            low = [m for m in meals if m.get("assume") and m["slot"] == "breakfast" and m["protein_g"] < 25]
            if low:
                lines.append(f"Easiest protein win: his usual breakfast gives ~{low[0]['protein_g']} g. Something "
                             "ready-made with it (a high-protein yoghurt or protein milk, 20-30 g) costs no extra time.")
        rest, train, hard = (self.targets(k) for k in ("rest", "train", "hard"))
        lines.append(f"Targets: rest day {rest['kcal']:,} kcal, training day {train['kcal']:,}, hard day "
                     f"{hard['kcal']:,}; protein {rest['protein_g']} g every day (from the scan's BMR "
                     f"{a['bmr']:g} kcal and lean mass).")
        lines += self.typology(a)
        due = date.fromisoformat(a["date"]) + timedelta(weeks=RESCAN_WEEKS)
        lines.append(f"Next scan due {due.strftime('%-d %b %Y')}" + (" (overdue)" if due < self.clock.today() else "")
                     + ": same machine, same time of day, before eating.")
        return "\n".join(lines)


# ---------------------------------------------------------------- Telegram

def _btn(text: str, data: str) -> dict:
    return {"text": text, "callback_data": data}


def _tick(label: str, on: bool) -> str:
    return f"✓{label}" if on else label


def day_keyboard(lean: Lean) -> dict:
    """The evening rows; today's answers (tapped or automatic) are ticked."""
    dv = lean.day_values(lean.clock.today())
    v = dv["values"]
    t = lean.targets() or {"protein_g": 150}
    pt = t["protein_g"]
    lo, mid = _r5(pt * 0.65), _r5(pt * 0.85)
    protein = [f"<{lo}", f"{lo}-{mid}", f"{mid}-{pt}", f"{pt}+ g"]
    rows = [
        [_btn(("🥩 " if i == 0 else "") + _tick(lab, v["p"] == i), f"ln:p:{i}") for i, lab in enumerate(protein)],
        [_btn(("🍽 " if i == 0 else "") + _tick(lab, v["e"] == i), f"ln:e:{i}") for i, (lab, _) in enumerate(EATING)],
        [_btn("🏃 " + _tick("Trained", v["t"] == 1), "ln:t:1"), _btn(_tick("Rest day", v["t"] == 0), "ln:t:0")],
        [_btn(("😴 " if i == 0 else "") + _tick(f"{h}h", v["s"] is not None and float(v["s"]) == h), f"ln:s:{h}")
         for i, h in enumerate(SLEEP_CHOICES)],
        [_btn(("💧 " if i == 2 else "") + _tick(lab, v["c"] == i), f"ln:c:{i}") for i, (lab, _) in reversed(list(enumerate(CLEAN)))],
    ]
    return {"inline_keyboard": rows}


def _steps(center: float, step: float, below: int, above: int) -> list[float]:
    return [round(center + i * step, 1) for i in range(-below, above + 1)]


def morning_keyboard(lean: Lean, waist: bool = False) -> dict:
    """This morning's weight in one tap: buttons around the last weigh-in;
    with waist, a row for the waist (Sundays)."""
    rows = []
    wl = lean.store.get_logs(None, "weight", 60, limit=1)
    last = wl[0]["value"] if wl and wl[0]["value"] else (lean.scans() or [{}])[-1].get("weight_kg")
    today = lean.store.today_value(lean._area("weight"), "weight")
    if last:
        center = round(last * 5) / 5  # nearest 0.2
        vals = _steps(center, 0.2, 5, 4)
        mark = (lambda x: today is not None and abs(x - today) < 0.05)
        rows.append([_btn(("⚖ " if i == 0 else "") + _tick(f"{x:.1f}", mark(x)), f"ln:w:{x:.1f}") for i, x in enumerate(vals[:5])])
        rows.append([_btn(_tick(f"{x:.1f}", mark(x)), f"ln:w:{x:.1f}") for x in vals[5:]])
    if waist:
        xl = lean.store.get_logs(None, "waist_cm", 120, limit=1)
        lw = xl[0]["value"] if xl and xl[0]["value"] else (lean.scans() or [{}])[-1].get("waist_cm")
        tw = lean.store.today_value(lean._area("waist"), "waist_cm")
        if lw:
            c = round(lw * 2) / 2
            rows.append([_btn(("📏 " if i == 0 else "") + _tick(f"{x:g}", tw is not None and abs(x - tw) < 0.05),
                              f"ln:x:{x:g}") for i, x in enumerate(_steps(c, 0.5, 3, 1))])
    other = [_btn("✏️ Weight" if last else "⚖ Weigh in", "ln:wo:0")]
    if waist:
        other.append(_btn("✏️ Waist", "ln:xo:0"))
    rows.append(other)
    return {"inline_keyboard": rows}


def tap_label(key: str, value: float) -> str:
    if key == "p":
        return f"🥩 Protein {['low', 'some', 'close', 'hit'][int(value)]}"
    if key == "e":
        return f"🍽 {EATING[int(value)][0]}"
    if key == "t":
        return "🏃 Trained" if value else "🛋 Rest day"
    if key == "s":
        return f"😴 Sleep {value:g}h"
    if key == "c":
        return f"💧 {CLEAN[int(value)][0]}"
    if key == "w":
        return f"⚖ {value:g} kg"
    return f"📏 Waist {value:g} cm"


# ---------------------------------------------------------------- tools

def build_lean_tools(lean: Lean | None) -> list[Tool]:
    if lean is None:
        return []

    def status(**_):
        return lean.status()

    def meal(description="", protein_g=None, kcal=None, carbs_g=None, fat_g=None, slot=None, usual=None, **_):
        if usual:
            m = next((m for m in lean.usual_meals() if m["name"].lower() == str(usual).strip().lower()), None)
            if m is None:
                names = ", ".join(m["name"] for m in lean.usual_meals()) or "none saved"
                return f"No usual meal called '{usual}' (saved: {names})."
            return lean.log_meal(m["name"], m["protein_g"], m["kcal"], slot=slot or m["slot"])
        if protein_g is None or kcal is None:
            return "Give protein_g and kcal (your estimate), or the name of a usual meal."
        return lean.log_meal(str(description or ""), float(protein_g), float(kcal),
                             None if carbs_g is None else float(carbs_g), None if fat_g is None else float(fat_g),
                             slot=slot)

    def usual(name="", protein_g=None, kcal=None, slot="snack", days="daily", assume=False, forget=False, **_):
        if forget:
            return f"Forgot '{name}'." if lean.forget_usual(name) else f"No usual meal called '{name}'."
        m = lean.save_usual(name, float(protein_g or 0), float(kcal or 0), slot, days, bool(assume))
        return (f"Saved usual {m['slot']}: {m['name']} (~{m['protein_g']} g protein, ~{m['kcal']} kcal, {m['days']}"
                + (", counted automatically on those days" if m["assume"] else "") + ").")

    def scan(date="", source="", **fields):
        fields = {k: fields.get(k) for k in SCAN_FIELDS}
        s = lean.add_scan(date, source or "", **fields)
        p = lean.progress()
        return (f"Recorded the {s['date']} scan: {s['weight_kg']:g} kg, {s['body_fat_pct']:g}% body fat, "
                f"lean mass {s['ffm_kg']:g} kg, BMR {s['bmr']:g}. Lean goal now {p['pct']}%.")

    def goal(target_body_fat_pct=None, **_):
        g = lean.set_goal(float(target_body_fat_pct))
        p = lean.progress()
        return (f"Target set to {g['target_bf']:g}% body fat" + (f" (about {p['target_weight']:g} kg); lean goal "
                                                                  f"{p['pct']}%." if p else "."))

    num = {"type": "number"}
    return [
        Tool(name="lean_status",
             description=("His physique progress: the Physique bar (lean, strength, engine), % of the way to his "
                          "target body fat (from his body scans, weigh-ins and waist), the pace and expected date, "
                          "today's and this week's score for eating and training, his calorie and protein targets, "
                          "his usual meals, his body type and when to rescan. Use for any question about getting "
                          "leaner, losing fat or face fat, his body composition, his physique or how he's tracking."),
             parameters={"type": "object", "properties": {}}, func=status, timeout=20),
        Tool(name="meal_log",
             description=("Log food he ate, with your best estimate of its protein and calories (from his words, a "
                          "voice note or a photo of the meal). Estimate realistic portions; don't ask unless the "
                          "amount is impossible to guess. Returns today's running totals against his targets."),
             parameters={"type": "object", "properties": {
                 "description": {"type": "string", "description": "what he ate, short (e.g. '200 g chicken, rice, salad')"},
                 "protein_g": num, "kcal": num, "carbs_g": num, "fat_g": num,
                 "slot": {"type": "string", "enum": list(SLOTS),
                          "description": "which meal; logging his breakfast replaces the usual one for today"},
                 "usual": {"type": "string", "description": "name of a saved usual meal, instead of the numbers"}},
                 "required": []},
             func=meal, timeout=20),
        Tool(name="usual_meal",
             description=("Save a meal he has regularly (his routine), so he never has to log it: name, protein "
                          "and calories (your estimate), slot, which days, and assume=true when he has it on those "
                          "days by default (then it's counted automatically unless he logs another meal for that "
                          "slot). forget=true removes one. Use when he describes what he usually eats."),
             parameters={"type": "object", "properties": {
                 "name": {"type": "string"}, "protein_g": num, "kcal": num,
                 "slot": {"type": "string", "enum": list(SLOTS)},
                 "days": {"type": "string", "enum": list(DAYSETS)},
                 "assume": {"type": "boolean"}, "forget": {"type": "boolean"}},
                 "required": ["name"]},
             func=usual, timeout=20),
        Tool(name="body_scan_add",
             description=("Record a body composition scan (InBody, DEXA, Evolt, smart scale) from a report he "
                          "sent or numbers he gave: date and every value it shows. It re-anchors the lean goal. "
                          "trunk_fat_pct and limb_fat_pct are segmental fat as % of normal (InBody's segmental fat "
                          "analysis; limbs = average of arms and legs)."),
             parameters={"type": "object", "properties": {
                 "date": {"type": "string", "description": "YYYY-MM-DD of the scan"},
                 "source": {"type": "string", "description": "machine, e.g. InBody570"},
                 **{k: num for k in SCAN_FIELDS}},
                 "required": ["date", "weight_kg"]},
             func=scan, timeout=20),
        Tool(name="lean_goal",
             description="Change his target body fat % for the lean goal (default 11%).",
             parameters={"type": "object", "properties": {"target_body_fat_pct": num},
                         "required": ["target_body_fat_pct"]},
             func=goal, timeout=20),
    ]
