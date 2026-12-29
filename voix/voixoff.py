"""Voix off de la vidéo Google Play, avec la voix réaliste de l'appli (Supertonic 3 via sherpa-onnx)."""
import os
import sys
import urllib.request
import wave

import numpy as np
import sherpa_onnx

BASE = "https://gruty67ty-sudo.github.io/CoachDrive-cartes/voix/fr-1/"
FILES = ["duration_predictor.int8.onnx", "text_encoder.int8.onnx", "vector_estimator.int8.onnx",
         "vocoder.int8.onnx", "tts.json", "unicode_indexer.bin", "voice.bin"]
os.makedirs("m", exist_ok=True)
os.makedirs("voixoff", exist_ok=True)
for f in FILES:
    if not os.path.exists("m/" + f):
        urllib.request.urlretrieve(BASE + f, "m/" + f)

cfg = sherpa_onnx.OfflineTtsConfig(model=sherpa_onnx.OfflineTtsModelConfig(
    supertonic=sherpa_onnx.OfflineTtsSupertonicModelConfig(
        duration_predictor="m/duration_predictor.int8.onnx", text_encoder="m/text_encoder.int8.onnx",
        vector_estimator="m/vector_estimator.int8.onnx", vocoder="m/vocoder.int8.onnx",
        tts_json="m/tts.json", unicode_indexer="m/unicode_indexer.bin", voice_style="m/voice.bin"),
    num_threads=4))
tts = sherpa_onnx.OfflineTts(cfg)
lines = [l.strip() for l in open("voix/voixoff.txt", encoding="utf-8") if l.strip()]
for sid in [int(s) for s in sys.argv[1:]] or [0, 5]:
    for i, t in enumerate(lines):
        try:
            g = sherpa_onnx.GenerationConfig()
            g.sid = sid
            g.speed = 1.0
            g.extra = {"lang": "fr"}
            a = tts.generate(t, g)
        except Exception as e:
            print("generate(config) indisponible :", e)
            a = tts.generate(t, sid=sid, speed=1.0)
        s = np.clip(np.array(a.samples), -1, 1)
        with wave.open(f"voixoff/v{sid}_{i}.wav", "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(a.sample_rate)
            w.writeframes((s * 32767).astype(np.int16).tobytes())
        print(sid, i, round(len(s) / a.sample_rate, 2), "s", flush=True)
