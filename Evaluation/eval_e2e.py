#!/usr/bin/env python3
"""End-to-end latency of the full pipeline: speech in -> ASR -> LLM(+RAG) -> TTS -> lip-sync ready.

Reproduces the flow of NPCComponent without Unreal:
  1. each question is spoken by TTS to a WAV file (cached in --audio-dir), standing in for the player;
  2. the WAV is transcribed by whisper.cpp;
  3. the transcript goes to the LLM (with RAG); with --stream the answer is cut into sentences and each
     sentence is sent to TTS and then NeuroSync as soon as it is complete (a worker thread plays the
     role of the TTSComponent queue), without --stream the whole answer is synthesised at once;
  4. latency is the time from the start of the ASR request until the audio and the facial animation of
     the first sentence are ready to be played.

Per question (ms): AsrMs, LlmFirstChunkMs / LlmTotalMs, FirstTtsMs, FirstLipSyncMs, and
  FirstAudioReadyMs   <- the number reported as "end-to-end latency" (paper Table 4)
  AllReadyMs          until every sentence of the answer is ready
ChunkTime / TotalTime are also written with the meaning they have in the original Unreal logs
(streaming: ChunkTime = first-audio latency; non-streaming: TotalTime).

Not included: the time spent capturing the microphone and waiting for the VAD silence threshold, and
audio playback/rendering inside the engine; the clock starts when the ASR request is sent.

Example:
  python eval_e2e.py --stream --tag e2e-stream
  python eval_e2e.py --no-stream --tag e2e-nostream
"""

from __future__ import annotations

import argparse
import queue
import sys
import threading
from pathlib import Path

import numpy as np

import common as C


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--questions", type=Path, default=C.DATA_DIR / "llm_questions.csv",
                    help="CSV with a 'Question' column; each question is spoken by TTS and fed to the pipeline.")
    ap.add_argument("--audio-dir", type=Path, default=C.DEFAULT_OUT_DIR / "e2e_audio",
                    help="Cache of the synthesised question audio (generated if missing).")
    ap.add_argument("--voice", default="am_michael", help="TTS voice used for the NPC answers and the questions.")
    ap.add_argument("--stream", action=argparse.BooleanOptionalAction, default=True,
                    help="Stream LLM tokens and synthesise sentence by sentence (default).")
    ap.add_argument("--lipsync", action=argparse.BooleanOptionalAction, default=True,
                    help="Include NeuroSync (default). --no-lipsync stops at the TTS audio.")
    ap.add_argument("--asr-mode", choices=["path", "upload"], default="path")
    ap.add_argument("--warmup", type=int, default=1, help="Full untimed passes before measuring (default 1).")
    ap.add_argument("--limit", type=int, default=0, help="Use only the first N questions (0 = all).")
    C.add_llm_args(ap)
    C.add_common_args(ap, ports=["asr", "llm", "embedding", "reranker", "tts", "lipsync"])
    args = ap.parse_args()

    questions = [q["Question"] for q in C.read_csv(args.questions)]
    if args.limit:
        questions = questions[:args.limit]

    sess = C.new_session()
    C.require_server(sess, "ASR (whisper-server)", C.base_url(args.host, args.asr_port))
    C.check_llm_servers(sess, args)
    C.require_server(sess, "TTS (Kokoro-FastAPI)", C.base_url(args.host, args.tts_port))
    if args.lipsync:
        C.require_server(sess, "NeuroSync", C.base_url(args.host, args.lipsync_port))

    asr = C.AsrClient(sess, C.base_url(args.host, args.asr_port), mode=args.asr_mode)
    llm = C.make_llm(args, sess)
    tts_url = C.base_url(args.host, args.tts_port)
    ls_url = C.base_url(args.host, args.lipsync_port)

    # 1. question audio (cached, not part of the measured latency)
    args.audio_dir.mkdir(parents=True, exist_ok=True)
    tts_q = C.TtsClient(sess, tts_url, args.voice)
    audio = []
    for i, q in enumerate(questions, 1):
        p = args.audio_dir / f"{i:03d}.wav"
        if not p.exists():
            p.write_bytes(tts_q.synthesize(q)[0])
        audio.append(p)

    print("Indexing knowledge base ...")
    llm.build_index()

    def run_once(audio_path: Path) -> dict:
        """One full pass. Worker thread = TTSComponent queue (TTS then lip-sync, chunk by chunk)."""
        wsess = C.new_session()  # own HTTP session: requests.Session is not guaranteed thread-safe
        w_tts = C.TtsClient(wsess, tts_url, args.voice)
        w_ls = C.LipSyncClient(wsess, ls_url) if args.lipsync else None
        jobs: "queue.Queue[str | None]" = queue.Queue()
        ready: list[dict] = []
        errors: list[str] = []

        def worker() -> None:
            while True:
                text = jobs.get()
                if text is None:
                    return
                try:
                    wav, tts_ms = w_tts.synthesize(text)
                    ls_ms = w_ls.blendshapes(wav)[1] if w_ls else None
                    ready.append({"t": C.now_ms(), "tts_ms": tts_ms, "ls_ms": ls_ms})
                except Exception as e:  # keep the queue draining
                    errors.append(str(e))

        th = threading.Thread(target=worker, daemon=True)
        th.start()
        t0 = C.now_ms()
        text, asr_ms = asr.transcribe(audio_path)
        llm.reset()
        chunk_t: list[float] = []

        def on_chunk(chunk: str, _t: float) -> None:
            chunk_t.append(C.now_ms())
            jobs.put(chunk)

        try:
            r = llm.ask(text, stream=args.stream, on_chunk=on_chunk)
            llm_end = C.now_ms()
            if not args.stream and r["answer"]:
                chunk_t.append(llm_end)
                jobs.put(r["answer"])
        finally:
            jobs.put(None)  # always release the worker, even if the LLM request failed
        th.join()
        first = ready[0] if ready else None
        return {"AsrText": text, "Answer": r["answer"], "Chunks": len(chunk_t), "AsrMs": asr_ms,
                "LlmFirstChunkMs": (chunk_t[0] - t0) if chunk_t else None,
                "LlmTotalMs": llm_end - t0,
                "FirstTtsMs": first["tts_ms"] if first else None,
                "FirstLipSyncMs": first["ls_ms"] if first else None,
                "FirstAudioReadyMs": (first["t"] - t0) if first else None,
                "AllReadyMs": (ready[-1]["t"] - t0) if ready and not errors else None,
                "Errors": "; ".join(errors)}

    for p in audio[:args.warmup]:
        try:
            run_once(p)
        except Exception as e:
            print(f"[warn] warm-up failed: {e}")

    rows = []
    mon = C.GpuMonitor(C.GpuMonitor.parse_pid_args(args.gpu_pid))
    with mon:
        for i, (q, p) in enumerate(zip(questions, audio), 1):
            try:
                r = run_once(p)
            except Exception as e:
                print(f"[{i}/{len(questions)}] FAILED: {e}")
                r = {"AsrText": "", "Answer": "", "Chunks": 0, "Errors": str(e)}
            lat = r.get("FirstAudioReadyMs")
            row = {"Question": q, **{k: (round(v, 2) if isinstance(v, float) else v) for k, v in r.items()}}
            row["ChunkTime"] = round(lat, 2) if (lat and args.stream) else 0.0
            row["TotalTime"] = round(lat, 2) if (lat and not args.stream) else 0.0
            rows.append(row)
            print(f"[{i}/{len(questions)}] first audio ready after {lat and round(lat)} ms | {q}")

    good = [r for r in rows if r.get("FirstAudioReadyMs") is not None]
    failed = len(rows) - len(good)
    s = C.stats([r["FirstAudioReadyMs"] / 1000 for r in good])
    mode = "streaming" if args.stream else "non-streaming"
    headline = [{"Mode": mode, "N": s["count"], "Failed": failed, "mean_s": round(s["mean"], 2),
                 "median_s": round(s["median"], 2), "p90_s": round(s["p90"], 2), "max_s": round(s["max"], 2)}]
    C.print_table(headline, "End-to-end latency (paper Table 4 layout)")
    stages = C.stats_rows({m: [r.get(m) for r in rows] for m in
                           ["AsrMs", "LlmFirstChunkMs", "LlmTotalMs", "FirstTtsMs", "FirstLipSyncMs",
                            "FirstAudioReadyMs", "AllReadyMs"]}, group=mode)
    C.print_table(stages, "Stage breakdown (ms)")
    gpu = mon.report()
    print("\nGPU:", gpu)

    C.write_csv(C.out_path(args, "e2e", "per_item.csv"), rows)
    C.write_csv(C.out_path(args, "e2e", "summary.csv"), headline)
    C.write_csv(C.out_path(args, "e2e", "stages.csv"), stages)
    meta = C.save_run_metadata(args, "e2e", {"llama_server_props": llm.server_props(), **gpu})
    print(f"\nWrote results to {Path(args.out_dir)} ({meta.name})")
    if failed:
        sys.exit(f"[warn] {failed} question(s) produced no audio - see the Errors column")


if __name__ == "__main__":
    main()
