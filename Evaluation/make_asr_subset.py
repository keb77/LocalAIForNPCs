#!/usr/bin/env python3
"""Rebuild the exact LibriSpeech utterance subset used for the ASR evaluation.

The paper's ASR experiments used a random sample of LibriSpeech test-clean (about 50 utterances per
duration bin, 280 files in total). The sampling was not seeded, so it cannot be redrawn; instead
`data/asr_subset.txt` lists the utterances that were used. This script copies those utterances
(audio + reference transcript) out of a local copy of test-clean into a folder that `eval_asr.py` reads:

    <out>/<utterance-id>.flac
    <out>/<utterance-id>.txt        (reference transcript, one line)

The list can be given as the manifest, or as any text/CSV file that contains utterance ids
(e.g. an old result CSV with an `AudioPath` column, in UTF-8 or UTF-16): every token of the form
`<speaker>-<chapter>-<number>` is picked up.

Example:
  # 1. download and extract https://www.openslr.org/resources/12/test-clean.tar.gz  (-> LibriSpeech/test-clean)
  python make_asr_subset.py --librispeech-root /data/LibriSpeech/test-clean --out-dir /data/asr_subset
  # 2. evaluate
  python eval_asr.py --dataset /data/asr_subset --tag whisper-large-v3-turbo-q5
"""

from __future__ import annotations

import argparse
import re
import shutil
import sys
from pathlib import Path

import common as C

ID_RE = re.compile(r"(?<![\d-])(\d{1,5}-\d{1,6}-\d{4})(?![\d-])")


def read_any_text(path: Path) -> str:
    raw = path.read_bytes()
    for enc in ("utf-8-sig", "utf-16"):
        try:
            return raw.decode(enc)
        except UnicodeError:
            continue
    return raw.decode("latin-1")


def extract_ids(files: list[Path]) -> list[str]:
    ids: dict[str, None] = {}
    for f in files:
        for m in ID_RE.finditer(read_any_text(f)):
            ids.setdefault(m.group(1))
    return sorted(ids)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--librispeech-root", type=Path, required=True,
                    help="Folder with the extracted test-clean data (searched recursively for .flac files).")
    ap.add_argument("--manifest", type=Path, nargs="+", default=[C.DATA_DIR / "asr_subset.txt"],
                    help="File(s) containing the utterance ids (default data/asr_subset.txt). "
                         "Several files are merged.")
    ap.add_argument("--out-dir", type=Path, required=True, help="Destination folder (created if missing).")
    ap.add_argument("--dry-run", action="store_true", help="Only check that every utterance can be found.")
    args = ap.parse_args()

    ids = extract_ids(args.manifest)
    if not ids:
        sys.exit(f"[error] no utterance ids found in {', '.join(map(str, args.manifest))}")

    index = {p.stem: p for p in args.librispeech_root.rglob("*.flac")}
    if not index:
        sys.exit(f"[error] no .flac files under {args.librispeech_root}: point --librispeech-root at the extracted test-clean folder")

    missing, transcripts_missing, copied = [], [], 0
    trans_cache: dict[Path, dict[str, str]] = {}
    for uid in ids:
        flac = index.get(uid)
        if flac is None:
            missing.append(uid)
            continue
        spk, chap, _ = uid.split("-")
        trans_file = flac.parent / f"{spk}-{chap}.trans.txt"
        if trans_file not in trans_cache:
            trans_cache[trans_file] = {}
            if trans_file.exists():
                for line in trans_file.read_text(encoding="utf-8").splitlines():
                    if " " in line:
                        k, v = line.split(" ", 1)
                        trans_cache[trans_file][k] = v.strip()
        ref = trans_cache[trans_file].get(uid)
        if not ref:
            transcripts_missing.append(uid)
            continue
        if not args.dry_run:
            args.out_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(flac, args.out_dir / f"{uid}.flac")
            (args.out_dir / f"{uid}.txt").write_text(ref + "\n", encoding="utf-8")
        copied += 1

    verb = "found" if args.dry_run else "copied"
    print(f"{len(ids)} utterances listed, {copied} {verb}, {len(missing)} audio missing, "
          f"{len(transcripts_missing)} transcript missing")
    if missing:
        print("  e.g. missing:", ", ".join(missing[:5]),
              "- is --librispeech-root really test-clean (not dev/train)?")
    if missing or transcripts_missing:
        sys.exit(1)
    if not args.dry_run:
        print(f"Subset ready in {args.out_dir}. Next: python eval_asr.py --dataset {args.out_dir} --tag <model>")


if __name__ == "__main__":
    main()
