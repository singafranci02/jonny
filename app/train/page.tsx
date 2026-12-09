"use client";

// The Train app: a Telegram Mini App (opened from 📝 Log in the app on the
// 🏋 Train card, or the chat's menu button). Type what you lifted, set by
// set; the Mac turns it into the same progression as the ✓/⤴/↓ buttons.
// Everything comes from and goes to the Mac (jarvis/src/life/trainapp.py).

import Script from "next/script";
import { useCallback, useEffect, useRef, useState } from "react";

type Logged = { kg: number | null; reps: number | null };
type Exercise = {
  key: string; name: string; sets: number; reps: number; lo: number; hi: number;
  kg: number | null; loadable: boolean; bodyweight: boolean; rir: number; deload: boolean;
  cue: string | null; logged: Logged[]; outcome: "hit" | "easy" | "missed" | null;
};
type Session = {
  id: number; day: string; date: string; kind: "lift" | "run"; status: string; title: string;
  readiness: string; readiness_why: string[]; note?: string; plan?: string; exercises?: Exercise[];
};
type Day = { id: number; day: string; weekday: string; kind: string; title: string; status: string };
type Lift = { key: string; name: string; kg: number | null; reps: number; last: string | null; trend: (number | null)[] };
type Body = {
  weight: { kg: number; when: string } | null;
  physique: { pct: number; parts: Record<string, number>; bf: number; target_bf: number } | null;
  targets: { kcal: number; protein_g: number } | null;
  kind: string | null;
};
type State = { ready: boolean; today?: string; week?: Day[]; session?: Session | null; lifts?: Lift[]; body?: Body; message?: string };

type TG = {
  initData: string;
  ready: () => void;
  expand: () => void;
  close: () => void;
  colorScheme: "light" | "dark";
  HapticFeedback?: { notificationOccurred: (t: "success" | "error" | "warning") => void; selectionChanged: () => void };
  MainButton: {
    setText: (t: string) => void; show: () => void; hide: () => void;
    onClick: (f: () => void) => void; offClick: (f: () => void) => void;
    showProgress: (leave?: boolean) => void; hideProgress: () => void;
  };
};

const MARK: Record<string, string> = { hit: "✓ hit", easy: "⤴ easy", missed: "↓ missed" };
const STATUS: Record<string, string> = { done: "✓", skipped: "⏭", planned: "" };

function tg(): TG | undefined {
  return (globalThis as unknown as { Telegram?: { WebApp?: TG } }).Telegram?.WebApp;
}

async function call(path: string, body?: unknown): Promise<State> {
  const res = await fetch(`/api/train/${path}`, {
    method: body === undefined ? "GET" : "POST",
    headers: { "content-type": "application/json", "x-telegram-init-data": tg()?.initData ?? "" },
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : `error ${res.status}`);
  return data as State;
}

export default function TrainPage() {
  const [state, setState] = useState<State | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [sdk, setSdk] = useState(false);
  const finishRef = useRef<() => void>(() => {});

  const load = useCallback(async (sid?: number) => {
    try {
      setState(await call(`state${sid ? `?sid=${sid}` : ""}`));
      setError(null);
    } catch (e) {
      setError((e as Error).message);
    }
  }, []);

  useEffect(() => {  // the SDK may already be there (cached), or arrive via <Script>
    if (tg()) setSdk(true);
  }, []);

  useEffect(() => {
    if (!sdk) return;
    const app = tg();
    if (!app) return;
    app.ready();
    app.expand();
    if (!app.initData) {
      setError("Open this from Telegram: 🏋 Train → 📝 Log in the app.");
      return;
    }
    const sid = Number(new URLSearchParams(window.location.search).get("sid")) || undefined;
    load(sid);  // ?sid= opens a given session
  }, [sdk, load]);

  const session = state?.session ?? null;
  const act = useCallback(async (path: string, body: unknown, done?: string) => {
    setBusy(true);
    try {
      const next = await call(path, body);
      setState(next);
      setNotice(next.message ?? done ?? null);
      tg()?.HapticFeedback?.notificationOccurred("success");
    } catch (e) {
      setNotice((e as Error).message);
      tg()?.HapticFeedback?.notificationOccurred("error");
    } finally {
      setBusy(false);
    }
  }, []);

  // Telegram's own big button at the bottom finishes the session
  useEffect(() => {
    const app = tg();
    if (!app) return;
    const mb = app.MainButton;
    const open = session && session.status === "planned";
    finishRef.current = () => {
      if (session) act("finish", { sid: session.id });
    };
    const handler = () => finishRef.current();
    if (open) {
      mb.setText(session.kind === "run" ? `✅ ${session.title} done` : `✅ Finish ${session.title.split(" · ")[0]}`);
      mb.show();
      mb.onClick(handler);
    } else {
      mb.hide();
    }
    return () => mb.offClick(handler);
  }, [session, act]);

  return (
    <div className="tr">
      <Script src="https://telegram.org/js/telegram-web-app.js" strategy="afterInteractive" onLoad={() => setSdk(true)} />
      <style>{CSS}</style>
      {error && <p className="msg">{error}</p>}
      {!error && !state && <p className="dim">Loading…</p>}
      {state && !state.ready && <p className="msg">No program yet: set one up in 🏋 Train first.</p>}
      {state?.ready && (
        <>
          <Header body={state.body!} />
          <Week week={state.week!} today={state.today!} current={session?.id} onPick={(id) => load(id)} />
          {notice && <p className="notice" onClick={() => setNotice(null)}>{notice}</p>}
          {session ? (
            <SessionCard s={session} busy={busy} act={act} />
          ) : (
            <p className="dim card">Nothing planned today. Pick a day above.</p>
          )}
          <Lifts lifts={state.lifts!} />
          <Weigh body={state.body!} busy={busy} act={act} />
        </>
      )}
    </div>
  );
}

function Header({ body }: { body: Body }) {
  const p = body.physique;
  return (
    <header>
      <h1>🏋 Train</h1>
      {p && (
        <div className="bar-wrap">
          <div className="bar-label">
            <span>Physique <b>{p.pct}%</b></span>
            <span className="dim">body fat ~{p.bf}% → {p.target_bf}%</span>
          </div>
          <div className="bar"><div style={{ width: `${Math.max(2, Math.min(100, p.pct))}%` }} /></div>
        </div>
      )}
      {body.targets && (
        <p className="dim small">
          Today ({body.kind === "rest" ? "rest day" : body.kind === "hard" ? "hard day" : "training day"}):{" "}
          {body.targets.protein_g} g protein · {body.targets.kcal.toLocaleString()} kcal
        </p>
      )}
    </header>
  );
}

function Week({ week, today, current, onPick }: { week: Day[]; today: string; current?: number; onPick: (id: number) => void }) {
  return (
    <div className="week">
      {week.map((d) => (
        <button key={d.id} className={`day ${d.id === current ? "on" : ""} ${d.day === today ? "today" : ""} ${d.status}`}
          onClick={() => onPick(d.id)}>
          <span className="wd">{d.weekday} {STATUS[d.status]}</span>
          <span className="t">{d.kind === "lift" ? d.title.split(" · ")[0] : d.title}</span>
        </button>
      ))}
    </div>
  );
}

function SessionCard({ s, busy, act }: { s: Session; busy: boolean; act: (p: string, b: unknown, done?: string) => void }) {
  const open = s.status === "planned";
  return (
    <section className="card">
      <div className="row">
        <h2>{s.title}</h2>
        <span className="dim small">{s.date}</span>
      </div>
      {s.status !== "planned" && <p className="badge">{s.status === "done" ? "✓ Done" : "⏭ Skipped"}</p>}
      {s.readiness !== "green" && open && (
        <p className="warn small">Readiness {s.readiness}: {s.readiness_why.join(", ")}. Take it a notch easier.</p>
      )}
      {s.note && <p className="dim small">{s.note}</p>}
      {s.kind === "run" && <p>{s.plan}</p>}
      {s.exercises?.map((x, i) => (
        <ExerciseRow key={`${s.id}-${x.key}`} n={i + 1} x={x} sid={s.id} open={open} busy={busy} act={act} />
      ))}
      {open && (
        <div className="row end">
          <button className="link" disabled={busy} onClick={() => act("skip", { sid: s.id }, "Skipped.")}>Skip this session</button>
        </div>
      )}
    </section>
  );
}

function ExerciseRow({ n, x, sid, open, busy, act }: {
  n: number; x: Exercise; sid: number; open: boolean; busy: boolean;
  act: (p: string, b: unknown, done?: string) => void;
}) {
  const sets = Math.max(x.sets, x.logged.length);
  const [kg, setKg] = useState<string>(x.logged[0]?.kg?.toString() ?? x.kg?.toString() ?? "");
  const [reps, setReps] = useState<string[]>(
    Array.from({ length: sets }, (_, i) => x.logged[i]?.reps?.toString() ?? ""));
  const target = x.loadable && x.kg != null ? `${x.sets} × ${x.reps} @ ${x.kg} kg` : `${x.sets} × ${x.reps}${x.bodyweight ? " (bodyweight)" : ""}`;

  const save = (r: string[] = reps) =>
    act("lift", {
      sid, key: x.key, kg: kg.trim() ? Number(kg) : null,
      reps: r.map((v) => (v.trim() === "" ? null : Number(v))),
    }, `${x.name} saved`);

  return (
    <div className={`ex ${x.outcome ?? ""}`}>
      <div className="row">
        <span className="name">{n}. {x.name}</span>
        {x.outcome && <span className={`out ${x.outcome}`}>{MARK[x.outcome]}</span>}
      </div>
      <div className="dim small">
        Target {target} · range {x.lo}–{x.hi} · {x.deload ? "deload: easy, lighter" : `${x.rir} in reserve`}
        {x.cue ? ` · ${x.cue}` : ""}
      </div>
      {open && (
        <>
          <div className="inputs">
            {x.loadable && (
              <label className="kg">
                <input inputMode="decimal" value={kg} placeholder={x.bodyweight ? "+0" : "?"}
                  onChange={(e) => setKg(e.target.value)} />
                <span>kg</span>
              </label>
            )}
            {reps.map((r, i) => (
              <input key={i} className="rep" inputMode="numeric" value={r} placeholder={String(x.reps)}
                aria-label={`Set ${i + 1} reps`}
                onChange={(e) => setReps(reps.map((v, j) => (j === i ? e.target.value : v)))} />
            ))}
            <span className="grow" />
            <button className="ghost" disabled={busy}
              onClick={() => { const all = reps.map(() => String(x.reps)); setReps(all); save(all); }}>
              All {x.reps} ✓
            </button>
            <button className="primary" disabled={busy || reps.every((v) => !v.trim())} onClick={() => save()}>Save</button>
          </div>
        </>
      )}
      {!open && x.logged.length > 0 && (
        <div className="dim small">{x.logged.map((l) => `${l.kg ? `${l.kg}×` : ""}${l.reps}`).join(" · ")}</div>
      )}
    </div>
  );
}

function Lifts({ lifts }: { lifts: Lift[] }) {
  if (!lifts.length) return null;
  return (
    <section className="card">
      <h2>Your lifts</h2>
      <table>
        <tbody>
          {lifts.map((l) => (
            <tr key={l.key}>
              <td>{l.name}</td>
              <td className="num">{l.kg != null ? `${l.kg} kg × ${l.reps}` : `× ${l.reps}`}</td>
              <td className="num dim small">{l.last ? l.last.slice(5).split("-").reverse().join("/") : ""}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

function Weigh({ body, busy, act }: { body: Body; busy: boolean; act: (p: string, b: unknown, done?: string) => void }) {
  const [kg, setKg] = useState("");
  return (
    <section className="card">
      <div className="row">
        <h2>Weigh-in</h2>
        {body.weight && <span className="dim small">last {body.weight.kg} kg</span>}
      </div>
      <div className="inputs">
        <label className="kg"><input inputMode="decimal" value={kg} placeholder={body.weight?.kg?.toString() ?? "kg"}
          onChange={(e) => setKg(e.target.value)} /><span>kg</span></label>
        <button className="primary" disabled={busy || !kg.trim()}
          onClick={() => { act("weight", { kg: Number(kg) }, `Weight ${kg} kg logged`); setKg(""); }}>Log</button>
      </div>
    </section>
  );
}

const CSS = `
.tr { --bg: var(--tg-theme-bg-color, #0f1115); --fg: var(--tg-theme-text-color, #eef0f4);
  --hint: var(--tg-theme-hint-color, #8b90a0); --card: var(--tg-theme-secondary-bg-color, #181b22);
  --accent: var(--tg-theme-button-color, #3b82f6); --accent-fg: var(--tg-theme-button-text-color, #fff);
  --link: var(--tg-theme-link-color, #5b9cff);
  min-height: 100vh; background: var(--bg); color: var(--fg); padding: 14px 14px 90px;
  font: 15px/1.4 -apple-system, "SF Pro Text", Roboto, sans-serif; max-width: 640px; margin: 0 auto; }
.tr h1 { font-size: 22px; margin-bottom: 8px; letter-spacing: normal; text-transform: none; color: var(--fg); font-weight: 700; }
.tr h2 { font-size: 17px; }
.tr .dim { color: var(--hint); }
.tr .small { font-size: 13px; }
.tr .msg { background: var(--card); padding: 14px; border-radius: 12px; margin-top: 20px; }
.tr .notice { background: var(--card); border-left: 3px solid var(--accent); padding: 10px 12px; border-radius: 8px; margin: 10px 0; font-size: 14px; }
.tr .warn { color: #e8a33d; margin: 4px 0; }
.tr .bar-wrap { margin: 4px 0 6px; }
.tr .bar-label { display: flex; justify-content: space-between; font-size: 14px; margin-bottom: 4px; }
.tr .bar { height: 8px; background: var(--card); border-radius: 99px; overflow: hidden; }
.tr .bar > div { height: 100%; background: var(--accent); border-radius: 99px; }
.tr .week { display: grid; grid-template-columns: repeat(auto-fill, minmax(84px, 1fr)); gap: 6px; margin: 12px 0; }
.tr .day { background: var(--card); color: var(--fg); border: 1.5px solid transparent; border-radius: 10px;
  padding: 7px 8px; text-align: left; font: inherit; cursor: pointer; }
.tr .day .wd { display: block; font-size: 12px; color: var(--hint); }
.tr .day .t { display: block; font-size: 13px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.tr .day.today .wd { color: var(--accent); font-weight: 700; }
.tr .day.on { border-color: var(--accent); }
.tr .day.done, .tr .day.skipped { opacity: 0.6; }
.tr .card { background: var(--card); border-radius: 14px; padding: 14px; margin: 12px 0; }
.tr .row { display: flex; justify-content: space-between; align-items: center; gap: 8px; border: 0; padding: 0; margin: 0; }
.tr h2, .tr .row, .tr section { border-bottom: 0; }
.tr .grow { flex: 1; }
.tr .row.end { justify-content: flex-end; margin-top: 8px; }
.tr .badge { display: inline-block; margin: 6px 0; font-size: 13px; color: var(--hint); }
.tr .ex { border-top: 1px solid rgba(127,127,127,0.18); padding: 12px 0 4px; margin-top: 10px; }
.tr .ex .name { font-weight: 600; }
.tr .out { font-size: 12px; font-weight: 700; padding: 2px 8px; border-radius: 99px; background: var(--bg); }
.tr .out.hit, .tr .out.easy { color: #34c27a; }
.tr .out.missed { color: #e86060; }
.tr .inputs { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 8px; align-items: center; }
.tr input { font: inherit; font-size: 17px; color: var(--fg); background: var(--bg); border: 1px solid rgba(127,127,127,0.35);
  border-radius: 9px; padding: 8px 6px; text-align: center; -webkit-appearance: none; }
.tr input.rep { width: 52px; }
.tr label.kg { display: inline-flex; align-items: center; gap: 4px; margin-right: 6px; }
.tr label.kg input { width: 72px; }
.tr label.kg span { color: var(--hint); font-size: 13px; }
.tr button.primary { background: var(--accent); color: var(--accent-fg); border: 0; border-radius: 9px; padding: 9px 16px; font: inherit; font-weight: 600; }
.tr button.ghost { background: transparent; color: var(--link); border: 1px solid rgba(127,127,127,0.35); border-radius: 9px; padding: 8px 12px; font: inherit; }
.tr button.link { background: none; border: 0; color: var(--hint); font: inherit; font-size: 13px; text-decoration: underline; }
.tr button:disabled { opacity: 0.5; }
.tr table { width: 100%; border-collapse: collapse; margin-top: 6px; font-size: 14px; }
.tr td { padding: 6px 0; border-bottom: 1px solid rgba(127,127,127,0.15); }
.tr td.num { text-align: right; white-space: nowrap; padding-left: 8px; }
`;
