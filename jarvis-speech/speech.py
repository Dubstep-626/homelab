"""Jarvis speech service: speech-to-text (faster-whisper), text-to-speech (Piper) and speaker verification.

POST /stt              body = WAV  -> {"text", "no_speech", "logprob"}   (no_speech: highest per-segment
                                      no-speech probability; logprob: mean avg_logprob)
POST /tts              json = {"text"} -> audio/wav                       (ENABLE_PIPER=1)
GET  /speaker                      -> {"enrolled", "samples"}             (ENABLE_SPEAKER=1)
POST /speaker/enroll   body = WAV  -> {"samples"}      adds one sample of Mitch's voice
POST /speaker/verify   body = WAV  -> {"score", "enrolled", "samples"}   cosine similarity to his profile
POST /speaker/reset                -> {"samples": 0}
POST /turn             body = WAV  -> {"prob", "complete", "ms"}          (ENABLE_TURN=1) Smart Turn v3.2:
                                      has the speaker finished their turn? (prosody, not words)
GET  /health                       -> {"ready": bool}

The same code runs two ways:
  M920q (CPU):  small.en int8 + Piper + speaker verification (the fallback and the voice profile)
  vult (GPU):   a large Whisper on the 4070 Super, STT only (Dockerfile.gpu, host/x570/stt-run.sh)
Models download on first start into /models (a named volume), then load from disk.
"""
import asyncio
import logging
import os
import pathlib
import subprocess
import tempfile
import wave

import numpy as np

import aiohttp
from aiohttp import web
from faster_whisper import WhisperModel

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("speech")

MODELS = pathlib.Path("/models")
WHISPER_MODEL = os.getenv("WHISPER_MODEL", "small.en")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "cpu")
WHISPER_COMPUTE = os.getenv("WHISPER_COMPUTE", "int8" if WHISPER_DEVICE == "cpu" else "float16")
BEAM = int(os.getenv("WHISPER_BEAM", "1" if WHISPER_DEVICE == "cpu" else "5"))
ENABLE_PIPER = os.getenv("ENABLE_PIPER", "1") == "1"
ENABLE_SPEAKER = os.getenv("ENABLE_SPEAKER", "0") == "1"
SPEAKER_DIR = MODELS / "speaker"
MAX_SAMPLES = int(os.getenv("SPEAKER_MAX_SAMPLES", "80"))
TOPK = int(os.getenv("SPEAKER_TOPK", "3"))
PIPER_VOICE = os.getenv("PIPER_VOICE", "en_GB-alan-medium")
# Smart Turn (pipecat-ai/smart-turn-v3): Whisper-tiny encoder + classifier, int8 ONNX, ~8 MB, CPU.
ENABLE_TURN = os.getenv("ENABLE_TURN", "0") == "1"
TURN_MODEL = os.getenv("TURN_MODEL", "smart-turn-v3.2-cpu.onnx")
TURN_THRESHOLD = float(os.getenv("TURN_THRESHOLD", "0.5"))
TURN_THREADS = int(os.getenv("TURN_THREADS", "2"))
# Bias recognition toward lab vocabulary.
HINT = os.getenv("WHISPER_HINT", "Jarvis, Proxmox, T430, X570, deus-vult, NetBox, NAS, DXP2800, M920q, iDRAC, AdGuard, n8n, Ollama.")

state = {"whisper": None, "voice": None, "spk": None, "samples": None, "turn": None, "turn_fe": None}


def piper_url(voice: str, ext: str) -> str:
    lang_region, name, quality = voice.split("-")
    lang = lang_region.split("_")[0]
    return (f"https://huggingface.co/rhasspy/piper-voices/resolve/main/"
            f"{lang}/{lang_region}/{name}/{quality}/{voice}{ext}")


async def fetch_voice() -> pathlib.Path:
    d = MODELS / "piper"
    d.mkdir(parents=True, exist_ok=True)
    onnx = d / f"{PIPER_VOICE}.onnx"
    async with aiohttp.ClientSession() as s:
        for ext in (".onnx", ".onnx.json"):
            dest = d / f"{PIPER_VOICE}{ext}"
            if dest.exists() and dest.stat().st_size > 0:
                continue
            log.info("downloading piper voice %s%s", PIPER_VOICE, ext)
            async with s.get(piper_url(PIPER_VOICE, ext), timeout=aiohttp.ClientTimeout(total=600)) as r:
                r.raise_for_status()
                tmp = dest.with_suffix(dest.suffix + ".part")
                with open(tmp, "wb") as f:
                    async for chunk in r.content.iter_chunked(1 << 16):
                        f.write(chunk)
                tmp.rename(dest)
    return onnx


async def fetch_turn_model() -> pathlib.Path:
    d = MODELS / "smart-turn"
    d.mkdir(parents=True, exist_ok=True)
    dest = d / TURN_MODEL
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    url = f"https://huggingface.co/pipecat-ai/smart-turn-v3/resolve/main/{TURN_MODEL}"
    log.info("downloading smart turn model %s", TURN_MODEL)
    async with aiohttp.ClientSession() as s:
        async with s.get(url, timeout=aiohttp.ClientTimeout(total=300)) as r:
            r.raise_for_status()
            tmp = dest.with_suffix(".part")
            with open(tmp, "wb") as f:
                async for chunk in r.content.iter_chunked(1 << 16):
                    f.write(chunk)
            tmp.rename(dest)
    return dest


def load_turn(path: pathlib.Path):
    import onnxruntime as ort                              # only the M920q image has these
    from transformers import WhisperFeatureExtractor
    so = ort.SessionOptions()
    so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    so.inter_op_num_threads = 1
    so.intra_op_num_threads = TURN_THREADS
    so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    return ort.InferenceSession(str(path), sess_options=so), WhisperFeatureExtractor(chunk_length=8)


def predict_turn(path: str) -> float:
    """Probability the turn is complete. Same preprocessing as pipecat's inference.py: last 8 s of 16 kHz
    audio, zero-padded at the START, Whisper log-mel with do_normalize."""
    a = load_wav_16k(path)
    n = 8 * 16000
    a = a[-n:] if len(a) > n else np.pad(a, (n - len(a), 0))
    feats = state["turn_fe"](a, sampling_rate=16000, return_tensors="np", padding="max_length",
                             max_length=n, truncation=True, do_normalize=True).input_features
    out = state["turn"].run(None, {"input_features": feats.astype(np.float32)})
    return float(out[0].reshape(-1)[0])


def load_whisper() -> WhisperModel:
    log.info("loading whisper %s (downloads on first run)", WHISPER_MODEL)
    return WhisperModel(WHISPER_MODEL, device=WHISPER_DEVICE, compute_type=WHISPER_COMPUTE,
                        download_root=str(MODELS / "whisper"))


def load_wav_16k(path: str) -> np.ndarray:
    """Decode our own 16-bit PCM WAV to 16 kHz mono float32 (no PyAV needed)."""
    with wave.open(path, "rb") as w:
        ch, rate = w.getnchannels(), w.getframerate()
        raw = w.readframes(w.getnframes())
    a = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    if rate == 48000:
        n = len(a) // 3 * 3
        a = a[:n].reshape(-1, 3).mean(axis=1)
    elif rate != 16000:
        idx = np.linspace(0, len(a) - 1, int(len(a) * 16000 / rate))
        a = np.interp(idx, np.arange(len(a)), a)
    return a.astype(np.float32)


def transcribe(path: str) -> dict:
    segs, _info = state["whisper"].transcribe(load_wav_16k(path), language="en", beam_size=BEAM,
                                              vad_filter=True, initial_prompt=HINT,
                                              condition_on_previous_text=False, word_timestamps=True)
    segs = list(segs)
    # per-word timings let jarvis-voice drop words spoken in windows that aren't Mitch's voice
    words = [{"s": round(w.start, 2), "e": round(w.end, 2), "w": w.word} for s in segs for w in (s.words or [])]
    return {"text": " ".join(s.text.strip() for s in segs).strip(), "words": words,
            "no_speech": round(max((s.no_speech_prob for s in segs), default=1.0), 3),
            "logprob": round(sum(s.avg_logprob for s in segs) / len(segs), 3) if segs else -9.0}


# ---------- speaker verification (ECAPA-TDNN, CPU; M920q image only) ----------
def load_speaker():
    from speechbrain.inference.speaker import EncoderClassifier
    log.info("loading speaker model (downloads on first run)")
    return EncoderClassifier.from_hparams(source="speechbrain/spkrec-ecapa-voxceleb",
                                          savedir=str(SPEAKER_DIR / "ecapa"), run_opts={"device": "cpu"})


def _embed_array(a: np.ndarray) -> np.ndarray:
    import torch
    with torch.no_grad():
        e = state["spk"].encode_batch(torch.from_numpy(a).unsqueeze(0)).squeeze().numpy()
    return e / (np.linalg.norm(e) + 1e-9)


def embed(path: str) -> np.ndarray:
    return _embed_array(load_wav_16k(path))


def embed_windows(path: str, win: float = 2.0, hop: float = 1.0) -> list:
    """[(start_s, end_s, embedding)]: the whole clip first, then 2 s windows. A clip where someone else
    talks first and Mitch asks at the end still has windows that are purely his voice."""
    a = load_wav_16k(path)
    out = [(0.0, len(a) / 16000, _embed_array(a))]
    w, h = int(win * 16000), int(hop * 16000)
    if len(a) > 3 * 16000:
        for off in range(0, len(a) - w + 1, h):
            seg = a[off:off + w]
            if np.sqrt(np.mean(seg ** 2)) > 0.003:   # skip near-silent windows
                out.append((off / 16000, (off + w) / 16000, _embed_array(seg)))
    return out


def samples_file() -> pathlib.Path:
    return SPEAKER_DIR / "owner_samples.npy"


def load_samples() -> np.ndarray:
    f = samples_file()
    return np.load(f) if f.exists() else np.zeros((0, 192), dtype=np.float32)


def profile():
    s = state["samples"]
    if s is None or len(s) < 4:
        return None
    m = s.mean(axis=0)
    return m / (np.linalg.norm(m) + 1e-9)


def synthesize(text: str) -> bytes:
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        out = f.name
    try:
        subprocess.run(["piper", "-m", str(state["voice"]), "-f", out],
                       input=text.encode(), check=True, capture_output=True, timeout=90)
        with open(out, "rb") as f:
            return f.read()
    finally:
        try:
            os.unlink(out)
        except OSError:
            pass


async def health(_req):
    ready = bool(state["whisper"]) and (state["voice"] is not None or not ENABLE_PIPER)
    return web.json_response({"ready": ready, "model": WHISPER_MODEL, "device": WHISPER_DEVICE,
                              "speaker": ENABLE_SPEAKER and state["spk"] is not None,
                              "turn": ENABLE_TURN and state["turn"] is not None})


async def _body_to_file(req) -> str:
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        f.write(await req.read())
        return f.name


async def speaker_status(_req):
    n = 0 if state["samples"] is None else len(state["samples"])
    return web.json_response({"enabled": ENABLE_SPEAKER, "ready": state["spk"] is not None,
                              "enrolled": profile() is not None, "samples": n})


async def speaker_enroll(req):
    if state["spk"] is None:
        return web.json_response({"error": "speaker model not loaded"}, status=503)
    path = await _body_to_file(req)
    try:
        e = await asyncio.get_running_loop().run_in_executor(None, embed, path)
    finally:
        os.unlink(path)
    SPEAKER_DIR.mkdir(parents=True, exist_ok=True)
    state["samples"] = np.vstack([state["samples"], e[None, :].astype(np.float32)])[-MAX_SAMPLES:]
    np.save(samples_file(), state["samples"])
    log.info("speaker: enrolled sample %d", len(state["samples"]))
    return web.json_response({"samples": len(state["samples"]), "enrolled": profile() is not None})


async def speaker_verify(req):
    prof = profile() if state["spk"] is not None else None
    if prof is None:
        n = 0 if state["samples"] is None else len(state["samples"])
        return web.json_response({"score": None, "enrolled": False, "samples": n})
    path = await _body_to_file(req)
    try:
        embs = await asyncio.get_running_loop().run_in_executor(None, embed_windows, path)
    finally:
        os.unlink(path)

    def topk(e):
        sims = state["samples"] @ e
        k = min(TOPK, len(sims))
        return float(np.sort(sims)[-k:].mean())
    # Best window wins (mixed clips), scored against the TOPK most similar samples
    scores = [topk(e) for _s, _e, e in embs]
    best = int(np.argmax(scores))
    score, e = round(scores[best], 3), embs[best][2]
    centroid = round(float(np.dot(e, prof)), 3)
    log.info("speaker: score %.3f (best of %d windows, whole clip %.3f), centroid %.3f", score, len(embs), scores[0], centroid)
    return web.json_response({"score": score, "whole": round(scores[0], 3), "centroid": centroid,
                              "windows": [{"s": round(s, 2), "e": round(t, 2), "score": round(sc, 3)}
                                          for (s, t, _e), sc in list(zip(embs, scores))[1:]],
                              "enrolled": True, "samples": len(state["samples"])})


async def speaker_reset(_req):
    state["samples"] = np.zeros((0, 192), dtype=np.float32)
    try:
        samples_file().unlink()
    except OSError:
        pass
    log.info("speaker: profile reset")
    return web.json_response({"samples": 0})


async def stt(req):
    if not state["whisper"]:
        return web.json_response({"error": "whisper still loading"}, status=503)
    path = await _body_to_file(req)
    try:
        res = await asyncio.get_running_loop().run_in_executor(None, transcribe, path)
    finally:
        os.unlink(path)
    log.info("stt: %r (no_speech %.2f, logprob %.2f)", res["text"], res["no_speech"], res["logprob"])
    return web.json_response(res)


async def turn(req):
    if state["turn"] is None:
        return web.json_response({"error": "smart turn disabled" if not ENABLE_TURN else "smart turn still loading"},
                                 status=503)
    path = await _body_to_file(req)
    loop = asyncio.get_running_loop()
    t0 = loop.time()
    try:
        prob = await loop.run_in_executor(None, predict_turn, path)
    finally:
        os.unlink(path)
    ms = round((loop.time() - t0) * 1000)
    log.info("turn: p(complete) %.2f in %d ms", prob, ms)
    return web.json_response({"prob": round(prob, 3), "complete": prob >= TURN_THRESHOLD, "ms": ms})


async def tts(req):
    if not state["voice"]:
        return web.json_response({"error": "piper disabled" if not ENABLE_PIPER else "piper voice still loading"}, status=503)
    text = str((await req.json()).get("text", "")).strip()
    if not text:
        return web.json_response({"error": "empty text"}, status=400)
    try:
        wav = await asyncio.get_running_loop().run_in_executor(None, synthesize, text[:1500])
    except subprocess.CalledProcessError as e:
        log.error("piper failed: %s", e.stderr.decode(errors="replace")[-500:])
        return web.json_response({"error": "piper failed"}, status=500)
    return web.Response(body=wav, content_type="audio/wav")


async def on_startup(_app):
    async def load():
        loop = asyncio.get_running_loop()
        try:
            if ENABLE_PIPER:
                state["voice"] = await fetch_voice()
                log.info("piper voice ready: %s", state["voice"])
            state["whisper"] = await loop.run_in_executor(None, load_whisper)
            log.info("whisper ready: %s on %s (%s, beam %d)", WHISPER_MODEL, WHISPER_DEVICE, WHISPER_COMPUTE, BEAM)
        except Exception:
            log.exception("model load failed")
        if ENABLE_TURN:
            try:
                path = await fetch_turn_model()
                state["turn"], state["turn_fe"] = await loop.run_in_executor(None, load_turn, path)
                log.info("smart turn ready: %s (threshold %.2f)", path.name, TURN_THRESHOLD)
            except Exception:
                log.exception("smart turn load failed (/turn off; jarvis-voice falls back to silence only)")
        if ENABLE_SPEAKER:
            try:
                state["samples"] = load_samples()
                state["spk"] = await loop.run_in_executor(None, load_speaker)
                log.info("speaker model ready (%d enrolled samples)", len(state["samples"]))
            except Exception:
                log.exception("speaker model load failed (verification off)")
    asyncio.create_task(load())


app = web.Application(client_max_size=50 * 1024 * 1024)
app.router.add_get("/health", health)
app.router.add_post("/stt", stt)
app.router.add_post("/tts", tts)
app.router.add_get("/speaker", speaker_status)
app.router.add_post("/speaker/enroll", speaker_enroll)
app.router.add_post("/speaker/verify", speaker_verify)
app.router.add_post("/speaker/reset", speaker_reset)
app.router.add_post("/turn", turn)
app.on_startup.append(on_startup)

if __name__ == "__main__":
    web.run_app(app, host="0.0.0.0", port=8000)
