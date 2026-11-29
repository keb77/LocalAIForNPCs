#!/usr/bin/env python3
"""LLM (+ RAG) evaluation: answers, latency and a token-containment score for one llama.cpp model.

Runs the question set against a llama.cpp server with the same request format, RAG pipeline and
sentence-chunking logic as LLMComponent. One invocation evaluates ONE model/quantisation/context
size: start llama-server with the configuration under test, run this script with a descriptive
--tag, then repeat for the next configuration (see README).

Per question it records (all in milliseconds, measured from the moment the question is submitted,
i.e. embedding and reranking are included, as in the plugin):
  TotalTime        until the full answer is received
  FirstTokenTime   until the first generated token          (streaming only)
  FirstChunkTime   until the first complete sentence, i.e. when TTS can start   (streaming only)
  EmbeddingTime / RerankingTime   RAG overhead

Quality: 'TokenContainment' = fraction of ground-truth tokens found in the answer (thesis
evaluate.ipynb). It is only a proxy and is only meaningful for the 'domain' questions; the paper's
acceptable/unacceptable judgement was manual, so an empty 'Acceptable' column is left for it.

Example:
  llama-server -m qwen2.5-14b-instruct-q4_k_m.gguf --port 8080 -c 8192 -ngl 99
  llama-server -m bge-m3-q8_0.gguf --port 8081 --embedding
  llama-server -m bge-reranker-v2-m3-q8_0.gguf --port 8082 --reranking
  python eval_llm.py --tag qwen2.5-14b-q4
"""

from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import common as C


def tokenize(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split()


def token_containment(gt: str, pred: str) -> float | None:
    gt_tokens = set(tokenize(gt))
    if not gt_tokens:
        return None
    return len(gt_tokens & set(tokenize(pred))) / len(gt_tokens)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--questions", type=Path, default=C.DATA_DIR / "llm_questions.csv",
                    help="CSV with columns Question, GroundTruth, Category.")
    ap.add_argument("--stream", action=argparse.BooleanOptionalAction, default=True,
                    help="Stream tokens (default). --no-stream measures full-response latency only.")
    ap.add_argument("--keep-history", action="store_true",
                    help="Keep the chat history across questions (as a live conversation does). "
                         "Default: every question is asked in a fresh conversation.")
    ap.add_argument("--warmup", type=int, default=1,
                    help="Untimed requests before measuring (default 1).")
    ap.add_argument("--limit", type=int, default=0, help="Use only the first N questions (0 = all).")
    C.add_llm_args(ap)
    C.add_common_args(ap, ports=["llm", "embedding", "reranker"])
    args = ap.parse_args()

    questions = C.read_csv(args.questions)
    if args.limit:
        questions = questions[:args.limit]
    if not Path(args.system_prompt_file).exists():
        print(f"[warn] {args.system_prompt_file} not found: running WITHOUT a system prompt.", file=sys.stderr)

    sess = C.new_session()
    C.check_llm_servers(sess, args)
    llm = C.make_llm(args, sess)

    print(f"Indexing knowledge base ({args.rag}) ...")
    index_s = llm.build_index()
    if args.rag != "off":
        print(f"  {len(llm.index)} chunks embedded in {index_s:.1f} s")

    for q in questions[:args.warmup]:
        llm.reset()
        try:
            llm.ask(q["Question"], stream=args.stream)
        except Exception as e:
            print(f"[warn] warm-up failed: {e}")

    rows = []
    llm.reset()
    mon = C.GpuMonitor(C.GpuMonitor.parse_pid_args(args.gpu_pid))
    with mon:
        for i, q in enumerate(questions, 1):
            if not args.keep_history:
                llm.reset()
            try:
                r = llm.ask(q["Question"], stream=args.stream)
            except Exception as e:
                print(f"[{i}/{len(questions)}] FAILED: {e}")
                r = {"answer": f"<error: {e}>", "total_ms": None, "first_token_ms": None,
                     "first_chunk_ms": None, "embedding_ms": None, "reranking_ms": None}
            gt = q.get("GroundTruth", "")
            rnd = lambda v: None if v is None else round(v, 2)  # noqa: E731
            rows.append({"Question": q["Question"], "Category": q.get("Category", ""),
                         "Answer": r["answer"], "GroundTruth": gt,
                         "TotalTime": rnd(r["total_ms"]), "FirstChunkTime": rnd(r["first_chunk_ms"]),
                         "FirstTokenTime": rnd(r["first_token_ms"]),
                         "EmbeddingTime": rnd(r["embedding_ms"]) if args.rag != "off" else None,
                         "RerankingTime": rnd(r["reranking_ms"]) if args.rag == "rerank" else None,
                         "TokenContainment": token_containment(gt, r["answer"]), "Acceptable": ""})
            print(f"[{i}/{len(questions)}] {r['total_ms'] and round(r['total_ms'])} ms | {q['Question']}")

    metrics = ["TotalTime", "FirstChunkTime", "FirstTokenTime", "EmbeddingTime", "RerankingTime"]
    summary = C.stats_rows({m: [r[m] for r in rows] for m in metrics}, group="all")
    C.print_table(summary, "Latency (ms)")

    quality = []
    for cat in sorted({r["Category"] for r in rows}):
        sub = [r["TokenContainment"] for r in rows if r["Category"] == cat and r["TokenContainment"] is not None]
        quality.append({"Category": cat, "Questions": sum(1 for r in rows if r["Category"] == cat),
                        "WithGroundTruth": len(sub),
                        "MeanTokenContainment": round(sum(sub) / len(sub), 4) if sub else None})
    C.print_table(quality, "Token containment (only 'domain' is a meaningful automatic score)")
    gpu = mon.report()
    print("\nGPU:", gpu)

    C.write_csv(C.out_path(args, "llm", "per_item.csv"), rows)
    C.write_csv(C.out_path(args, "llm", "summary.csv"), summary)
    C.write_csv(C.out_path(args, "llm", "quality.csv"), quality)
    meta = C.save_run_metadata(args, "llm", {"llama_server_props": llm.server_props(),
                                             "rag_index_chunks": len(llm.index),
                                             "rag_index_seconds": round(index_s, 2), **gpu})
    print(f"\nWrote results to {Path(args.out_dir)} ({meta.name})")


if __name__ == "__main__":
    main()
