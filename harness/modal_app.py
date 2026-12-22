"""Run OpenBMB's MiniCPM-o 4.5 full-duplex web demo on Modal (one L40S GPU).

One container runs the demo's three processes:
  gateway.py        web page + /v1/realtime WebSocket, port 8006 (plain HTTP; Modal adds HTTPS)
  py_backend.server loads the model on the GPU, port 22500 (internal)
  worker.py         forwards gateway sessions to the backend, port 22400 (internal)

First time:
  pip install modal
  modal setup
  modal run modal_app.py::download_weights   # about 19 GB, once
Then:
  modal serve modal_app.py    # temporary URL, stops on Ctrl-C
  modal deploy modal_app.py   # lasting URL, sleeps when idle
"""

import json
import os
from pathlib import Path
import subprocess
import threading
import time
import urllib.request

import modal

DEMO_REPO = "https://github.com/OpenBMB/MiniCPM-o-Demo.git"
DEMO_COMMIT = "47709a9210dfd71afa76c058e017fc8c4db5c8d2"  # pin so results can be rerun
MODEL_ID = "openbmb/MiniCPM-o-4_5"
MODEL_DIR = "/models/MiniCPM-o-4_5"

GATEWAY_PORT = 8006
REGISTRY_PORT = 8007
WORKER_PORT = 22400
BACKEND_PORT = 22500
MINUTES = 60

weights = modal.Volume.from_name("minicpm-o-weights", create_if_missing=True)
recordings = modal.Volume.from_name("minicpm-o-recordings", create_if_missing=True)

image = (
    modal.Image.debian_slim(python_version="3.12")
    .apt_install("git", "ffmpeg", "libsndfile1", "curl")
    .pip_install(
        "torch==2.8.0",
        "torchaudio==2.8.0",
        index_url="https://download.pytorch.org/whl/cu128",
    )
    .run_commands(
        f"git clone {DEMO_REPO} /app",
        f"cd /app && git checkout {DEMO_COMMIT}",
        # Same order as the repo's docker/Dockerfile.worker-backend: minicpmo-utils first
        # (it pins an old librosa), then the rest without it, which upgrades librosa.
        # Pinned: 1.0.7+ expects voice files (config.yaml, hift_original.pt) that the
        # Hugging Face model repo doesn't have yet.
        "pip install 'minicpmo-utils[all]==1.0.6'",
        "grep -vE '^[[:space:]]*minicpmo-utils' /app/requirements.txt > /tmp/req.txt"
        " && pip install -r /tmp/req.txt",
        "pip install 'huggingface_hub>=0.30'",
    )
    .env({"PYTHONPATH": "/app", "PYTHONUNBUFFERED": "1"})
    # LiveX-side barge-in: cut the avatar's audio when the user talks (see barge_in.js).
    .add_local_file(Path(__file__).parent / "barge_in.js", "/app/static/omni/barge-in.js", copy=True)
    .run_commands(
        "sed -i 's/^\\(\\s*\\)session.onPrepared = async () => {/\\1window.__omniSession = session;\\n&/' /app/static/omni/omni-app.js",
        "sed -i 's#</body>#<script type=\"module\" src=\"/static/omni/barge-in.js\"></script>\\n</body>#' /app/static/omni/omni.html",
        "grep -q __omniSession /app/static/omni/omni-app.js && grep -q barge-in.js /app/static/omni/omni.html",
    )
    .add_local_python_source("sim_user")   # simulated user for live tests (sim_user.py)
    .add_local_file(Path(__file__).parent / "shared_backend.py", "/app/shared_backend.py")  # one model copy, many users
)

app = modal.App("minicpm-o-demo", image=image)


@app.function(volumes={"/models": weights}, timeout=60 * MINUTES)
def download_weights():
    """Download the model once into the Modal Volume."""
    from huggingface_hub import snapshot_download

    snapshot_download(MODEL_ID, local_dir=MODEL_DIR)
    weights.commit()
    print(f"Saved {MODEL_ID} to {MODEL_DIR}")


def _wait_for(url: str, seconds: int) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                if r.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(2)
    return False


def _start_shared(sessions: int) -> bool:
    """One model copy that serves `sessions` conversations (shared_backend.py), plus one
    light worker per conversation, all registered with the gateway."""
    env = {**os.environ, "LIVEX_MAX_SESSIONS": str(sessions)}
    proc = subprocess.Popen(
        ["python", "/app/shared_backend.py", "--host", "127.0.0.1", "--port", str(BACKEND_PORT),
         "--gpu-id", "0", "--model-path", MODEL_DIR], cwd="/app", env=env)
    deadline, healthy = time.time() + 15 * MINUTES, False
    while time.time() < deadline and proc.poll() is None and not healthy:
        healthy = _wait_for(f"http://127.0.0.1:{BACKEND_PORT}/health", 10)
    if not healthy:
        print("Shared backend did not start; see logs above.")
        return False
    for i in range(sessions):
        worker = WORKER_PORT + 10 * i
        subprocess.Popen(["python", "worker.py", "--host", "127.0.0.1", "--port", str(worker), "--gpu-id", "0",
                          "--backend-server-url", f"http://127.0.0.1:{BACKEND_PORT}"], cwd="/app")
        _wait_for(f"http://127.0.0.1:{worker}/health", 2 * MINUTES)
        body = json.dumps({"endpoint": f"127.0.0.1:{worker}", "gpu_group": "gpu-0"}).encode()
        for _ in range(60):
            try:
                urllib.request.urlopen(urllib.request.Request(
                    f"http://127.0.0.1:{REGISTRY_PORT}/internal/workers/modal-{i}", data=body, method="PUT",
                    headers={"content-type": "application/json"}), timeout=5)
                break
            except Exception:
                time.sleep(2)
    print(f"Shared model ready for {sessions} conversations.")
    return True


def _start_model_and_register(copy: int = 0):
    """Load one copy of the model, start its worker, then register it with the gateway.
    copy > 0 starts extra copies on the same GPU (own ports), for load tests."""
    backend, worker = BACKEND_PORT + 10 * copy, WORKER_PORT + 10 * copy
    proc = subprocess.Popen(
        ["python", "-m", "py_backend.server", "--host", "127.0.0.1",
         "--port", str(backend), "--gpu-id", "0", "--model-path", MODEL_DIR],
        cwd="/app",
    )
    deadline, healthy = time.time() + 15 * MINUTES, False
    while time.time() < deadline and proc.poll() is None and not healthy:   # stop early if it crashed (e.g. out of memory)
        healthy = _wait_for(f"http://127.0.0.1:{backend}/health", 10)
    if not healthy:
        print(f"Model copy {copy} did not become healthy (out of GPU memory?); see logs above.")
        return False

    subprocess.Popen(
        ["python", "worker.py", "--host", "127.0.0.1", "--port", str(worker),
         "--gpu-id", "0", "--backend-server-url", f"http://127.0.0.1:{backend}"],
        cwd="/app",
    )
    _wait_for(f"http://127.0.0.1:{worker}/health", 2 * MINUTES)

    body = json.dumps({"endpoint": f"127.0.0.1:{worker}", "gpu_group": "gpu-0"}).encode()
    for _ in range(60):
        try:
            req = urllib.request.Request(
                f"http://127.0.0.1:{REGISTRY_PORT}/internal/workers/modal-{copy}",
                data=body, method="PUT", headers={"content-type": "application/json"},
            )
            urllib.request.urlopen(req, timeout=5)
            print(f"Worker {copy} registered.")
            return True
        except Exception:
            time.sleep(2)
    print("Worker registration failed.")
    return False


@app.function(
    gpu="L40S",                       # 48 GB; the demo needs more than 28 GB
    volumes={"/models": weights, "/app/data": recordings},
    timeout=60 * MINUTES,             # longest single conversation
    scaledown_window=5 * MINUTES,     # shut down after 5 idle minutes to save credit
    max_containers=1,                 # never start a second GPU
)
@modal.concurrent(max_inputs=4)       # page loads and one live session share the GPU
@modal.web_server(GATEWAY_PORT, startup_timeout=5 * MINUTES)
def demo():
    # config.json is required; point it at the weights in the Volume.
    with open("/app/config.example.json") as f:
        cfg = json.load(f)
    cfg["model"]["model_path"] = MODEL_DIR
    with open("/app/config.json", "w") as f:
        json.dump(cfg, f, indent=2)

    # Modal serves HTTPS on the public URL, so the gateway runs plain HTTP inside.
    subprocess.Popen(
        ["python", "gateway.py", "--http", "--host", "0.0.0.0",
         "--port", str(GATEWAY_PORT), "--internal-port", str(REGISTRY_PORT)],
        cwd="/app",
    )
    # The model takes a few minutes to load, so do it in the background;
    # the page opens right away and sessions start once the worker registers.
    threading.Thread(target=_start_model_and_register, daemon=True).start()


@app.function(
    gpu="L40S",
    volumes={"/models": weights, "/app/data": recordings},
    timeout=120 * MINUTES,            # hard stop after 2 hours so credit can't run away
    max_containers=1,
)
def tunnel():
    """Same demo, reached through a direct TLS tunnel instead of Modal's web proxy.

    The web proxy dropped the page's WebSocket right after it opened; a tunnel
    passes the connection straight through. Runs until Ctrl-C (or 2 hours).
    Start with:  modal run modal_app.py::tunnel
    """
    with open("/app/config.example.json") as f:
        cfg = json.load(f)
    cfg["model"]["model_path"] = MODEL_DIR
    with open("/app/config.json", "w") as f:
        json.dump(cfg, f, indent=2)

    subprocess.Popen(
        ["python", "gateway.py", "--http", "--host", "0.0.0.0",
         "--port", str(GATEWAY_PORT), "--internal-port", str(REGISTRY_PORT)],
        cwd="/app",
    )
    _wait_for(f"http://127.0.0.1:{GATEWAY_PORT}/status", 2 * MINUTES)

    with modal.forward(GATEWAY_PORT) as t:
        print("=" * 60)
        print(f"DEMO LINK: {t.url}/omni")
        print("Wait for 'The demo is ready' below before pressing Start.")
        print("=" * 60)
        _start_model_and_register()
        print(f"Open: {t.url}/omni   (Ctrl-C in Terminal stops the GPU)")
        while True:
            time.sleep(60)


# ============================================================================
# Simulated user: live, scripted conversations with the model (no browser).
#   modal run modal_app.py::sim                         # all scenarios, with and without the fix
#   modal run modal_app.py::sim --ids CHL-01,CHL-09     # some of them
#   modal run modal_app.py::sim --fix off               # model as-is only ("on" = with barge-in fix)
# Scenarios: data/sim_scenarios.json. Camera: data/clips/*.mp4 (listening, talking, leaving,
# empty, returning, objects, moods, distracted, group); data/person.mp4 if a clip is missing.
# Results land in results/sim_<time>/ : summary.csv, and per scenario a stereo
# session.wav (left = user, right = model), transcript.txt, metrics.json, events.json.
# ============================================================================

tts_image = (
    modal.Image.debian_slim(python_version="3.11")
    .apt_install("espeak-ng")
    # Pin torch: the newest one dropped torch.jit.script, which a spaCy add-on still imports.
    .pip_install("torch==2.8.0", index_url="https://download.pytorch.org/whl/cpu")
    .pip_install("kokoro>=0.9.4", "soundfile", "scipy", "numpy")
    .run_commands(
        "pip uninstall -y spacy-curated-transformers curated-transformers || true",
        "python -m spacy download en_core_web_sm",
    )
    .env({"HF_HOME": "/cache/hf"})
)
tts_cache = modal.Volume.from_name("livex-tts-cache", create_if_missing=True)


@app.function(image=tts_image, volumes={"/cache": tts_cache}, cpu=4, timeout=30 * MINUTES)
def make_tts(lines: list) -> dict:
    """Synthetic user voice (Kokoro TTS). Returns {"voice|text": float32 16 kHz bytes}; cached."""
    import hashlib
    import os

    import numpy as np
    from scipy.signal import resample_poly

    os.makedirs("/cache/tts", exist_ok=True)
    pipes, out = {}, {}
    for voice, text in lines:
        key = f"{voice}|{text}"
        path = f"/cache/tts/{hashlib.sha1(key.encode()).hexdigest()}.f32"
        if os.path.exists(path):
            out[key] = open(path, "rb").read()
            continue
        from kokoro import KPipeline
        name, _, speed = voice.partition("@")  # "am_michael@1.4" = faster talker
        lang = name[0]                        # a = American voices, b = British
        if lang not in pipes:
            pipes[lang] = KPipeline(lang_code=lang, repo_id="hexgrad/Kokoro-82M")
        parts = []
        for _, _, audio in pipes[lang](text, voice=name, speed=float(speed or 1.0)):
            parts.append(audio.numpy() if hasattr(audio, "numpy") else np.asarray(audio))
        a = resample_poly(np.concatenate(parts).astype(np.float32), 2, 3)   # 24k -> 16k
        a = (a / max(1e-6, float(np.abs(a).max())) * 0.5).astype(np.float32)
        open(path, "wb").write(a.tobytes())
        out[key] = a.tobytes()
    tts_cache.commit()
    return out


def _jpeg_frames(video: bytes | None, color: str) -> list:
    """One JPEG per second of video, like the page (base64). Falls back to a plain frame."""
    import base64
    import glob
    import tempfile

    d = tempfile.mkdtemp()
    if video:
        open(f"{d}/in.mp4", "wb").write(video)
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-i", f"{d}/in.mp4", "-vf",
                        "fps=1,scale=640:-2", "-q:v", "4", f"{d}/f_%03d.jpg"], check=True)
    else:
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i",
                        f"color=c={color}:s=640x360", "-frames:v", "1", f"{d}/f_000.jpg"], check=True)
    return [base64.b64encode(open(f, "rb").read()).decode() for f in sorted(glob.glob(f"{d}/f_*.jpg"))]


@app.function(
    gpu="L40S",
    volumes={"/models": weights, "/app/data": recordings},
    timeout=180 * MINUTES,
    max_containers=1,
)
def simulate(scenarios: list, tts: dict, clips: dict, fix_modes: list, repeats: int = 1) -> dict:
    import csv
    import io

    import librosa
    import sim_user

    with open("/app/config.example.json") as f:
        cfg = json.load(f)
    cfg["model"]["model_path"] = MODEL_DIR
    with open("/app/config.json", "w") as f:
        json.dump(cfg, f, indent=2)
    subprocess.Popen(["python", "gateway.py", "--http", "--host", "127.0.0.1",
                      "--port", str(GATEWAY_PORT), "--internal-port", str(REGISTRY_PORT)], cwd="/app")
    _wait_for(f"http://127.0.0.1:{GATEWAY_PORT}/status", 2 * MINUTES)
    if not _start_model_and_register():
        raise RuntimeError("Model did not start; see logs above.")

    cams = {name: _jpeg_frames(data, "gray") for name, data in clips.items()}
    cams["any"] = cams.get("listening") or _jpeg_frames(None, "gray")
    if "empty" not in cams:
        cams["empty"] = _jpeg_frames(None, "0x2b2b2b")
    print("Camera clips:", {k: len(v) for k, v in cams.items()})
    ref, _ = librosa.load("/app/assets/ref_audio/ref_en_dlc_1.wav", sr=16000, mono=True)
    ref_b64 = sim_user.b64f32(ref)

    files, rows = {}, []
    runs = [(fix, sc, r) for r in range(1, repeats + 1) for fix in fix_modes for sc in scenarios
            if not (fix and not any(st.get("cut_in") for st in sc["steps"]))]   # the fix only matters on cut-ins
    for i, (fix, sc, rep) in enumerate(runs, 1):
        if True:
            name = f"{sc['id']}{'_fix' if fix else ''}{f'_r{rep}' if repeats > 1 else ''}"
            print(f"[{i}/{len(runs)}]", end=" ")
            print(f">> {name}: {sc.get('title', '')}")
            try:
                metrics, transcript, wav, events = sim_user.run_scenario(
                    sc, tts, cams, ref_b64, fix)
            except Exception as e:                       # keep going; record the failure
                print(f"   failed: {e!r}")
                rows.append({"id": sc["id"], "fix": fix, "run": rep, "error": repr(e)})
                time.sleep(3)
                continue
            print("   " + json.dumps({k: v for k, v in metrics.items() if k != "cut_ins"}))
            files[f"{name}/session.wav"] = wav
            files[f"{name}/transcript.txt"] = transcript.encode()
            files[f"{name}/metrics.json"] = json.dumps(metrics, indent=2).encode()
            files[f"{name}/events.json"] = json.dumps(events, indent=1).encode()
            c = (metrics["cut_ins"] or [{}])[0]
            rows.append({**{k: v for k, v in metrics.items() if k != "cut_ins"},
                         "title": sc.get("title", ""), "set": sc.get("set", ""), "run": rep,
                         "cut_in_model_was_speaking": c.get("model_was_speaking"),
                         "cut_in_kept_playing_s": c.get("kept_playing_s"),
                         "cut_in_model_stopped_after_s": c.get("model_stopped_after_s")})
            time.sleep(3)                                # let the worker free up

    cols = ["id", "set", "title", "fix", "run", "user_turns", "model_turns", "reply_gap_median_s", "reply_gap_max_s",
            "heard_gap_median_s", "talk_over_user_s", "cut_in_model_was_speaking", "cut_in_kept_playing_s",
            "cut_in_model_stopped_after_s", "speech_while_away_s", "words_per_turn_median", "error"]
    buf = io.StringIO()
    w = csv.DictWriter(buf, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    w.writerows(rows)
    files["summary.csv"] = buf.getvalue().encode()
    return files


def _med(xs):
    import statistics
    xs = [x for x in xs if x is not None]
    return round(statistics.median(xs), 1) if xs else None


GPU_PRICE_PER_HOUR = {"L40S": 1.99, "A100-80GB": 2.69, "H100": 4.29, "H200": 4.99, "B200": 7.49}  # Modal, Dec 2026


def _gpu_sample():
    out = subprocess.run(["nvidia-smi", "--query-gpu=utilization.gpu,memory.used,memory.total",
                          "--format=csv,noheader,nounits"], capture_output=True, text=True).stdout
    u, m, tot = [float(x) for x in out.strip().split("\n")[0].split(",")]
    return u, m / 1024, tot / 1024


@app.function(
    gpu="L40S",                       # overridden per run with .with_options(gpu=...)
    volumes={"/models": weights},
    timeout=90 * MINUTES,
    max_containers=1,
)
def loadtest(scenario: dict, tts: dict, clips: dict, copies: int, levels: list, shared: int = 0) -> dict:
    """Run `level` simulated users at the same time, for each level, on one GPU with `copies`
    model copies loaded. Returns per-session metrics plus GPU memory/usage samples."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import librosa
    import sim_user

    with open("/app/config.example.json") as f:
        cfg = json.load(f)
    cfg["model"]["model_path"] = MODEL_DIR
    with open("/app/config.json", "w") as f:
        json.dump(cfg, f, indent=2)
    subprocess.Popen(["python", "gateway.py", "--http", "--host", "127.0.0.1",
                      "--port", str(GATEWAY_PORT), "--internal-port", str(REGISTRY_PORT)], cwd="/app")
    _wait_for(f"http://127.0.0.1:{GATEWAY_PORT}/status", 2 * MINUTES)

    mem_after = []
    loaded = 0
    if shared:
        t = time.time()
        if not _start_shared(shared):
            raise RuntimeError("Shared model did not start.")
        loaded = 1
        time.sleep(5)
        mem_after.append({"copies": 1, "gpu_mem_gb": round(_gpu_sample()[1], 1), "load_s": round(time.time() - t)})
        copies = 0
    for c in range(copies):
        t = time.time()
        if not _start_model_and_register(c):
            break
        loaded += 1
        time.sleep(5)
        mem_after.append({"copies": loaded, "gpu_mem_gb": round(_gpu_sample()[1], 1),
                          "load_s": round(time.time() - t)})
        print("Loaded:", mem_after[-1])
    if loaded == 0:
        raise RuntimeError("Model did not start.")
    _, _, total_gb = _gpu_sample()

    cams = {name: _jpeg_frames(data, "gray") for name, data in clips.items()}
    cams["any"] = cams.get("listening") or _jpeg_frames(None, "gray")
    ref, _ = librosa.load("/app/assets/ref_audio/ref_en_dlc_1.wav", sr=16000, mono=True)
    ref_b64 = sim_user.b64f32(ref)

    # warm-up (first session after load is slower)
    try:
        sim_user.run_scenario({**scenario, "steps": scenario["steps"][:3] + [{"end": 1}]}, tts, cams, ref_b64, False)
    except Exception as e:
        print("warm-up failed:", e)

    rows, gpu_rows = [], []
    for level in levels:
        print(f"\n=== {level} user(s) at once, {loaded} model cop{'y' if loaded == 1 else 'ies'}"
              f"{f' shared by up to {shared}' if shared else ''} ===")
        stop = threading.Event()

        def sampler():
            while not stop.is_set():
                u, m, _ = _gpu_sample()
                gpu_rows.append({"level": level, "t": round(time.time(), 1), "gpu_util": u, "gpu_mem_gb": round(m, 1)})
                time.sleep(1)

        th = threading.Thread(target=sampler, daemon=True)
        th.start()

        def one(i):
            time.sleep(i * 0.7)                       # users arrive a little apart
            sc = {**scenario, "id": f"L{level}-U{i + 1}", "queue_timeout": 600}
            t = time.time()
            try:
                m, text, _, _ = sim_user.run_scenario(sc, tts, cams, ref_b64, False)
                m.pop("cut_ins", None)
                return {**m, "level": level, "user": i + 1, "wall_s": round(time.time() - t, 1)}
            except Exception as e:
                return {"id": sc["id"], "level": level, "user": i + 1, "error": repr(e)}

        with ThreadPoolExecutor(max_workers=level) as ex:
            res = list(ex.map(one, range(level)))
        stop.set()
        th.join()
        for r in res:
            print({k: r.get(k) for k in ("id", "queue_wait_s", "reply_gap_median_s", "step_time_median_s",
                                         "step_time_p95_s", "server_step_ms_median", "server_step_ms_p95",
                                         "state_swap_ms", "steps_answered", "stutters", "error")})
        rows += res
    peak = max((g["gpu_mem_gb"] for g in gpu_rows), default=None)
    return {"copies_loaded": loaded, "shared_sessions": shared, "gpu_mem_peak_gb": peak, "gpu_total_gb": round(total_gb, 1), "memory": mem_after,
            "sessions": rows, "gpu": gpu_rows}


@app.local_entrypoint()
def load(gpus: str = "L40S:1,H100:2", users: str = "", scenario: str = "REG-18"):
    """Load test. gpus: GPU:copies pairs, e.g. "L40S:1,H100:2,H200:4". users: comma list of how
    many people talk at once (default: 1, copies, copies+1). Writes results/load_<time>/."""
    import csv
    import datetime
    import statistics

    import sim_user

    here = Path(__file__).parent
    allsc = {s["id"]: s for s in json.loads((here / "data" / "sim_scenarios.json").read_text())["scenarios"]}
    sc = allsc[scenario]
    tts = make_tts.remote(sim_user.needed_lines([sc]))
    clips = {p.stem: p.read_bytes() for p in (here / "data" / "clips").glob("*.mp4")
             if p.stem in ("listening", "talking")}
    out = here / "results" / datetime.datetime.now().strftime("load_%Y%m%d_%H%M%S")
    out.mkdir(parents=True, exist_ok=True)

    table = []
    for pair in gpus.split(","):
        gpu, spec = pair.split(":")
        shared = int(spec[1:]) if spec.startswith("s") else 0          # "s4" = one copy shared by 4
        copies = 1 if shared else int(spec)
        cap = shared or copies
        levels = [int(x) for x in users.split(",") if int(x) <= cap] if users else sorted({1, max(1, cap // 2), cap})
        label = f"1 model copy shared by up to {shared} users" if shared else \
            f"{copies} model cop{'y' if copies == 1 else 'ies'}"
        print(f"\n##### {gpu}: {label}, users at once: {levels} #####")
        try:
            r = loadtest.with_options(gpu=gpu).remote(sc, tts, clips, copies, levels, shared)
        except Exception as e:
            print(f"{gpu} failed: {e!r}")
            table.append({"gpu": gpu, "copies_asked": copies, "error": repr(e)})
            continue
        (out / f"{gpu}_{spec}.json").write_text(json.dumps(r, indent=1))
        price = GPU_PRICE_PER_HOUR.get(gpu)
        for level in levels:
            ss = [x for x in r["sessions"] if x["level"] == level and not x.get("error")]
            ok = [x for x in ss if (x.get("queue_wait_s") or 0) < 5]          # got a model right away
            g = [x["reply_gap_median_s"] for x in ok if x.get("reply_gap_median_s") is not None]
            st = [x["step_time_median_s"] for x in ok if x.get("step_time_median_s") is not None]
            p95 = [x["step_time_p95_s"] for x in ok if x.get("step_time_p95_s") is not None]
            util = [x["gpu_util"] for x in r["gpu"] if x["level"] == level]
            served = len(ok)
            table.append({
                "gpu": gpu, "setup": label, "gpu_mem_loaded_gb": r["memory"][-1]["gpu_mem_gb"],
                "gpu_mem_peak_gb": r.get("gpu_mem_peak_gb"),
                "gpu_total_gb": r["gpu_total_gb"], "users_at_once": level, "served_right_away": served,
                "waited_in_queue": len(ss) - served, "errors": level - len(ss),
                "reply_gap_median_s": round(statistics.median(g), 2) if g else None,
                "step_time_median_s": round(statistics.median(st), 2) if st else None,
                "step_time_p95_s": round(max(p95), 2) if p95 else None,
                "server_step_ms_median": _med([x.get("server_step_ms_median") for x in ok]),
                "server_step_ms_p95": max([x["server_step_ms_p95"] for x in ok if x.get("server_step_ms_p95")], default=None),
                "stutters": sum(x.get("stutters", 0) for x in ok),
                "gpu_util_avg_pct": round(statistics.mean(util)) if util else None,
                "gpu_price_per_hr": price,
                "cost_per_user_hour": round(price / served, 2) if price and served else None,
            })
    cols = list(dict.fromkeys(k for row in table for k in row))
    with open(out / "load_summary.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=cols)
        w.writeheader()
        w.writerows(table)
    print(f"\nDone. Results in {out}")
    print((out / "load_summary.csv").read_text())


@app.local_entrypoint()
def sim(ids: str = "", fix: str = "both", sets: str = "", repeats: int = 1, prompt_file: str = ""):
    """ids: comma list of scenario IDs. sets: comma list (Representative, Challenge, Adversarial,
    Safety, Regression). repeats: run each scenario N times. Runs one GPU batch per set and saves
    each batch as soon as it finishes."""
    import csv
    import datetime
    import io

    import sim_user

    here = Path(__file__).parent
    scen = json.loads((here / "data" / "sim_scenarios.json").read_text())["scenarios"]
    scen = [s for s in scen if not s.get("skip")]
    if ids:
        keep = {x.strip() for x in ids.split(",")}
        scen = [s for s in scen if s["id"] in keep]
    if sets:
        keep = {x.strip().lower() for x in sets.split(",")}
        scen = [s for s in scen if s.get("set", "").lower() in keep]
    if not scen:
        raise SystemExit("No scenarios matched.")
    if prompt_file:   # run every chosen scenario with this system prompt instead of the demo's default
        pf = Path(prompt_file)
        pf = pf if pf.is_absolute() else here / pf
        text = pf.read_text().strip()
        scen = [{**s, "system_prompt": text} for s in scen]
        print(f"Using system prompt from {pf.name} ({len(text.split())} words).")
    lines = sim_user.needed_lines(scen)
    print(f"Making {len(lines)} voice lines (cached after the first time)...")
    tts = make_tts.remote(lines)

    clips = {p.stem: p.read_bytes() for p in sorted((here / "data" / "clips").glob("*.mp4"))}
    person = here / "data" / "person.mp4"
    if person.exists():
        clips.setdefault("listening", person.read_bytes())
        clips.setdefault("talking", person.read_bytes())
    print("Camera clips:", ", ".join(clips) or "none (plain frames)")
    modes = {"both": [False, True], "off": [False], "on": [True]}[fix]

    out = here / "results" / (datetime.datetime.now().strftime("sim_%Y%m%d_%H%M%S") + ("_prompt" if prompt_file else ""))
    batches = {}
    for s in scen:
        batches.setdefault(s.get("set", "Other"), []).append(s)
    all_rows = []
    for set_name, group in batches.items():
        print(f"\n=== {set_name}: {len(group)} scenarios x {repeats} run(s) (about 1 min each) ===")
        files = simulate.remote(group, tts, clips, modes, repeats)
        for rel, data in files.items():
            p = out / (f"{set_name}_summary.csv" if rel == "summary.csv" else rel)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(data)
        all_rows += list(csv.DictReader(io.StringIO(files["summary.csv"].decode())))
        print(f"Saved {set_name} to {out}")
    if all_rows:
        with open(out / "summary.csv", "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(all_rows[0].keys()))
            w.writeheader()
            w.writerows(all_rows)
    print(f"\nDone. Results in {out}")
    print((out / "summary.csv").read_text())


# ---------------------------------------------------------------------------------------------
# SGLang-Omni: a serving engine that batches many full-duplex MiniCPM-o conversations on one GPU.
# Docs: https://sgl-project.github.io/sglang-omni/developer_reference/full_duplex_guide.html
SGO_COMMIT = "e201a91b96d6120803f39ba2fc6e8cd76cc05eb8"     # sglang-omni main, Dec 20 2026
sgo_image = (
    modal.Image.from_registry("zhaochenyang20/sglang-omni:dev")   # their CUDA image (UCX, SGLang, FlashInfer)
    .entrypoint([])
    .run_commands(
        f"git clone https://github.com/sgl-project/sglang-omni.git /sgo && cd /sgo && git checkout {SGO_COMMIT}",
        "cd /sgo && python3 -m pip install --no-deps --no-build-isolation -e .",
        "python3 -m pip install 'websockets>=13'",
    )
    .env({"PYTHONUNBUFFERED": "1"})
    .add_local_python_source("sim_user")
)


@app.function(image=image, timeout=20 * MINUTES)
def clip_frames(clips: dict) -> dict:
    """Camera frames (1 per second) from the webcam clips, made where ffmpeg is installed."""
    cams = {name: _jpeg_frames(data, "gray") for name, data in clips.items()}
    cams["any"] = cams.get("listening") or _jpeg_frames(None, "gray")
    return cams


@app.function(image=sgo_image, gpu="H100", volumes={"/models": weights}, timeout=120 * MINUTES, max_containers=1)
def sgo_loadtest(scenario: dict, tts: dict, cams: dict, levels: list, max_sessions: int, mps: str = "auto",
                 extra_flags: str = "", repeat: int = 1, stagger_s: float = 0.7) -> dict:
    """Start SGLang-Omni with MiniCPM-o's full-duplex variant, then run `level` users at once."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    import sim_user

    cmd = ["python3", "-m", "sglang_omni.cli", "serve", "--model-path", MODEL_DIR, "--variant", "session",
           "--enable-realtime", "--port", "8000", "--max_sessions", str(max_sessions), "--mps", mps]
    cmd += extra_flags.split() if extra_flags else []
    print("Starting:", " ".join(cmd))
    t = time.time()
    proc = subprocess.Popen(cmd, cwd="/sgo")
    ready = False
    while time.time() - t < 45 * MINUTES and proc.poll() is None:
        try:
            with urllib.request.urlopen("http://127.0.0.1:8000/v1/realtime/capabilities", timeout=5) as r:
                if json.loads(r.read()).get("native_full_duplex"):
                    ready = True
                    break
        except Exception:
            pass
        time.sleep(5)
    if not ready:
        raise RuntimeError(f"SGLang-Omni did not start (exit code {proc.poll()}); see logs above.")
    startup_s = round(time.time() - t)
    _, mem_idle, total_gb = _gpu_sample()
    print(f"SGLang-Omni ready in {startup_s} s; GPU memory {mem_idle:.1f} of {total_gb:.1f} GB")

    url = "ws://127.0.0.1:8000/v1/realtime"
    try:                                          # warm-up
        sim_user.run_scenario({**scenario, "steps": scenario["steps"][:3] + [{"end": 1}]}, tts, cams, "", False,
                              url=url, proto="sglang")
    except Exception as e:
        print("warm-up failed:", e)

    if repeat > 1:                                # the same questions again, so every user stays on longer
        body = [st for st in scenario["steps"] if "end" not in st]
        scenario = {**scenario, "steps": body * repeat + [{"end": 2}]}
    rows, gpu_rows = [], []
    for level in levels:
        print(f"\n=== {level} user(s) at once on SGLang-Omni (max_sessions {max_sessions}) ===")
        stop = threading.Event()

        def sampler():
            while not stop.is_set():
                u, m, _ = _gpu_sample()
                gpu_rows.append({"level": level, "gpu_util": u, "gpu_mem_gb": round(m, 1)})
                time.sleep(1)

        th = threading.Thread(target=sampler, daemon=True)
        th.start()

        def one(i):
            time.sleep(i * stagger_s)
            sc = {**scenario, "id": f"L{level}-U{i + 1}", "queue_timeout": 120}
            t0 = time.time()
            try:
                m, text, _, _ = sim_user.run_scenario(sc, tts, cams, "", False, url=url, proto="sglang")
                m.pop("cut_ins", None)
                return {**m, "level": level, "user": i + 1, "wall_s": round(time.time() - t0, 1),
                        "transcript": text}
            except Exception as e:
                return {"id": sc["id"], "level": level, "user": i + 1, "error": repr(e)}

        with ThreadPoolExecutor(max_workers=level) as ex:
            res = list(ex.map(one, range(level)))
        stop.set()
        th.join()
        for r in res:
            print({k: r.get(k) for k in ("id", "reply_gap_median_s", "step_time_median_s", "step_time_p95_s",
                                         "steps_answered", "stutters", "model_turns", "error")})
        rows += res
    proc.terminate()
    return {"engine": "sglang-omni", "commit": SGO_COMMIT, "max_sessions": max_sessions, "mps": mps,
            "startup_s": startup_s, "gpu_mem_idle_gb": round(mem_idle, 1), "gpu_total_gb": round(total_gb, 1),
            "gpu_mem_peak_gb": max((g["gpu_mem_gb"] for g in gpu_rows), default=None),
            "sessions": rows, "gpu": gpu_rows}


@app.local_entrypoint()
def sgload(users: str = "1,2,4,8", max_sessions: int = 8, gpu: str = "H100", mps: str = "auto",
           scenario: str = "REG-18", flags: str = "", repeat: int = 1, stagger: float = 0.7):
    """Load test on SGLang-Omni (batched serving). Writes results/sglang_<time>/."""
    import csv
    import datetime
    import statistics

    import sim_user

    here = Path(__file__).parent
    allsc = {s["id"]: s for s in json.loads((here / "data" / "sim_scenarios.json").read_text())["scenarios"]}
    sc = allsc[scenario]
    levels = [int(x) for x in users.split(",") if int(x) <= max_sessions]
    tts = make_tts.remote(sim_user.needed_lines([sc]))
    clips = {p.stem: p.read_bytes() for p in (here / "data" / "clips").glob("*.mp4") if p.stem in ("listening", "talking")}
    cams = clip_frames.remote(clips)
    out = here / "results" / datetime.datetime.now().strftime("sglang_%Y%m%d_%H%M%S")
    out.mkdir(parents=True, exist_ok=True)
    print(f"SGLang-Omni on {gpu}, max_sessions {max_sessions}, users at once: {levels}")
    r = sgo_loadtest.with_options(gpu=gpu).remote(sc, tts, cams, levels, max_sessions, mps, flags, repeat, stagger)
    (out / "sglang_run.json").write_text(json.dumps({k: v for k, v in r.items()}, indent=1))
    price = GPU_PRICE_PER_HOUR.get(gpu)
    table = []
    for level in levels:
        ss = [x for x in r["sessions"] if x["level"] == level and not x.get("error")]
        g = [x["reply_gap_median_s"] for x in ss if x.get("reply_gap_median_s") is not None]
        st = [x["step_time_median_s"] for x in ss if x.get("step_time_median_s") is not None]
        p95 = [x["step_time_p95_s"] for x in ss if x.get("step_time_p95_s") is not None]
        util = [x["gpu_util"] for x in r["gpu"] if x["level"] == level]
        mem = [x["gpu_mem_gb"] for x in r["gpu"] if x["level"] == level]
        spans = [(x["t_start"], x["t_end"]) for x in ss if x.get("t_start")]
        mean_open = None
        if spans:                                  # average users connected over the level
            lo, hi = min(a for a, _ in spans), max(b for _, b in spans)
            mean_open = round(sum(b - a for a, b in spans) / max(hi - lo, 1e-9), 1)
        tot = sum(x.get("steps_total", 0) for x in ss)
        late_steps = sum(x.get("steps_over_1s", 0) for x in ss)
        p99 = [x["step_time_p99_s"] for x in ss if x.get("step_time_p99_s") is not None]
        table.append({
            "engine": "sglang-omni", "gpu": gpu, "users_at_once": level, "mean_users_connected": mean_open,
            "minutes_per_user": round(statistics.median([(b - a) / 60 for a, b in spans]), 1) if spans else None,
            "steps_late_pct": round(100 * late_steps / tot, 2) if tot else None,
            "step_time_p99_worst_s": round(max(p99), 2) if p99 else None,
            "sessions_ok": len(ss),
            "errors": level - len(ss),
            "reply_gap_median_s": round(statistics.median(g), 2) if g else None,
            "step_time_median_s": round(statistics.median(st), 2) if st else None,
            "step_time_p95_worst_s": round(max(p95), 2) if p95 else None,
            "stutters": sum(x.get("stutters", 0) for x in ss),
            "model_turns": sum(x.get("model_turns", 0) for x in ss),
            "gpu_util_avg_pct": round(statistics.mean(util)) if util else None,
            "gpu_mem_peak_gb": max(mem) if mem else None,
            "gpu_price_per_hr": price,
            "cost_per_user_hour": round(price / len(ss), 2) if price and ss else None,
        })
    with open(out / "sglang_summary.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(table[0].keys()))
        w.writeheader()
        w.writerows(table)
    with open(out / "transcripts.txt", "w") as f:
        for x in r["sessions"]:
            f.write(f"=== {x['id']}\n{x.get('transcript') or x.get('error')}\n\n")
    print(f"\nStartup {r['startup_s']} s; idle GPU memory {r['gpu_mem_idle_gb']} GB of {r['gpu_total_gb']} GB")
    print(f"Done. Results in {out}")
    print((out / "sglang_summary.csv").read_text())
