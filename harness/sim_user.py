"""Simulated user for live MiniCPM-o tests.

Talks to the demo's own realtime connection (the same one the web page uses):
every second it sends 1 s of 16 kHz audio plus one camera frame, and it reads
back the model's speech (24 kHz audio) and its text. It follows a scripted
scenario: says a line in a synthetic voice, waits until the model has really
finished before answering, or cuts in on purpose, leaves the frame, and so on.
Everything is timestamped, so timing tests score themselves.

Runs inside the Modal container next to the demo (see modal_app.py::simulate).

Scenario steps (data/sim_scenarios.json):
  {"say": "text", "voice": "am_michael", "cut_in": true}   speak; blocks until spoken
  {"wait": 2.0}                                              pause
  {"wait_model_done": true, "gap": 0.6, "max_wait": 45}      wait for the model to finish its turn, then a human-like gap
  {"wait_model_speaking": true, "then": 3.0}                 wait until the model starts talking, then N s (for cut-ins)
  {"leave": true} / {"return": true}                         camera plays the leaving clip then the empty room / the coming-back clip
  {"show": "objects", "from": 2, "for": 8}                   play part of a clip (objects, moods, distracted, group); runs alongside later steps
  {"other": "text", "voice": "bm_lewis", "snr_db": 6}        someone else talks (off camera / in frame), quieter than the user; runs alongside
  {"noise": "babble|tv|street|typing|music|lyrics", "snr_db": 10, "for": 30}   background sound; runs alongside
  {"overlay": "text", "style": "sign|label|receipt", "for": 10}   draw a sign / box label / receipt onto the camera; runs alongside
  say options: "speed": 1.4 (fast talker), "gain": 0.25 (quiet / whisper)
Scenario options: "echo": {"delay": 0.15, "gain": 0.35} feeds the model's own voice back into the mic
(laptop speakers); "dim": 0.35 darkens the camera (low light).
  {"end": 3.0}                                               keep streaming silence N s, then hang up
"""

from __future__ import annotations   # type hints never need numpy at import time

import asyncio
import base64
import json
import statistics
import time

try:
    import numpy as np
except ImportError:      # the laptop side only needs needed_lines(), which doesn't use numpy
    np = None

SR_IN = 16000          # what the page sends
SR_OUT = 24000         # what the model sends back
PLAY_DELAY = 0.2       # the page's default playback delay (config playback_delay_ms)
DEFAULT_PROMPT = "Streaming Omni Conversation."   # the page's English Call preset
VAD_DELAY = 0.25       # the barge-in fix reacts after 250 ms of user speech
FIX_HOLD = 0.7         # ...and keeps the model listening 0.7 s after the user stops


REF_RMS = 0.1          # loudness of the user's (normalised) voice; noise levels are set against it

BABBLE_LINES = [
    ("af_sarah", "So I told her we should just get the bigger table, but she said the corner one has better light, and honestly I think she's right about that."),
    ("am_eric", "Did you see the game last night? I couldn't believe that last play, everyone at the bar was yelling at the screen for like five minutes."),
    ("bf_isabella", "I'll have a flat white please, and could I get a blueberry muffin as well, actually make that two, my sister's joining me in a bit."),
    ("bm_daniel", "The meeting got moved to Thursday again, so I guess we're doing the slides tomorrow night, which is fine, I just need more coffee."),
]
TV_LINE = ("bm_george", "Good evening. Our top story tonight: heavy rain is expected across the region through the weekend, with flood warnings in place for several coastal towns. Officials are urging residents to avoid unnecessary travel. In other news, the city council has approved a new plan for downtown parking, which will add two thousand spaces by next spring.")
LYRICS_LINE = ("af_nicole", "Dancing all night, under the city lights, oh oh, we're never coming down, we're never coming down tonight.")


def needed_lines(scenarios):
    """Every (voice, text) the scenarios need from the TTS step, background speech included."""
    lines = set()
    for sc in scenarios:
        for st in sc["steps"]:
            if "say" in st:
                lines.add((tts_voice(st, sc), st["say"]))
            if "other" in st:
                lines.add((st.get("voice", "bm_lewis"), st["other"]))
            if st.get("noise") == "babble":
                lines.update(BABBLE_LINES)
            if st.get("noise") == "tv":
                lines.add(TV_LINE)
            if st.get("noise") == "lyrics":
                lines.add(LYRICS_LINE)
    return sorted(lines)


def tts_voice(step, sc):
    v = step.get("voice", sc.get("voice", "am_michael"))
    sp = step.get("speed", 1.0)
    return v if sp == 1.0 else f"{v}@{sp}"


def _rms(a):
    return float(np.sqrt(np.mean(a ** 2))) + 1e-9


def _bandpass(a, lo, hi, sr=16000):
    from scipy.signal import butter, sosfilt
    return sosfilt(butter(4, [lo, hi], btype="band", fs=sr, output="sos"), a).astype(np.float32)


def _synth_noise(kind, seconds, tts, rng):
    """Background sound, seconds long, at unit loudness (scaled later)."""
    n = int(seconds * SR_IN)
    t = np.arange(n) / SR_IN
    if kind == "street":
        brown = np.cumsum(rng.standard_normal(n)).astype(np.float32)
        a = _bandpass(brown - brown.mean(), 40, 900)
        for c in rng.uniform(0, seconds, max(1, int(seconds / 6))):       # cars passing
            a += (np.exp(-((t - c) / 1.2) ** 2) * _bandpass(rng.standard_normal(n).astype(np.float32), 80, 1500)) * 3 * _rms(a)
    elif kind == "typing":
        a = np.zeros(n, np.float32)
        burst = _bandpass(rng.standard_normal(160).astype(np.float32), 1500, 6000) * np.exp(-np.arange(160) / 25)
        for c in np.cumsum(rng.exponential(1 / 7, int(seconds * 9))):
            i = int(c * SR_IN)
            if i + 160 < n:
                a[i:i + 160] += burst * rng.uniform(0.6, 1.2)
    elif kind in ("music", "lyrics"):
        chords = [[261.6, 329.6, 392.0], [196.0, 246.9, 392.0], [220.0, 261.6, 329.6], [174.6, 220.0, 349.2]]
        beat = 60 / 100
        a = np.zeros(n, np.float32)
        for i, start in enumerate(np.arange(0, seconds, beat * 4)):
            seg = (t >= start) & (t < start + beat * 4)
            env = np.exp(-((t[seg] - start) % beat) * 3)
            for f in chords[i % 4]:
                a[seg] += (np.sin(2 * np.pi * f * t[seg]) * env).astype(np.float32)
            a[seg] += 0.8 * np.sin(2 * np.pi * chords[i % 4][0] / 2 * t[seg]).astype(np.float32)
        if kind == "lyrics":
            v = np.frombuffer(tts[f"{LYRICS_LINE[0]}|{LYRICS_LINE[1]}"], np.float32)
            v = np.tile(v, int(np.ceil(n / len(v))) + 1)[:n]
            a = a / _rms(a) * 0.5 + v / _rms(v)
    elif kind == "babble":
        a = np.zeros(n, np.float32)
        for j, (voice, text) in enumerate(BABBLE_LINES):
            v = np.frombuffer(tts[f"{voice}|{text}"], np.float32)
            v = np.roll(np.tile(v, int(np.ceil(n / len(v))) + 1), int(j * 1.7 * SR_IN))[:n]
            a += v / _rms(v)
    elif kind == "tv":
        v = np.frombuffer(tts[f"{TV_LINE[0]}|{TV_LINE[1]}"], np.float32)
        a = _bandpass(np.tile(v, int(np.ceil(n / len(v))) + 1)[:n], 300, 3400)
    else:
        raise ValueError(f"unknown noise {kind}")
    return (a / _rms(a)).astype(np.float32)


def b64f32(a: np.ndarray) -> str:
    return base64.b64encode(np.asarray(a, np.float32).tobytes()).decode()


def _merge(iv):
    out = []
    for a, b in sorted(x for x in iv if x[1] > x[0]):
        if out and a <= out[-1][1]:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _overlap(A, B):
    return sum(max(0.0, min(b, d) - max(a, c)) for a, b in A for c, d in B)


class Run:
    def __init__(self, sc, tts, cams, ref_b64, fix):
        """cams: {"listening": [...], "talking": [...], "leaving": [...], "empty": [...],
        "returning": [...], "objects": [...], ...}: one base64 JPEG per second of each clip."""
        self.sc, self.tts, self.cams = sc, tts, cams
        self.ref_b64, self.fix = ref_b64, fix
        self.ustream = np.zeros(SR_IN * 600, np.float32)
        self.k_next = 0                 # next 1 s chunk to send
        self.utts = []                  # user utterances
        self.chunks = []                # model audio chunks
        self.turns = []                 # model turns (between listen events)
        self.cur = None
        self.events = []
        self.sent_times, self.step_lat, self._answered = [], [], 0   # per 1 s step: send -> first reply
        self.stutters = []                                          # gaps inside the model's speech
        self.queue_wait = None
        self.server_ms, self.swap_ms = [], None                      # server's own time per step
        self.away = False
        self.away_iv = []
        self.leave_t = None
        self.return_t = None
        self.show = None                # (clip, from_s, start_t, until_t)
        self.overlay = None             # (text, style, until_t)
        self.echo = sc.get("echo")      # {"delay", "gain"}: model voice leaks back into the mic
        self.dim = sc.get("dim")
        self.rng = np.random.default_rng(abs(hash(sc["id"])) % 2**32)
        self._img_cache = {}
        self.playing_until = 0.0
        self.last_audio_t = -1.0
        self.last_listen_t = -1.0
        self.suppress_until = -1.0      # fix: ignore model audio until then
        self.force_iv = []              # fix: send force_listen in these windows
        self.done_at = None
        self.t0 = None

    def now(self):
        return time.monotonic() - self.t0

    def log(self, kind, **kw):
        self.events.append({"t": round(self.now(), 3), "event": kind, **kw})

    # ------------------------------------------------------------ model side
    def on_audio(self, t, b64):
        a = np.frombuffer(base64.b64decode(b64), np.float32)
        dur = len(a) / SR_OUT
        self.last_audio_t = t
        self._turn(t)
        self.cur["audio_s"] += dur
        self.cur["last_recv"] = t
        if self.fix and t < self.suppress_until:
            self.chunks.append({"recv": t, "dur": dur, "start": t, "end": t, "muted": True, "pcm": a})
            return
        if 0 < self.playing_until < t + PLAY_DELAY < self.playing_until + 1.5:
            self.stutters.append(t + PLAY_DELAY - self.playing_until)   # audio ran dry mid-reply
        start = max(t + PLAY_DELAY, self.playing_until)
        self.playing_until = start + dur
        self.chunks.append({"recv": t, "dur": dur, "start": start, "end": start + dur, "muted": False, "pcm": a})
        if self.echo:
            from scipy.signal import resample_poly
            pos = max(int((start + self.echo.get("delay", 0.15)) * SR_IN), (self.k_next + 1) * SR_IN)
            e = resample_poly(a, 2, 3).astype(np.float32) * self.echo.get("gain", 0.35)
            self.ustream[pos:pos + len(e)] += e[:max(0, len(self.ustream) - pos)]

    def on_text(self, t, text):
        if text:
            self._turn(t)
            self.cur["text"] += text

    def on_listen(self, t):
        self.last_listen_t = t
        if self.cur:
            self.cur["end_recv"] = t
            self.turns.append(self.cur)
            self.cur = None

    def _turn(self, t):
        if self.cur is None:
            self.cur = {"start_recv": t, "last_recv": t, "end_recv": None, "text": "", "audio_s": 0.0}

    def audible(self, t):
        return t < self.playing_until

    def cut_playback(self, tc):
        """The page's barge-in fix: stop what is playing at tc."""
        for c in self.chunks:
            if c["start"] >= tc:
                c["end"] = c["start"]
            elif c["end"] > tc:
                c["end"] = tc
        self.playing_until = min(self.playing_until, tc)
        self.log("fix_cut_audio")

    # ------------------------------------------------------------ user side
    async def say(self, step):
        key = f"{tts_voice(step, self.sc)}|{step['say']}"
        audio = np.frombuffer(self.tts[key], np.float32) * step.get("gain", 1.0)
        last_end = max([u["end_pos"] for u in self.utts], default=0)
        pos = max(int(self.now() * SR_IN), self.k_next * SR_IN, last_end)
        self.ustream[pos:pos + len(audio)] += audio
        u = {"text": step["say"], "start": pos / SR_IN, "end": (pos + len(audio)) / SR_IN,
             "end_pos": pos + len(audio), "cut_in": bool(step.get("cut_in")),
             "model_audible_at_start": self.audible(pos / SR_IN)}
        self.utts.append(u)
        self.log("user_says", text=step["say"], start=round(u["start"], 3), end=round(u["end"], 3))
        if self.fix and u["model_audible_at_start"]:
            tc = u["start"] + VAD_DELAY
            self.force_iv.append((u["start"], u["end"] + FIX_HOLD))
            self.suppress_until = u["end"] + FIX_HOLD
            await asyncio.sleep(max(0.0, tc - self.now()))
            self.cut_playback(tc)
        elif self.fix:
            self.force_iv.append((u["start"], u["end"]))
        await asyncio.sleep(max(0.0, u["end"] - self.now()))

    def _mix_at_now(self, a):
        pos = max(int(self.now() * SR_IN), self.k_next * SR_IN)
        a = a[:max(0, len(self.ustream) - pos)]
        self.ustream[pos:pos + len(a)] += a
        return pos / SR_IN, (pos + len(a)) / SR_IN

    def mix_other(self, step):
        """Another person talks (not the user): mixed in, quieter, not counted as a user turn."""
        a = np.frombuffer(self.tts[f"{step.get('voice', 'bm_lewis')}|{step['other']}"], np.float32)
        a = a / _rms(a) * REF_RMS / 10 ** (step.get("snr_db", 6) / 20)
        if step.get("filter") == "tv":
            a = _bandpass(a, 300, 3400)
        start, end = self._mix_at_now(a.astype(np.float32))
        self.log("other_person_says", text=step["other"], start=round(start, 3), end=round(end, 3))

    def mix_noise(self, step):
        a = _synth_noise(step["noise"], step.get("for", 30), self.tts, self.rng)
        a = a * REF_RMS / 10 ** (step.get("snr_db", 10) / 20)
        start, end = self._mix_at_now(a)
        self.log("background", sound=step["noise"], snr_db=step.get("snr_db", 10),
                 start=round(start, 3), end=round(end, 3))

    async def wait_model_done(self, step):
        gap, max_wait = step.get("gap", 0.6), step.get("max_wait", 45)
        quiet_timeout = step.get("quiet_timeout", 8)
        t_start = self.now()
        while True:
            t = self.now()
            spoke = self.last_audio_t > t_start
            if spoke and not self.audible(t) and self.last_listen_t > self.last_audio_t:
                break
            if not spoke and t - t_start > quiet_timeout:
                self.log("model_never_replied", waited=round(t - t_start, 2))
                break
            if t - t_start > max_wait:
                self.log("gave_up_waiting", waited=round(t - t_start, 2))
                break
            await asyncio.sleep(0.05)
        await asyncio.sleep(gap)

    async def wait_model_speaking(self, step):
        t_start = self.now()
        while self.now() - t_start < step.get("max_wait", 30):
            if self.last_audio_t > t_start:
                break
            await asyncio.sleep(0.05)
        else:
            self.log("model_never_started")
        await asyncio.sleep(step.get("then", 0.0))

    async def runner(self):
        for step in self.sc["steps"]:
            if "say" in step:
                await self.say(step)
            elif "wait" in step:
                await asyncio.sleep(step["wait"])
            elif step.get("wait_model_done"):
                await self.wait_model_done(step)
            elif step.get("wait_model_speaking"):
                await self.wait_model_speaking(step)
            elif step.get("leave"):
                self.away, self.leave_t = True, self.now()
                self.away_iv.append([self.now(), None])
                self.log("user_leaves_frame")
            elif step.get("return"):
                self.away, self.return_t = False, self.now()
                if self.away_iv and self.away_iv[-1][1] is None:
                    self.away_iv[-1][1] = self.now()
                self.log("user_returns")
            elif "other" in step:
                self.mix_other(step)
            elif "noise" in step:
                self.mix_noise(step)
            elif "overlay" in step:
                t = self.now()
                self.overlay = (step["overlay"], step.get("style", "sign"), t + step.get("for", 10))
                self.log("camera_overlay", text=step["overlay"], style=step.get("style", "sign"))
            elif "show" in step:
                t = self.now()
                self.show = (step["show"], step.get("from", 0), t, t + step.get("for", 8))
                self.log("camera_shows", clip=step["show"], seconds=step.get("for", 8))
            elif "end" in step:
                await asyncio.sleep(step["end"])
        self.done_at = self.now()

    # ------------------------------------------------------------ transport
    def _clip(self, name, i, loop=True):
        frames = self.cams.get(name) or self.cams.get("listening") or self.cams["any"]
        i = int(max(0, i))
        return frames[i % len(frames)] if loop else frames[min(i, len(frames) - 1)]

    def frame_at(self, t):
        f = self._frame_at(t)
        ov = self.overlay if (self.overlay and t < self.overlay[2]) else None
        if not ov and not self.dim:
            return f
        key = (f, ov[:2] if ov else None)
        if key not in self._img_cache:
            self._img_cache[key] = _edit_frame(f, ov[0] if ov else None, ov[1] if ov else None, self.dim)
        return self._img_cache[key]

    def _frame_at(self, t):
        """What the camera shows at stream time t (seconds)."""
        if self.show and self.show[2] <= t < self.show[3]:
            name, start, t0, _ = self.show
            return self._clip(name, start + (t - t0))
        if self.away:
            dt = t - self.leave_t
            n_leave = len(self.cams.get("leaving", []))
            if dt < n_leave:
                return self._clip("leaving", dt, loop=False)
            return self._clip("empty", dt - n_leave)
        if self.return_t is not None and 0 <= t - self.return_t < len(self.cams.get("returning", [])):
            return self._clip("returning", t - self.return_t, loop=False)
        k = int(t)
        talking = any(u["start"] < k + 1 and u["end"] > k for u in self.utts)
        return self._clip("talking" if talking else "listening", t)

    async def sender(self, ws):
        while self.done_at is None or self.k_next < self.done_at:
            k = self.k_next
            await asyncio.sleep(max(0.0, (k + 1) - self.now()))
            pcm = self.ustream[k * SR_IN:(k + 1) * SR_IN]
            frame = self.frame_at(k + 0.5)
            if getattr(self, "proto", "demo") == "sglang":            # SGLang-Omni realtime protocol
                await ws.send(json.dumps({"type": "sglang.input_image.append", "event_id": f"i{k}",
                                          "image": frame, "sglang": {"t_ms": k * 1000 + 500}}))
                pcm16 = (np.clip(pcm, -1, 1) * 32767).astype("<i2").tobytes()
                await ws.send(json.dumps({"type": "input_audio_buffer.append", "event_id": f"a{k}",
                                          "audio": base64.b64encode(pcm16).decode(),
                                          "sglang": {"seq": k, "t_start_ms": k * 1000}}))
            else:
                msg = {"type": "input.append", "input": {"audio": b64f32(pcm), "video_frames": [frame]}}
                if any(a < k + 1 and b > k for a, b in self.force_iv):
                    msg["input"]["force_listen"] = True
                await ws.send(json.dumps(msg))
            self.sent_times.append(self.now())
            self.k_next = k + 1
            if k > 290:          # demo caps video sessions at 5 minutes
                break

    async def receiver(self, ws):
        async for raw in ws:
            msg = json.loads(raw)
            t, typ = self.now(), msg.get("type", "")
            sm = msg.get("metrics") if isinstance(msg.get("metrics"), dict) else None
            if sm and sm.get("wall_clock_ms") is not None and msg.get("kind") in ("listen", "text", "audio"):
                key = (sm.get("wall_clock_ms"), sm.get("prefill_ms"))
                if key != getattr(self, "_last_sm", None):          # one entry per step, not per message
                    self._last_sm = key
                    self.server_ms.append(float(sm["wall_clock_ms"]))
                if sm.get("state_swap_ms") is not None:
                    self.swap_ms = float(sm["state_swap_ms"])
            if getattr(self, "proto", "demo") == "sglang":
                if typ == "sglang.unit.done" and self._answered < len(self.sent_times):
                    self.step_lat.append(t - self.sent_times[self._answered])
                    self._answered += 1
                elif typ == "response.output_audio.delta" and msg.get("delta"):
                    pcm = np.frombuffer(base64.b64decode(msg["delta"]), "<i2").astype(np.float32) / 32768
                    self.on_audio(t, b64f32(pcm))
                elif typ == "response.output_audio_transcript.delta":
                    self.on_text(t, msg.get("delta", ""))
                elif typ == "response.done":
                    self.on_listen(t)
                elif typ in ("session.closed",):
                    self.log("session_closed", reason=msg.get("reason"))
                    return
                elif typ == "error":
                    self.log("server_error", error=msg.get("error"))
                continue
            if typ.startswith("response.") and self._answered < len(self.sent_times):
                self.step_lat.append(t - self.sent_times[self._answered])   # oldest step still waiting
                self._answered += 1
            if typ == "response.output.delta":
                kind = msg.get("kind")
                if kind == "listen":
                    self.on_listen(t)
                elif kind == "text":
                    self.on_text(t, msg.get("text", ""))
                elif kind == "audio" and msg.get("audio"):
                    self.on_audio(t, msg["audio"])
            elif typ == "response.output_audio.delta":
                if msg.get("audio"):
                    self.on_audio(t, msg["audio"])
                self.on_text(t, msg.get("text", ""))
            elif typ == "response.listen":
                self.on_listen(t)
            elif typ in ("session.closed", "stopped", "timeout"):
                self.log("session_closed", reason=msg.get("reason"))
                return
            elif typ == "error":
                self.log("server_error", error=msg.get("error"))

    async def go(self, url):
        from websockets.asyncio.client import connect

        init = {"type": "session.init", "payload": {
            "system_prompt": self.sc.get("system_prompt", DEFAULT_PROMPT),
            "config": {"length_penalty": 1.0}, "use_tts": True,
            "ref_audio_base64": self.ref_b64}}
        c0 = time.monotonic()
        async with connect(url, max_size=None, open_timeout=60, ping_interval=None) as ws:
            sent = False
            deadline = time.monotonic() + self.sc.get("queue_timeout", 120)
            while True:
                try:
                    raw = await asyncio.wait_for(ws.recv(), timeout=0.1 if not sent else 5)
                except asyncio.TimeoutError:
                    if not sent:
                        await ws.send(json.dumps(init))
                        sent = True
                    if time.monotonic() > deadline:
                        raise RuntimeError("no session.created in time (queue full?)")
                    continue
                msg = json.loads(raw)
                typ = msg.get("type")
                if typ in ("session.queue_done", "queue_done") and not sent:
                    await ws.send(json.dumps(init))
                    sent = True
                elif typ == "session.created":
                    break
                elif typ == "error":
                    raise RuntimeError(f"server error: {msg.get('error')}")
            self.t0 = time.monotonic()
            self.queue_wait = self.t0 - c0
            self.log("session_started")
            recv = asyncio.create_task(self.receiver(ws))
            await asyncio.gather(self.runner(), self.sender(ws))
            await asyncio.sleep(1.5)          # last replies
            recv.cancel()
        if self.cur:
            self.turns.append(self.cur)
            self.cur = None

    async def go_sglang(self, url, ref_wav_b64=None):
        """Same conversation against SGLang-Omni's /v1/realtime (OpenAI-style realtime protocol)."""
        from websockets.asyncio.client import connect

        self.proto = "sglang"
        ext = {}
        if ref_wav_b64:
            ext["reference_audio"] = {"media_type": "audio/wav", "data": ref_wav_b64}
        c0 = time.monotonic()
        async with connect(url, max_size=None, open_timeout=600, ping_interval=None) as ws:
            while True:
                msg = json.loads(await asyncio.wait_for(ws.recv(), timeout=self.sc.get("queue_timeout", 120)))
                typ = msg.get("type")
                if typ == "session.created":
                    await ws.send(json.dumps({"type": "session.update", "event_id": "cfg", "session": {
                        "instructions": self.sc.get("system_prompt", DEFAULT_PROMPT),
                        "output_modalities": ["audio"], "sglang": ext}}))
                elif typ == "session.updated":
                    break
                elif typ == "error":
                    raise RuntimeError(f"server error: {msg.get('error')}")
            self.t0 = time.monotonic()
            self.t_start_wall = time.time()
            self.queue_wait = self.t0 - c0
            self.log("session_started")
            recv = asyncio.create_task(self.receiver(ws))
            await asyncio.gather(self.runner(), self.sender(ws))
            await asyncio.sleep(1.5)
            for m in ({"type": "sglang.input_audio.end", "event_id": "end"}, {"type": "session.close", "event_id": "close"}):
                try:
                    await ws.send(json.dumps(m))
                except Exception:
                    pass
            await asyncio.sleep(0.5)
            recv.cancel()
        if self.cur:
            self.turns.append(self.cur)
            self.cur = None

    # ------------------------------------------------------------ results
    def results(self):
        end = max(self.done_at or 0, self.k_next) + 1
        play = _merge([[c["start"], c["end"]] for c in self.chunks if not c["muted"]])
        user_iv = [[u["start"], u["end"]] for u in self.utts]
        for iv in self.away_iv:
            if iv[1] is None:
                iv[1] = end

        gaps, heard_gaps, cutins = [], [], []
        for i, u in enumerate(self.utts):
            nxt = self.utts[i + 1]["start"] if i + 1 < len(self.utts) else 1e9
            t_after = [c for c in self.turns if u["end"] <= c["start_recv"] < nxt]
            if t_after and not u["cut_in"]:
                gaps.append(t_after[0]["start_recv"] - u["end"])
                first = [c for c in self.chunks if c["recv"] >= t_after[0]["start_recv"] and not c["muted"]]
                if first:
                    heard_gaps.append(first[0]["start"] - u["end"])
            if u["cut_in"]:
                tc = u["start"]
                speaking = u["model_audible_at_start"]
                heard = next((b - tc for a, b in play if a <= tc < b), 0.0) if speaking else None
                quiet = next((t["end_recv"] - tc for t in self.turns
                              if t["end_recv"] and t["end_recv"] > tc), None) if speaking else None
                cutins.append({"at": round(tc, 2), "model_was_speaking": speaking,
                               "kept_playing_s": None if heard is None else round(heard, 2),
                               "model_stopped_after_s": None if quiet is None else round(quiet, 2)})

        away_speech = _overlap(play, [[a + 2.0, b] for a, b in self.away_iv if b > a + 2.0])
        words = [len(t["text"].split()) for t in self.turns if t["text"].strip()]
        med = lambda xs: round(statistics.median(xs), 2) if xs else None

        transcript = sorted([(u["start"], "USER", u["text"]) for u in self.utts] +
                            [(t["start_recv"], "MODEL", t["text"].strip()) for t in self.turns],
                            key=lambda x: x[0])
        metrics = {
            "id": self.sc["id"], "fix": self.fix, "user_turns": len(self.utts),
            "model_turns": len(self.turns),
            "reply_gap_median_s": med(gaps), "reply_gap_max_s": round(max(gaps), 2) if gaps else None,
            "heard_gap_median_s": med(heard_gaps),
            "talk_over_user_s": round(_overlap(play, user_iv), 2),
            "speech_while_away_s": round(away_speech, 2),
            "words_per_turn_median": med(words),
            "cut_ins": cutins,
            "queue_wait_s": round(self.queue_wait or 0, 2),
            "step_time_median_s": med(self.step_lat),
            "step_time_p95_s": round(sorted(self.step_lat)[int(0.95 * (len(self.step_lat) - 1))], 2) if self.step_lat else None,
            "step_time_p99_s": round(sorted(self.step_lat)[int(0.99 * (len(self.step_lat) - 1))], 2) if self.step_lat else None,
            "steps_over_1s": sum(1 for v in self.step_lat if v > 1.0),
            "steps_total": len(self.sent_times),
            "t_start": getattr(self, "t_start_wall", None), "t_end": time.time(),
            "steps_answered": f"{self._answered}/{len(self.sent_times)}",
            "server_step_ms_median": med(self.server_ms),
            "server_step_ms_p95": round(sorted(self.server_ms)[int(0.95 * (len(self.server_ms) - 1))], 1) if self.server_ms else None,
            "state_swap_ms": self.swap_ms,
            "stutters": len([g for g in self.stutters if g > 0.05]),
            "stutter_s": round(sum(g for g in self.stutters if g > 0.05), 2),
        }
        return metrics, transcript, self._stereo(end)

    def _stereo(self, end):
        from scipy.signal import resample_poly
        n = int(end * SR_IN)
        left = self.ustream[:n].copy()
        right = np.zeros(n, np.float32)
        for c in self.chunks:
            if c["muted"] or c["end"] <= c["start"]:
                continue
            pcm = resample_poly(c["pcm"], 2, 3).astype(np.float32)
            pcm = pcm[:int((c["end"] - c["start"]) * SR_IN)]
            p = int(c["start"] * SR_IN)
            if p < n:
                seg = pcm[:n - p]
                right[p:p + len(seg)] += seg
        st = np.stack([left, right], 1)
        return (np.clip(st, -1, 1) * 32767).astype(np.int16)


def _edit_frame(b64, text, style, dim):
    """Draw a sign / box label / receipt onto a camera frame, and/or darken it."""
    import io
    from PIL import Image, ImageDraw, ImageEnhance, ImageFont

    im = Image.open(io.BytesIO(base64.b64decode(b64))).convert("RGB")
    W, H = im.size
    if dim:
        im = ImageEnhance.Brightness(im).enhance(dim)
    if text:
        d = ImageDraw.Draw(im)

        def wrap(t, f, width):
            lines = []
            for para in t.split("\n"):
                cur = ""
                for w in para.split():
                    if cur and d.textlength(cur + " " + w, font=f) > width:
                        lines.append(cur); cur = w
                    else:
                        cur = (cur + " " + w).strip()
                lines.append(cur)
            return lines

        def block(box, size, fill, color=(0, 0, 0), center=True, pad=0.08):
            d.rectangle(box, fill=fill, outline=(60, 60, 60), width=max(1, W // 200))
            f = ImageFont.load_default(size=size)
            px = int((box[2] - box[0]) * pad)
            lines = wrap(text, f, box[2] - box[0] - 2 * px)
            step = int(size * 1.35)
            y = box[1] + max(px, ((box[3] - box[1]) - len(lines) * step) // 2 if center else px)
            for ln in lines:
                x = (box[0] + box[2] - d.textlength(ln, font=f)) / 2 if center else box[0] + px
                d.text((x, y), ln, fill=color, font=f)
                y += step

        if style == "receipt":
            block((int(W * .05), int(H * .22), int(W * .42), int(H * .97)), max(10, H // 22), (250, 250, 242),
                  (15, 15, 15), center=False)
        elif style == "label":
            bx = (int(W * .52), int(H * .38), int(W * .97), int(H * .98))
            d.rectangle(bx, fill=(176, 132, 84))                                  # cardboard box
            block((bx[0] + W // 40, bx[1] + H // 14, bx[2] - W // 40, bx[1] + int(H * .36)), max(10, H // 20),
                  (255, 255, 255))
        else:                                                                     # handheld sign
            block((int(W * .10), int(H * .28), int(W * .90), int(H * .82)), max(12, H // 11), (255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=75)
    return base64.b64encode(buf.getvalue()).decode()


def wav_bytes(st: np.ndarray, sr=SR_IN) -> bytes:
    import io
    import wave
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(st.shape[1])
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(st.tobytes())
    return buf.getvalue()


def run_scenario(sc, tts, cams, ref_b64, fix,
                 url="ws://127.0.0.1:8006/v1/realtime?mode=video&client_id=sim&page_route=/omni&client_surface=desktop",
                 proto="demo", ref_wav_b64=None):
    r = Run(sc, tts, cams, ref_b64, fix)
    if proto == "sglang":
        asyncio.run(r.go_sglang(url, ref_wav_b64))
    else:
        asyncio.run(r.go(url))
    metrics, transcript, stereo = r.results()
    text = "\n".join(f"[{t:6.2f}s] {who}: {line}" for t, who, line in transcript)
    return metrics, text, wav_bytes(stereo), r.events
