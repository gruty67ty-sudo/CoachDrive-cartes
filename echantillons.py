"""
Échantillons de voix de synthèse libres pour le coach CoachDrive.
Chaque voix dit les mêmes phrases ; un fichier MP3 par voix, à écouter pour choisir.
"""
import json
import os
import subprocess
import sys
import urllib.request
import wave

OUT = "echantillons"
PHRASES = [
    "Limitation à 50 dans 300 mètres, laisse filer, c'est gratuit.",
    "Rond-point à 200 mètres, lève le pied.",
    "400 mètres gratuits, la station te déteste !",
    "Doucement, c'est pas un départ de Formule 1.",
    "Sommet dans 150 mètres, la descente rembourse.",
    "Défaut moteur important détecté. Consulte le diagnostic dans le garage.",
]
HF = "https://huggingface.co/rhasspy/piper-voices/resolve/main/fr/fr_FR"
PIPER = [
    # (nom du fichier, voix, qualité, locuteur ou None)
    ("piper_siwis_femme", "siwis", "medium", None),
    ("piper_tom_homme", "tom", "medium", None),
    ("piper_upmc_jessica_femme", "upmc", "medium", 0),
    ("piper_upmc_pierre_homme", "upmc", "medium", 1),
    ("piper_gilles_homme", "gilles", "low", None),
]
KOKORO = [("kokoro_siwis_femme", "ff_siwis")]

os.makedirs(OUT, exist_ok=True)
os.makedirs("modeles", exist_ok=True)


def concat(wavs, name):
    """Assemble les phrases avec un silence, puis convertit en MP3."""
    lst = os.path.join(OUT, name + "_liste.txt")
    sil = os.path.join(OUT, "silence.wav")
    if not os.path.exists(sil):
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=22050:cl=mono", "-t", "0.9", sil], check=True)
    with open(lst, "w") as f:
        for w in wavs:
            f.write(f"file '{os.path.abspath(w)}'\nfile '{os.path.abspath(sil)}'\n")
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", lst,
                    "-ar", "22050", "-ac", "1", "-b:a", "96k", os.path.join(OUT, name + ".mp3")], check=True)
    for w in wavs:
        os.remove(w)
    os.remove(lst)


def piper():
    for name, voice, q, spk in PIPER:
        try:
            base = f"fr_FR-{voice}-{q}"
            onnx = os.path.join("modeles", base + ".onnx")
            for ext in (".onnx", ".onnx.json"):
                dst = onnx if ext == ".onnx" else onnx + ".json"
                if not os.path.exists(dst):
                    urllib.request.urlretrieve(f"{HF}/{voice}/{q}/{base}{ext}", dst)
            wavs = []
            for i, t in enumerate(PHRASES):
                w = os.path.join(OUT, f"{name}_{i}.wav")
                cmd = ["piper", "--model", onnx, "--output_file", w, "--length_scale", "0.9"]
                if spk is not None:
                    cmd += ["--speaker", str(spk)]
                subprocess.run(cmd, input=t.encode("utf-8"), check=True, capture_output=True)
                # Rééchantillonnage commun (certaines voix sont à 16 kHz)
                w2 = w.replace(".wav", "_r.wav")
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", w, "-ar", "22050", "-ac", "1", w2], check=True)
                os.replace(w2, w)
                wavs.append(w)
            concat(wavs, name)
            print("OK", name, flush=True)
        except Exception as e:
            print("ÉCHEC", name, e, flush=True)


def kokoro():
    try:
        import numpy as np
        import soundfile as sf
        from kokoro import KPipeline
        pipe = KPipeline(lang_code="f")
        for name, voice in KOKORO:
            wavs = []
            for i, t in enumerate(PHRASES):
                audio = [a for _, _, a in pipe(t, voice=voice, speed=1.1)]
                w = os.path.join(OUT, f"{name}_{i}.wav")
                sf.write(w, np.concatenate(audio), 24000)
                w2 = w.replace(".wav", "_r.wav")
                subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", w, "-ar", "22050", "-ac", "1", w2], check=True)
                os.replace(w2, w)
                wavs.append(w)
            concat(wavs, name)
            print("OK", name, flush=True)
    except Exception as e:
        print("ÉCHEC kokoro", e, flush=True)


if __name__ == "__main__":
    what = sys.argv[1] if len(sys.argv) > 1 else "all"
    if what in ("all", "piper"):
        piper()
    if what in ("all", "kokoro"):
        kokoro()
    if os.path.exists(os.path.join(OUT, "silence.wav")):
        os.remove(os.path.join(OUT, "silence.wav"))
    print(sorted(os.listdir(OUT)))
