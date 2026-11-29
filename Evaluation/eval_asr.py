#!/usr/bin/env python3
"""ASR evaluation: WER / CER, Real-Time Factor and (optionally) VRAM of a whisper.cpp server.

Sends every audio file of a LibriSpeech-style dataset to the whisper.cpp server exactly as
ASRComponent does (POST /inference) and compares the transcript with the reference.

Dataset layouts understood (searched recursively):
  * the official LibriSpeech layout: <speaker>/<chapter>/<spk>-<chap>.trans.txt next to the .flac files
  * "one .txt per audio file" (utterance.flac + utterance.txt), the layout of the thesis subset

Metrics (same definitions as the thesis script compute_time_and_wer.py):
  * RTF   = server round-trip time / audio duration
  * WER   = word error rate after Whisper's English text normalisation; the global WER is
            weighted by the number of reference words (= corpus-level WER)
  * results are also reported per audio-duration bin

Example:
  whisper-server -m models/ggml-large-v3-turbo-q5_0.bin --port 8000
  python eval_asr.py --dataset /data/LibriSpeech/test-clean --tag whisper-large-v3-turbo-q5 --limit 200
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

import common as C

BINS = [(0, 5), (5, 10), (10, 15), (15, 20), (20, 25), (25, 35)]
AUDIO_EXT = {".flac", ".wav"}


def load_dataset(root: Path) -> list[tuple[Path, str]]:
    refs_by_id: dict[str, str] = {}
    for tr in root.rglob("*.trans.txt"):
        for line in tr.read_text(encoding="utf-8").splitlines():
            if " " in line:
                uid, txt = line.split(" ", 1)
                refs_by_id[uid] = txt.strip()
    items = []
    for p in sorted(root.rglob("*")):
        if p.suffix.lower() not in AUDIO_EXT:
            continue
        sidecar = p.with_suffix(".txt")
        if sidecar.exists():
            ref = sidecar.read_text(encoding="utf-8").strip()
        else:
            ref = refs_by_id.get(p.stem, "")
        if ref:
            items.append((p, ref))
    return items


def make_normalizer():
    try:
        from whisper_normalizer.english import EnglishNumberNormalizer, EnglishTextNormalizer
        text_n, num_n = EnglishTextNormalizer(), EnglishNumberNormalizer()
        return lambda s: num_n(text_n(s)), "whisper_normalizer.EnglishTextNormalizer"
    except ImportError:
        import re
        print("[warn] whisper-normalizer not installed: falling back to lowercase + strip punctuation. "
              "WER values will NOT match the paper (pip install whisper-normalizer).", file=sys.stderr)
        return (lambda s: re.sub(r"\s+", " ", re.sub(r"[^\w\s']", " ", s.lower())).strip()), "basic"


def bin_label(duration: float) -> str:
    for lo, hi in BINS:
        if lo <= duration < hi:
            return f"{lo}-{hi}s"
    return f">={BINS[-1][1]}s"


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dataset", type=Path, required=True, help="Root folder of the LibriSpeech-style dataset.")
    ap.add_argument("--asr-mode", choices=["path", "upload"], default="path",
                    help="'path' (default, as the plugin): send the audio file path, server reads it from disk. "
                         "'upload': upload the bytes (remote server / container).")
    ap.add_argument("--limit", type=int, default=0, help="Use only the first N files (0 = all).")
    ap.add_argument("--warmup", type=int, default=1,
                    help="Untimed requests before measuring, to exclude model/kernel warm-up (default 1).")
    C.add_common_args(ap, ports=["asr"])
    args = ap.parse_args()

    items = load_dataset(args.dataset)
    if not items:
        sys.exit(f"[error] no audio+reference pairs found under {args.dataset}")
    if args.limit:
        items = items[:args.limit]

    sess = C.new_session()
    asr_url = C.base_url(args.host, args.asr_port)
    C.require_server(sess, "ASR (whisper-server)", asr_url)
    asr = C.AsrClient(sess, asr_url, mode=args.asr_mode)
    normalize, norm_name = make_normalizer()
    import jiwer

    for p, _ in items[:args.warmup]:
        try:
            asr.transcribe(p)
        except Exception as e:  # warm-up failures are not fatal
            print(f"[warn] warm-up failed: {e}")

    rows, failed = [], []
    mon = C.GpuMonitor(C.GpuMonitor.parse_pid_args(args.gpu_pid))
    with mon:
        for i, (path, ref) in enumerate(items, 1):
            try:
                hyp, ms = asr.transcribe(path)
                dur = C.audio_duration_s(path)
            except Exception as e:
                failed.append((path, str(e)))
                print(f"[{i}/{len(items)}] FAILED {path.name}: {e}")
                continue
            n_ref, n_hyp = normalize(ref), normalize(hyp)
            wer = jiwer.wer(n_ref, n_hyp) if n_hyp else 1.0
            cer = jiwer.cer(n_ref, n_hyp) if n_hyp else 1.0
            rows.append({"AudioPath": str(path), "AudioDuration": round(dur, 3), "Bin": bin_label(dur),
                         "DurationMs": round(ms, 2), "RTF": round(ms / 1000 / dur, 5),
                         "WER": round(wer, 5), "CER": round(cer, 5), "RefWords": len(n_ref.split()),
                         "RefChars": len(n_ref), "Transcription": hyp, "GroundTruth": ref})
            if i % 25 == 0 or i == len(items):
                print(f"[{i}/{len(items)}] last RTF={rows[-1]['RTF']:.3f} WER={rows[-1]['WER']:.3f}")

    if not rows:
        sys.exit("[error] every request failed - check the server log and --asr-mode")

    def agg(sub: list[dict], label: str) -> dict:
        words = sum(r["RefWords"] for r in sub)
        chars = sum(r["RefChars"] for r in sub)
        return {"Bin": label, "Files": len(sub),
                "MeanDurationMs": round(float(np.mean([r["DurationMs"] for r in sub])), 2),
                "RTF": round(sum(r["DurationMs"] for r in sub) / 1000 / sum(r["AudioDuration"] for r in sub), 5),
                "WER": round(sum(r["WER"] * r["RefWords"] for r in sub) / max(words, 1), 5),
                "CER": round(sum(r["CER"] * r["RefChars"] for r in sub) / max(chars, 1), 5)}

    summary = []
    for lo, hi in BINS:
        sub = [r for r in rows if r["Bin"] == f"{lo}-{hi}s"]
        if sub:
            summary.append(agg(sub, f"{lo}-{hi}s"))
    summary.append(agg(rows, "All"))
    summary[-1]["FailedFiles"] = len(failed)

    C.print_table(summary, "ASR summary")
    if failed:
        print(f"\n{len(failed)} file(s) failed, first: {failed[0]}")
    gpu = mon.report()
    print("\nGPU:", gpu)

    C.write_csv(C.out_path(args, "asr", "per_item.csv"), rows)
    C.write_csv(C.out_path(args, "asr", "summary.csv"), summary,
                ["Bin", "Files", "MeanDurationMs", "RTF", "WER", "CER", "FailedFiles"])
    meta = C.save_run_metadata(args, "asr", {"normalizer": norm_name, "files_total": len(items),
                                             "files_failed": len(failed), **gpu})
    print(f"\nWrote results to {Path(args.out_dir)} ({meta.name})")


if __name__ == "__main__":
    main()
