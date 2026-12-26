"use client";

// Jarvis Japanese, step 1: the audio check. It is a Telegram Mini App
// (🇯🇵 Japanese or /jp), and the same page opens in Safari from the /jp message.
//
// The translator needs the iPhone's own mic listening to the other person
// while the English plays in the AirPods. iPhone web views often switch to
// the AirPods mic instead, which also drops the AirPods into mono "call"
// sound. This page checks that on his phone:
//   1. the test sound before the mic is on (beeps left, then right: stereo);
//   2. the mic is on: a quiet room, rubbing the phone's bottom edge (its mic),
//      tapping an AirPod, so the louder one shows which mic is listening;
//   3. the test sound again with the mic on, plus the phone's own voice
//      (the translator will speak with it);
//   4. if it fails, the same again with the iPhone mic chosen by name.
// The results go to the Mac (jarvis/src/life/jpapp.py), which posts a summary
// in Telegram. No audio is recorded or sent anywhere, only levels.

import Script from "next/script";
import { useCallback, useEffect, useRef, useState } from "react";
import s from "./check.module.css";

type Heard = "airpods_ok" | "airpods_worse" | "speaker" | "none";
type Mic = "phone" | "airpods" | "unclear";
type Variant = {
  name: "default" | "iphone-mic"; label: string; sample_rate: number | null;
  floor_db: number | null; rub_db: number | null; tap_db: number | null; hf: number | null;
  mic: Mic; play: Heard | ""; voice: Heard | "";
};
type Step = "intro" | "before" | "mic" | "after" | "voice" | "force" | "done";
type TG = {
  initData: string; version?: string; platform?: string;
  ready: () => void; expand: () => void; disableVerticalSwipes?: () => void;
  HapticFeedback?: { notificationOccurred: (t: "success" | "error" | "warning") => void };
};

const BT = /airpods|bluetooth|headset|beats|buds|hands-free|hfp/i;
const BUILTIN = /iphone|built-in|builtin|internal|ipad/i;

function tg(): TG | undefined {
  return (globalThis as unknown as { Telegram?: { WebApp?: TG } }).Telegram?.WebApp;
}

function linkToken(): string {
  return new URLSearchParams(window.location.search).get("t") ?? "";
}

function env(): string {
  if (tg()?.initData) return "telegram";
  const standalone = (navigator as unknown as { standalone?: boolean }).standalone
    || window.matchMedia?.("(display-mode: standalone)").matches;
  return standalone ? "home-screen" : "safari";
}

async function api(path: string, body?: unknown) {
  const res = await fetch(`/api/jp/${path}`, {
    method: body === undefined ? "GET" : "POST",
    headers: {
      "content-type": "application/json",
      "x-telegram-init-data": tg()?.initData ?? "",
      "x-jp-token": linkToken(),
    },
    body: body === undefined ? undefined : JSON.stringify(body),
    cache: "no-store",
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : `error ${res.status}`);
  return data;
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

function guess(floor: number, rub: number, tap: number): Mic {
  if (rub - floor >= 12 && rub >= tap + 6) return "phone";
  if (tap - floor >= 12 && tap >= rub + 6) return "airpods";
  return "unclear";
}

const MIC_TEXT: Record<Mic, string> = {
  phone: "The iPhone's own mic is listening ✓",
  airpods: "The AirPods mic is listening ✗",
  unclear: "Not clear which mic is listening",
};

export default function AudioCheck() {
  const [sdk, setSdk] = useState(false);
  const [step, setStep] = useState<Step>("intro");
  const [linked, setLinked] = useState<string>("checking…");
  const [before, setBefore] = useState<Heard | "">("");
  const [variants, setVariants] = useState<Variant[]>([]);
  const [cur, setCur] = useState<Variant | null>(null);
  const [inputs, setInputs] = useState<MediaDeviceInfo[]>([]);
  const [level, setLevel] = useState(-100);
  const [task, setTask] = useState<string>("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<{ summary: string; pass: boolean } | null>(null);

  const ctxRef = useRef<AudioContext | null>(null);
  const streamRef = useRef<MediaStream | null>(null);
  const analyserRef = useRef<AnalyserNode | null>(null);
  const rafRef = useRef<number>(0);
  const win = useRef({ on: false, sum: 0, n: 0, max: -120, hf: 0, gate: -60 });

  // Telegram: full height, no swipe-to-close while he's rubbing the phone
  useEffect(() => {
    if (tg()) setSdk(true);
  }, []);
  useEffect(() => {
    const t = tg();
    if (!sdk || !t) return;
    t.ready();
    t.expand();
    t.disableVerticalSwipes?.();
  }, [sdk]);

  useEffect(() => {  // once the Telegram SDK is in (it carries the signature), or after 2.5 s without it
    const go = () => api("ping").then(() => setLinked("connected to Jarvis ✓"))
      .catch((e: Error) => setLinked(`not connected: ${e.message}`));
    if (sdk) { void go(); return; }
    const t = setTimeout(go, 2500);
    return () => clearTimeout(t);
  }, [sdk]);

  useEffect(() => () => {
    cancelAnimationFrame(rafRef.current);
    streamRef.current?.getTracks().forEach((tr) => tr.stop());
    ctxRef.current?.close().catch(() => {});
  }, []);

  const ctx = useCallback(async () => {
    if (!ctxRef.current) {
      const AC = window.AudioContext
        || (window as unknown as { webkitAudioContext: typeof AudioContext }).webkitAudioContext;
      ctxRef.current = new AC();
    }
    if (ctxRef.current.state !== "running") await ctxRef.current.resume().catch(() => {});
    return ctxRef.current;
  }, []);

  // the test sound: a spoken line, then a beep on the left and one on the right
  const playTest = useCallback(async () => {
    setBusy(true);
    try {
      const clip = new Audio("/jp/check-voice.m4a");
      const started = clip.play();  // straight from the tap: iOS plays media only inside the gesture
      const c = await ctx();
      await started;
      await new Promise<void>((r) => { clip.onended = () => r(); setTimeout(r, 6000); });
      for (const [pan, hz] of [[-1, 660], [1, 880]] as const) {
        const osc = c.createOscillator();
        const gain = c.createGain();
        const panner = c.createStereoPanner();
        osc.frequency.value = hz;
        panner.pan.value = pan;
        gain.gain.setValueAtTime(0, c.currentTime);
        gain.gain.linearRampToValueAtTime(0.25, c.currentTime + 0.03);
        gain.gain.setValueAtTime(0.25, c.currentTime + 0.45);
        gain.gain.linearRampToValueAtTime(0, c.currentTime + 0.5);
        osc.connect(gain).connect(panner).connect(c.destination);
        osc.start();
        osc.stop(c.currentTime + 0.52);
        await sleep(800);
      }
    } catch (e) {
      setError(`The sound didn't play: ${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  }, [ctx]);

  const speak = useCallback(async () => {
    if (!("speechSynthesis" in window)) {
      setError("This browser has no speech voice (speechSynthesis).");
      return;
    }
    setBusy(true);
    const u = new SpeechSynthesisUtterance("Hello. This is the phone's own voice, the one the translations will use.");
    const voices = speechSynthesis.getVoices();
    const en = voices.filter((v) => v.lang.startsWith("en"));
    u.voice = en.find((v) => /premium|enhanced/i.test(v.name)) ?? en.find((v) => v.default) ?? en[0] ?? null;
    u.lang = u.voice?.lang ?? "en-AU";
    await new Promise<void>((r) => {
      u.onend = () => r();
      u.onerror = () => r();
      speechSynthesis.speak(u);
      setTimeout(r, 9000);
    });
    setBusy(false);
  }, []);

  // live level, and the measuring window (loudest moment, and how much is above 7.5 kHz)
  const meter = useCallback(() => {
    const a = analyserRef.current;
    if (!a) return;
    const buf = new Float32Array(a.fftSize);
    const freq = new Float32Array(a.frequencyBinCount);
    const hzPerBin = (ctxRef.current?.sampleRate ?? 48000) / a.fftSize;
    let frame = 0;
    const loop = () => {
      a.getFloatTimeDomainData(buf);
      let sum = 0;
      for (let i = 0; i < buf.length; i++) sum += buf[i] * buf[i];
      const db = 20 * Math.log10(Math.sqrt(sum / buf.length) + 1e-9);
      const w = win.current;
      if (w.on) {
        w.sum += db; w.n += 1; w.max = Math.max(w.max, db);
        if (db > w.gate) {
          a.getFloatFrequencyData(freq);
          let hi = 0, all = 0;
          for (let i = 1; i < freq.length; i++) {
            const hz = i * hzPerBin;
            if (hz < 100) continue;
            const p = Math.pow(10, freq[i] / 10);
            all += p;
            if (hz >= 7500) hi += p;
          }
          if (all > 0) w.hf = Math.max(w.hf, hi / all);
        }
      }
      if (++frame % 3 === 0) setLevel(db);
      rafRef.current = requestAnimationFrame(loop);
    };
    loop();
  }, []);

  const measure = useCallback(async (label: string, ms: number, gate: number) => {
    setTask(label);
    win.current = { on: true, sum: 0, n: 0, max: -120, hf: 0, gate };
    await sleep(ms);
    win.current.on = false;
    setTask("");
    const w = win.current;
    return { mean: w.n ? w.sum / w.n : -120, max: w.max, hf: w.hf };
  }, []);

  const startMic = useCallback(async (name: Variant["name"], deviceId?: string) => {
    setBusy(true);
    setError(null);
    try {
      const c = await ctx();
      cancelAnimationFrame(rafRef.current);
      streamRef.current?.getTracks().forEach((tr) => tr.stop());
      const audio: MediaTrackConstraints = { echoCancellation: false, noiseSuppression: false, autoGainControl: false };
      if (deviceId) audio.deviceId = { exact: deviceId };
      const stream = await navigator.mediaDevices.getUserMedia({ audio });
      streamRef.current = stream;
      await c.resume().catch(() => {});
      const src = c.createMediaStreamSource(stream);
      const an = c.createAnalyser();
      an.fftSize = 2048;
      an.smoothingTimeConstant = 0;
      src.connect(an);  // never to the speakers
      analyserRef.current = an;
      meter();
      const track = stream.getAudioTracks()[0];
      const set = track?.getSettings?.() ?? {};
      const devices = (await navigator.mediaDevices.enumerateDevices()).filter((d) => d.kind === "audioinput");
      setInputs(devices);
      const label = track?.label || devices.find((d) => d.deviceId === set.deviceId)?.label || "";
      setCur({ name, label, sample_rate: (set as { sampleRate?: number }).sampleRate ?? null,
               floor_db: null, rub_db: null, tap_db: null, hf: null, mic: "unclear", play: "", voice: "" });
      setStep("mic");
    } catch (e) {
      setError(`The mic didn't start: ${(e as Error).message}. Allow the microphone and try again.`);
    } finally {
      setBusy(false);
    }
  }, [ctx, meter]);

  const runQuiet = async () => {
    setBusy(true);
    const q = await measure("Stay quiet…", 2000, 0);
    setCur((v) => v && { ...v, floor_db: Math.round(q.mean * 10) / 10 });
    setBusy(false);
  };
  const runRub = async () => {
    setBusy(true);
    const r = await measure("Rub the bottom edge of the phone now…", 4000, (cur?.floor_db ?? -70) + 10);
    setCur((v) => v && { ...v, rub_db: Math.round(r.max * 10) / 10, hf: Math.round(r.hf * 1000) / 1000 });
    setBusy(false);
  };
  const runTap = async () => {
    setBusy(true);
    const t = await measure("Tap your right AirPod now…", 4000, 0);
    setCur((v) => {
      if (!v) return v;
      const tap = Math.round(t.max * 10) / 10;
      return { ...v, tap_db: tap, mic: guess(v.floor_db ?? -70, v.rub_db ?? -120, tap) };
    });
    setBusy(false);
  };

  const finishVariant = (v: Variant) => {
    const all = [...variants.filter((x) => x.name !== v.name), v];
    setVariants(all);
    const ok = v.mic === "phone" && v.play === "airpods_ok";
    const iphone = inputs.find((d) => BUILTIN.test(d.label) && !BT.test(d.label))
      ?? inputs.find((d) => d.label && !BT.test(d.label));
    if (!ok && v.name === "default" && iphone && iphone.label !== v.label) {
      setStep("force");
    } else {
      setStep("done");
      void send(all);
    }
  };

  const send = async (all: Variant[]) => {
    setBusy(true);
    try {
      const voices = ("speechSynthesis" in window ? speechSynthesis.getVoices() : [])
        .filter((v) => /^(en|ja)/.test(v.lang)).slice(0, 30).map((v) => `${v.name} (${v.lang})`);
      const rec = typeof MediaRecorder === "undefined" ? [] :
        ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg;codecs=opus"].filter((m) => MediaRecorder.isTypeSupported(m));
      const caps = {
        ctx_rate: ctxRef.current?.sampleRate ?? null,
        speech: "speechSynthesis" in window, voices,
        wake_lock: "wakeLock" in navigator, service_worker: "serviceWorker" in navigator,
        worklet: !!ctxRef.current?.audioWorklet, recorder: rec,
        tg_version: tg()?.version ?? null, tg_platform: tg()?.platform ?? null,
      };
      const r = await api("check", {
        env: env(), ua: navigator.userAgent, before, inputs: inputs.map((d) => d.label || "(no name)"),
        variants: all, caps,
      });
      setResult({ summary: r.summary, pass: r.pass });
      tg()?.HapticFeedback?.notificationOccurred(r.pass ? "success" : "warning");
    } catch (e) {
      setError(`Couldn't send the result to Jarvis: ${(e as Error).message}`);
    } finally {
      setBusy(false);
    }
  };

  const meterPct = Math.max(0, Math.min(100, ((level + 80) / 80) * 100));
  const answers = (pick: (h: Heard) => void, stereo: boolean) => (
    <div className={s.answers}>
      <button disabled={busy} onClick={() => pick("airpods_ok")}>
        {stereo ? "AirPods: beep left, then right" : "In my AirPods, clear"}
      </button>
      <button disabled={busy} onClick={() => pick("airpods_worse")}>
        {stereo ? "AirPods, but both beeps in both ears or muffled" : "AirPods, but muffled"}
      </button>
      <button disabled={busy} onClick={() => pick("speaker")}>From the phone speaker</button>
      <button disabled={busy} onClick={() => pick("none")}>Didn&apos;t hear it</button>
    </div>
  );

  return (
    <main className={s.page}>
      <Script src="https://telegram.org/js/telegram-web-app.js" strategy="afterInteractive" onLoad={() => setSdk(true)} />
      <header className={s.head}>
        <h1>🇯🇵 Audio check</h1>
        <p className={s.dim}>{linked}</p>
      </header>
      {error && <p className={s.error} onClick={() => setError(null)}>{error}</p>}

      {step === "intro" && (
        <section className={s.card}>
          <p>This takes about 2 minutes. It checks that the <b>iPhone&apos;s own mic</b> can listen while
            your <b>AirPods</b> play, which the translator depends on.</p>
          <ol>
            <li>Put both AirPods in, with the volume about half way.</li>
            <li>Hold the phone as if showing it to someone.</li>
            <li>Nothing is recorded: only sound levels go to Jarvis.</li>
          </ol>
          <button className={s.big} onClick={async () => { await ctx(); setStep("before"); }}>Start</button>
        </section>
      )}

      {step === "before" && (
        <section className={s.card}>
          <h2>1 · Sound only</h2>
          <button className={s.big} disabled={busy} onClick={playTest}>▶ Play test sound</button>
          <p>You&apos;ll hear a voice, then a beep on the left and a beep on the right. Where did you hear it?</p>
          {answers((h) => { setBefore(h); setStep("mic"); setCur(null); }, true)}
        </section>
      )}

      {step === "mic" && !cur && (
        <section className={s.card}>
          <h2>2 · Turn on the mic</h2>
          <p>iPhone will ask for the microphone: tap Allow.</p>
          <button className={s.big} disabled={busy} onClick={() => startMic("default")}>🎙 Turn on the mic</button>
        </section>
      )}

      {step === "mic" && cur && (
        <section className={s.card}>
          <h2>2 · Which mic is listening?</h2>
          <p className={s.dim}>Mic in use: <b>{cur.label || "no name given"}</b>
            {inputs.length > 1 && <> · mics: {inputs.map((d) => d.label || "?").join(", ")}</>}</p>
          <div className={s.meter}><div style={{ width: `${meterPct}%` }} /></div>
          <p className={s.task}>{task || " "}</p>
          <div className={s.answers}>
            <button disabled={busy} onClick={runQuiet}>
              a · Quiet for 2 s {cur.floor_db !== null && `✓ ${cur.floor_db} dB`}
            </button>
            <button disabled={busy || cur.floor_db === null} onClick={runRub}>
              b · Rub the BOTTOM edge of the phone (4 s) {cur.rub_db !== null && `✓ ${cur.rub_db} dB`}
            </button>
            <button disabled={busy || cur.rub_db === null} onClick={runTap}>
              c · Tap your RIGHT AirPod (4 s) {cur.tap_db !== null && `✓ ${cur.tap_db} dB`}
            </button>
          </div>
          {cur.tap_db !== null && (
            <>
              <p className={s.verdict}>{MIC_TEXT[cur.mic]}</p>
              <button className={s.big} onClick={() => setStep("after")}>Next</button>
            </>
          )}
        </section>
      )}

      {step === "after" && cur && (
        <section className={s.card}>
          <h2>3 · Sound with the mic on</h2>
          <button className={s.big} disabled={busy} onClick={playTest}>▶ Play test sound</button>
          <p>Voice, then a beep left and a beep right. Where now?</p>
          {answers((h) => { setCur({ ...cur, play: h }); setStep("voice"); }, true)}
        </section>
      )}

      {step === "voice" && cur && (
        <section className={s.card}>
          <h2>4 · The phone&apos;s own voice</h2>
          <button className={s.big} disabled={busy} onClick={speak}>▶ Play the phone&apos;s voice</button>
          <p>Where did you hear it?</p>
          {answers((h) => finishVariant({ ...cur, voice: h }), false)}
        </section>
      )}

      {step === "force" && (
        <section className={s.card}>
          <h2>Once more, with the iPhone mic chosen</h2>
          <p>That didn&apos;t pass. Let&apos;s ask for the iPhone&apos;s mic by name and run steps 2 to 4 again.</p>
          <button className={s.big} disabled={busy} onClick={() => {
            const iphone = inputs.find((d) => BUILTIN.test(d.label) && !BT.test(d.label))
              ?? inputs.find((d) => d.label && !BT.test(d.label));
            void startMic("iphone-mic", iphone?.deviceId);
          }}>🎙 Use the iPhone mic</button>
          <button className={s.quiet} onClick={() => { setStep("done"); void send(variants); }}>Skip and send the result</button>
        </section>
      )}

      {step === "done" && (
        <section className={s.card}>
          <h2>{result ? (result.pass ? "✅ It works here" : "❌ Not here") : busy ? "Sending to Jarvis…" : "Result"}</h2>
          {result && <pre className={s.summary}>{result.summary}</pre>}
          {result && <p className={s.dim}>Jarvis has it in Telegram too.</p>}
          {!result && !busy && <button className={s.big} onClick={() => send(variants)}>Send to Jarvis</button>}
          <button className={s.quiet} onClick={() => {
            setVariants([]); setCur(null); setBefore(""); setResult(null); setStep("before");
          }}>Start over</button>
        </section>
      )}
    </main>
  );
}
