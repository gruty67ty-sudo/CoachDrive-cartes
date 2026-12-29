"""Voix off de la vidéo Google Play, avec la voix réaliste de l'appli (Supertonic 3 via sherpa-onnx).
Usage : voixoff.py <vitesse> <voix...>  (voix 0-4 femmes, 5-9 hommes)
Produit voixoff/v<voix>_<ligne>.wav et un échantillon par voix (voixoff/ecoute_v<voix>.mp3).
"""
import os
import subprocess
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
print("GenerationConfig :", [a for a in dir(sherpa_onnx.GenerationConfig()) if not a.startswith("_")], flush=True)

speed = float(sys.argv[1]) if len(sys.argv) > 1 else 1.1
pre = os.environ.get("PREFIXE", "v")
voices = [int(s) for s in sys.argv[2:]] or list(range(10))
lines = [l.strip() for l in open("voix/" + os.environ.get("TEXTE", "voixoff.txt"), encoding="utf-8") if l.strip()]
for sid in voices:
    parts = []
    for i, t in enumerate(lines):
        g = sherpa_onnx.GenerationConfig()
        g.sid = sid
        g.speed = speed
        g.extra = {"lang": "fr"}
        # Plus d'étapes = voix plus naturelle ; silences un peu plus courts = plus dynamique
        g.num_steps = int(os.environ.get("NUM_STEPS", "16"))
        g.silence_scale = float(os.environ.get("SILENCE", "0.8"))
        a = tts.generate(t, g)
        s = np.clip(np.array(a.samples), -1, 1)
        name = f"voixoff/{pre}{sid}_{i}.wav"
        with wave.open(name, "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(a.sample_rate)
            w.writeframes((s * 32767).astype(np.int16).tobytes())
        parts.append(name)
        print(sid, i, round(len(s) / a.sample_rate, 2), "s", flush=True)
    # Échantillon à écouter : toutes les phrases à la suite
    lst = f"voixoff/l{pre}{sid}.txt"
    with open(lst, "w") as fh:
        for p in parts:
            fh.write(f"file '{os.path.abspath(p)}'\n")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
                    "-af", "apad=pad_dur=0.25", "-b:a", "128k", f"voixoff/ecoute_{pre}{sid}.mp3"], check=True)
