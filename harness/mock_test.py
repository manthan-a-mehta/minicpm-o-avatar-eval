"""Fake model server speaking the demo's protocol, to test sim_user.py without a GPU.

Behaviour: listens until the user has been quiet for 1 chunk after speaking, then
"talks" for 6 chunks (1 s of 24 kHz audio + a few words each). Ignores
interruptions unless force_listen is set (like the real model seems to).
"""
import asyncio, base64, json, sys
import numpy as np
from websockets.asyncio.server import serve

sys.path.insert(0, ".")
import sim_user


async def handler(ws):
    async for raw in ws:
        m = json.loads(raw)
        if m["type"] == "session.init":
            assert m["payload"]["ref_audio_base64"]
            await ws.send(json.dumps({"type": "session.created", "session_id": "x"}))
            break
    heard, quiet, talking = False, 0, 0
    seq = []
    async for raw in ws:
        m = json.loads(raw)
        a = np.frombuffer(base64.b64decode(m["input"]["audio"]), np.float32)
        assert len(a) == 16000 and len(m["input"]["video_frames"]) == 1
        seq.append(m["input"]["video_frames"][0]); print('camera:', ' '.join(seq), flush=True) if len(seq) % 10 == 0 else None
        loud = float(np.abs(a).max()) > 0.05
        if m["input"].get("force_listen"):
            talking = 0
        if loud:
            heard, quiet = True, 0
        else:
            quiet += 1
        if talking == 0 and heard and quiet >= 1:
            talking, heard = 6, False
        if talking > 0:
            talking -= 1
            await ws.send(json.dumps({"type": "response.output.delta", "kind": "text", "text": "word word word "}))
            await ws.send(json.dumps({"type": "response.output.delta", "kind": "audio",
                                      "audio": base64.b64encode((0.1*np.ones(24000, np.float32)).tobytes()).decode()}))
        else:
            await ws.send(json.dumps({"type": "response.output.delta", "kind": "listen"}))


def fake_tts(scen):
    out = {}
    for v, text in sim_user.needed_lines(scen):
        n = int(16000 * (0.4 + 0.06 * len(text)))
        out[f"{v}|{text}"] = (0.3 * np.sin(np.arange(n) / 10)).astype(np.float32).tobytes()
    return out


def jpg(c):
    import io
    from PIL import Image
    b = io.BytesIO(); Image.new("RGB", (640, 360), c).save(b, "JPEG")
    return base64.b64encode(b.getvalue()).decode()


async def main(ids, fix):
    scen = [s for s in json.load(open("sim_scenarios.json"))["scenarios"] if s["id"] in ids]
    tts = fake_tts(scen)
    global CAMS
    CAMS = {k: [jpg(c)] * n for k, c, n in [("listening", "gray", 1), ("talking", "blue", 1), ("leaving", "red", 4),
            ("empty", "black", 1), ("returning", "green", 4), ("objects", "cyan", 30), ("group", "orange", 20),
            ("moods", "pink", 25), ("distracted", "purple", 30), ("any", "white", 1)]}
    async with serve(handler, "127.0.0.1", 8765, max_size=None):
        loop = asyncio.get_running_loop()
        for sc in scen:
            m, text, wav, ev = await loop.run_in_executor(None, lambda: sim_user.run_scenario(
                sc, tts, CAMS, "CCCC", fix, url="ws://127.0.0.1:8765/v1/realtime"))
            print(json.dumps(m))
            print(text)
            print("wav bytes", len(wav), "events", len(ev))

if __name__ == "__main__":
    asyncio.run(main(sys.argv[1].split(","), sys.argv[2] == "fix"))
