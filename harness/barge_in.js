// barge_in.js — LiveX-side barge-in for the MiniCPM-o demo page.
// Listens to the mic on its own. When the user talks while the avatar is
// speaking, it cuts the avatar's audio at once and tells the model to listen
// (force_listen) until the user goes quiet.
// Open the page with ?bargein=0 to test the model as-is (no fix).
// Tune with ?bargein_db=-38 (mic loudness threshold, dBFS).
(async () => {
  const params = new URLSearchParams(location.search);
  if (params.get('bargein') === '0') { console.log('[barge-in] off'); return; }
  const THRESH_DB = parseFloat(params.get('bargein_db') || '-38');
  const STEP_MS = 30, START_MS = 250, END_MS = 700;

  let stream;
  try {
    stream = await navigator.mediaDevices.getUserMedia({
      audio: { echoCancellation: true, noiseSuppression: true, autoGainControl: false },
    });
  } catch (e) { console.warn('[barge-in] no mic', e); return; }
  const ctx = new AudioContext();
  const analyser = ctx.createAnalyser();
  analyser.fftSize = 1024;
  ctx.createMediaStreamSource(stream).connect(analyser);
  const buf = new Float32Array(analyser.fftSize);

  let speechMs = 0, silenceMs = 0, active = false, cutAt = 0;
  const patched = new WeakSet();
  window.__bargeInEvents = [];

  setInterval(() => {
    if (ctx.state === 'suspended') ctx.resume();
    const s = window.__omniSession;
    if (!s || !s.audioPlayer) return;
    const p = s.audioPlayer;
    if (!patched.has(p)) {            // drop new avatar audio while the user is talking
      const orig = p.playChunk.bind(p);
      p.playChunk = (...a) => (active ? undefined : orig(...a));
      patched.add(p);
    }
    analyser.getFloatTimeDomainData(buf);
    let sum = 0; for (const v of buf) sum += v * v;
    const db = 10 * Math.log10(sum / buf.length + 1e-12);
    if (db > THRESH_DB) { speechMs += STEP_MS; silenceMs = 0; }
    else { silenceMs += STEP_MS; speechMs = Math.max(0, speechMs - STEP_MS); }

    if (!active && p.playing && speechMs >= START_MS) {
      active = true; cutAt = performance.now();
      p.stopAll(); if (p.turnActive) p.endTurn();
      s.forceListenActive = true;
      window.__bargeInEvents.push({ t: new Date().toISOString(), event: 'cut', db: +db.toFixed(1) });
      console.log('[barge-in] user cut in, avatar stopped');
    } else if (active && silenceMs >= END_MS) {
      active = false; s.forceListenActive = false;
      window.__bargeInEvents.push({ t: new Date().toISOString(), event: 'release',
                                     held_ms: Math.round(performance.now() - cutAt) });
      console.log('[barge-in] user done, model may reply');
    }
  }, STEP_MS);
  console.log(`[barge-in] on (threshold ${THRESH_DB} dB)`);
})();
