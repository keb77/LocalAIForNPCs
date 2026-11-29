#!/usr/bin/env python3
"""Lip-sync evaluation (NeuroSync): latency of audio -> blendshapes, independent of Unreal.

Sends WAV files to the NeuroSync local API exactly as TTSComponent::PlaySoundWithNeuroSync does
(POST /audio_to_blendshapes, raw WAV bytes) and records, per file:
  DurationMs   request round-trip time (the overhead the lip-sync adds before playback can start)
  AudioLength  length of the audio in seconds
  Frames, Fps  number of blendshape frames returned and Frames / AudioLength (sanity check)
  Dims, Valid  blendshape vector size and whether all values are finite

The summary reports latency overall, per audio-length bin, and a linear fit
DurationMs ~ a * AudioLength + b so that the latency of any clip length can be read off.

NVIDIA Audio2Face is NOT covered here: it only runs inside Unreal (ACE plugin), so it has to be
measured in the editor.

Audio source: WAVs produced by eval_tts.py (default results/tts_audio) or any folder via --audio-dir.
If the folder has no WAV files, prompts from data/tts_inputs.txt are synthesised first with Kokoro.

Example:
  python eval_lipsync.py --audio-dir results/tts_audio --tag neurosync
"""

from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import numpy as np

import common as C

BINS = [(0, 3), (3, 6), (6, 10), (10, 15), (15, 1e9)]


def bin_label(d: float) -> str:
    for lo, hi in BINS:
        if lo <= d < hi:
            return f"{lo}-{hi}s" if hi < 1e8 else f">={lo}s"
    return "?"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--audio-dir", type=Path, default=C.DEFAULT_OUT_DIR / "tts_audio",
                    help="Folder searched recursively for .wav files.")
    ap.add_argument("--inputs", type=Path, default=C.DATA_DIR / "tts_inputs.txt",
                    help="Prompts to synthesise if --audio-dir contains no WAV.")
    ap.add_argument("--voice", default="am_michael", help="Voice used if audio has to be synthesised.")
    ap.add_argument("--warmup", type=int, default=2, help="Untimed requests before measuring (default 2).")
    ap.add_argument("--limit", type=int, default=0, help="Use only the first N files (0 = all).")
    C.add_common_args(ap, ports=["lipsync", "tts"])
    args = ap.parse_args()

    sess = C.new_session()
    C.require_server(sess, "NeuroSync", C.base_url(args.host, args.lipsync_port))
    wavs = sorted(args.audio_dir.rglob("*.wav")) if args.audio_dir.exists() else []
    if not wavs:
        print(f"No WAV files in {args.audio_dir}: synthesising {args.inputs.name} with Kokoro ...")
        C.require_server(sess, "TTS (Kokoro-FastAPI)", C.base_url(args.host, args.tts_port))
        tts = C.TtsClient(sess, C.base_url(args.host, args.tts_port), args.voice)
        out = args.audio_dir / args.voice
        out.mkdir(parents=True, exist_ok=True)
        for i, text in enumerate(C.read_text_lines(args.inputs), 1):
            (out / f"{i:03d}.wav").write_bytes(tts.synthesize(text)[0])
        wavs = sorted(args.audio_dir.rglob("*.wav"))
    if args.limit:
        wavs = wavs[:args.limit]

    ns = C.LipSyncClient(sess, C.base_url(args.host, args.lipsync_port))
    for w in wavs[:args.warmup]:
        try:
            ns.blendshapes(w.read_bytes())
        except Exception as e:
            print(f"[warn] warm-up failed: {e}")

    rows = []
    mon = C.GpuMonitor(C.GpuMonitor.parse_pid_args(args.gpu_pid))
    with mon:
        for i, wav in enumerate(wavs, 1):
            data = wav.read_bytes()
            try:
                audio_s = C.wav_info(data)[0]
                frames, ms = ns.blendshapes(data)
            except Exception as e:
                print(f"[{i}/{len(wavs)}] FAILED {wav.name}: {e}")
                continue
            arr = np.asarray(frames, dtype=float)
            rows.append({"AudioPath": str(wav), "AudioLength": round(audio_s, 4), "Bin": bin_label(audio_s),
                         "DurationMs": round(ms, 2), "Frames": len(frames),
                         "Fps": round(len(frames) / audio_s, 2) if audio_s else math.nan,
                         "Dims": arr.shape[1] if arr.ndim == 2 else -1,
                         "Valid": bool(arr.size and np.isfinite(arr).all())})
            if i % 25 == 0 or i == len(wavs):
                print(f"[{i}/{len(wavs)}] {ms:.0f} ms for {audio_s:.1f} s of audio")

    if not rows:
        sys.exit("[error] every request failed - check the NeuroSync server log")

    summary = []
    for label in [f"{lo}-{hi}s" if hi < 1e8 else f">={lo}s" for lo, hi in BINS] + ["all"]:
        sub = [r for r in rows if label == "all" or r["Bin"] == label]
        if not sub:
            continue
        s = C.stats([r["DurationMs"] for r in sub])
        summary.append({"Bin": label, "N": len(sub), "mean_ms": round(s["mean"], 1), "median_ms": round(s["median"], 1),
                        "p90_ms": round(s["p90"], 1), "max_ms": round(s["max"], 1),
                        "mean_audio_s": round(float(np.mean([r["AudioLength"] for r in sub])), 2)})
    x = np.array([r["AudioLength"] for r in rows])
    y = np.array([r["DurationMs"] for r in rows])
    fit = {}
    if len(rows) >= 2 and x.std() > 0:
        a, b = np.polyfit(x, y, 1)
        fit = {"fit_ms_per_audio_second": round(float(a), 2), "fit_intercept_ms": round(float(b), 2)}
    invalid = sum(1 for r in rows if not r["Valid"])
    dims = sorted({r["Dims"] for r in rows})

    C.print_table(summary, "NeuroSync latency")
    print(f"\nLinear fit: {fit}\nBlendshape dims seen: {dims}; files with non-finite values: {invalid}")
    gpu = mon.report()
    print("GPU:", gpu)

    C.write_csv(C.out_path(args, "lipsync", "per_item.csv"), rows)
    C.write_csv(C.out_path(args, "lipsync", "summary.csv"), summary)
    meta = C.save_run_metadata(args, "lipsync", {"files": len(rows), "blendshape_dims": dims,
                                                 "invalid_files": invalid, **fit, **gpu})
    print(f"\nWrote results to {Path(args.out_dir)} ({meta.name})")


if __name__ == "__main__":
    main()
