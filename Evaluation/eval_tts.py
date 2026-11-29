#!/usr/bin/env python3
"""TTS evaluation: synthesis latency, real-time factor, and (optionally) intelligibility and naturalness.

Synthesises the Harvard-sentence prompts (data/tts_inputs.txt: 50 prompts of 1, 2 and 4 sentences)
with Kokoro-FastAPI exactly as TTSComponent does (POST /v1/audio/speech, response_format=wav) and
stores the generated WAV files, which eval_lipsync.py can reuse.

Always measured:
  DurationMs (time until the full WAV is received), audio length, RTF = DurationMs / audio length,
  words per second, grouped by number of sentences (the layout of paper Table 3).

Optional, because they need extra tools:
  --intelligibility   transcribe each WAV with a whisper.cpp server (start one with the model you want,
                      the paper used large-v3) and report WER/CER of the transcript vs. the prompt
  --nisqa-dir DIR     predicted MOS with NISQA-TTS (https://github.com/gabrielmittag/NISQA, run from its
                      folder, needs PyTorch and weights/nisqa_tts.tar). Untested outside the author's setup.

Example:
  python eval_tts.py --voice af_bella am_michael --intelligibility --asr-port 8000
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

import common as C


def asr_normalize(text: str) -> str:
    """Normalisation used for TTS intelligibility: lowercase, no punctuation, single spaces."""
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", "", text.lower())).strip()


def run_nisqa(nisqa_dir: Path, wav_dir: Path, out_dir: Path, python: str) -> dict[str, dict]:
    """Run NISQA-TTS on a folder of WAVs and return {file name: predictions}."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cmd = [python, "run_predict.py", "--mode", "predict_dir", "--pretrained_model", "weights/nisqa_tts.tar",
           "--data_dir", str(wav_dir.resolve()), "--num_workers", "0", "--bs", "10",
           "--output_dir", str(out_dir.resolve())]
    print("Running NISQA:", " ".join(cmd))
    subprocess.run(cmd, cwd=nisqa_dir, check=True)
    result = out_dir / "NISQA_results.csv"
    preds = {}
    for r in C.read_csv(result):
        name = Path(r.get("deg") or r.get("filepath") or "").name
        preds[name] = {k: float(r[k]) for k in ("mos_pred", "noi_pred", "dis_pred", "col_pred", "loud_pred") if k in r}
    return preds


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inputs", type=Path, default=C.DATA_DIR / "tts_inputs.txt",
                    help="Text file with one prompt per line.")
    ap.add_argument("--voice", nargs="+", default=["af_bella", "am_michael"],
                    help="Kokoro voice(s) to evaluate (default: af_bella am_michael).")
    ap.add_argument("--audio-dir", type=Path, default=C.DEFAULT_OUT_DIR / "tts_audio",
                    help="Where generated WAVs are stored, in one sub-folder per voice.")
    ap.add_argument("--warmup", type=int, default=1, help="Untimed requests before measuring (default 1).")
    ap.add_argument("--limit", type=int, default=0, help="Use only the first N prompts (0 = all).")
    ap.add_argument("--intelligibility", action="store_true",
                    help="Compute WER/CER by transcribing the audio with a whisper.cpp server.")
    ap.add_argument("--asr-mode", choices=["path", "upload"], default="path")
    ap.add_argument("--nisqa-dir", type=Path, default=None, help="Path to a NISQA checkout to predict MOS.")
    ap.add_argument("--nisqa-python", default=sys.executable,
                    help="Python interpreter of the environment where NISQA's dependencies are installed "
                         "(e.g. C:\\Users\\you\\miniconda3\\envs\\nisqa\\python.exe). Default: the current one.")
    C.add_common_args(ap, ports=["tts", "asr"])
    args = ap.parse_args()

    prompts = C.read_text_lines(args.inputs)
    if args.limit:
        prompts = prompts[:args.limit]

    sess = C.new_session()
    C.require_server(sess, "TTS (Kokoro-FastAPI)", C.base_url(args.host, args.tts_port))
    asr = None
    if args.intelligibility:
        C.require_server(sess, "ASR (whisper-server)", C.base_url(args.host, args.asr_port))
        asr = C.AsrClient(sess, C.base_url(args.host, args.asr_port), mode=args.asr_mode)
        import jiwer
    tts = C.TtsClient(sess, C.base_url(args.host, args.tts_port), args.voice[0])

    rows = []
    mon = C.GpuMonitor(C.GpuMonitor.parse_pid_args(args.gpu_pid))
    with mon:
        for voice in args.voice:
            for w in prompts[:args.warmup]:
                try:
                    tts.synthesize(w, voice)
                except Exception as e:
                    print(f"[warn] warm-up failed: {e}")
            vdir = args.audio_dir / voice
            vdir.mkdir(parents=True, exist_ok=True)
            for i, text in enumerate(prompts, 1):
                try:
                    wav, ms = tts.synthesize(text, voice)
                    audio_s = C.wav_info(wav)[0]
                except Exception as e:
                    print(f"[{voice} {i}/{len(prompts)}] FAILED: {e}")
                    continue
                path = vdir / f"{i:03d}.wav"
                path.write_bytes(wav)
                n_sent, n_words = C.count_sentences(text), len(text.split())
                row = {"Voice": voice, "Index": i, "Group": f"{n_sent} sentence{'s' if n_sent > 1 else ''}",
                       "Input": text, "AudioPath": str(path), "DurationMs": round(ms, 2),
                       "AudioDurationS": round(audio_s, 4), "WordCount": n_words,
                       "WPS": round(n_words / audio_s, 4), "RTF": round(ms / 1000 / audio_s, 5)}
                if asr:
                    try:
                        hyp, _ = asr.transcribe(path)
                        ref_n, hyp_n = asr_normalize(text), asr_normalize(hyp)
                        row.update({"Transcription": hyp,
                                    "WER": jiwer.wer(ref_n, hyp_n) if hyp_n else 1.0,
                                    "CER": jiwer.cer(ref_n, hyp_n) if hyp_n else 1.0})
                    except Exception as e:
                        print(f"[warn] ASR failed for {path.name}: {e}")
                rows.append(row)
                if i % 25 == 0 or i == len(prompts):
                    print(f"[{voice} {i}/{len(prompts)}] {ms:.0f} ms for {audio_s:.1f} s of audio")

    if not rows:
        sys.exit("[error] no audio was generated - check the Kokoro server log")

    if args.nisqa_dir:
        for voice in args.voice:
            preds = run_nisqa(args.nisqa_dir, args.audio_dir / voice, args.out_dir / f"nisqa_{voice}", args.nisqa_python)
            for r in rows:
                if r["Voice"] == voice:
                    r.update(preds.get(Path(r["AudioPath"]).name, {}))

    summary = []
    for voice in args.voice + (["all"] if len(args.voice) > 1 else []):
        for group in ["1 sentence", "2 sentences", "4 sentences", "all"]:
            sub = [r for r in rows if (voice == "all" or r["Voice"] == voice)
                   and (group == "all" or r["Group"] == group)]
            if not sub:
                continue
            s = C.stats([r["DurationMs"] / 1000 for r in sub])
            line = {"Voice": voice, "Group": group, "N": len(sub), "mean_s": round(s["mean"], 3),
                    "median_s": round(s["median"], 3), "p90_s": round(s["p90"], 3), "max_s": round(s["max"], 3),
                    "RTF": round(sum(r["DurationMs"] for r in sub) / 1000 / sum(r["AudioDurationS"] for r in sub), 4)}
            for key, label in (("WER", "WER"), ("CER", "CER"), ("mos_pred", "MOS")):
                vals = [r[key] for r in sub if key in r]
                if vals:
                    line[label] = round(sum(vals) / len(vals), 4)
            summary.append(line)

    C.print_table(summary, "TTS summary (generation time in seconds)")
    gpu = mon.report()
    print("\nGPU:", gpu)

    fields = list(dict.fromkeys(k for r in rows for k in r))
    C.write_csv(C.out_path(args, "tts", "per_item.csv"), rows, fields)
    C.write_csv(C.out_path(args, "tts", "summary.csv"), summary, list(dict.fromkeys(k for s in summary for k in s)))
    meta = C.save_run_metadata(args, "tts", {"audio_dir": str(args.audio_dir), **gpu})
    print(f"\nWrote results to {Path(args.out_dir)} ({meta.name})")


if __name__ == "__main__":
    main()
