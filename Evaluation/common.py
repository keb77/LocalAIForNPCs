"""Shared helpers for the LocalAIForNPCs evaluation harness.

Everything here talks to the same local servers the Unreal plugin talks to
(whisper.cpp, llama.cpp, Kokoro-FastAPI, NeuroSync) and sends the same
requests as the C++ components in Source/LocalAIForNPCs/Private/, so the
measurements do not depend on Unreal Engine.

Where the plugin applies some logic (sentence chunking of the LLM stream,
text sanitising, RAG chunking and retrieval) it is re-implemented here and
the corresponding C++ function is named in the docstring.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import platform
import re
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Optional

import numpy as np
import requests

EVAL_DIR = Path(__file__).resolve().parent
DATA_DIR = EVAL_DIR / "data"
DEFAULT_OUT_DIR = EVAL_DIR / "results"

# Same defaults as the plugin components / README.
DEFAULT_PORTS = {
    "asr": 8000,        # whisper.cpp server       (ASRComponent::Port)
    "llm": 8080,        # llama.cpp chat server    (LLMComponent::Port)
    "embedding": 8081,  # llama.cpp --embedding    (LLMComponent::EmbeddingPort)
    "reranker": 8082,   # llama.cpp --reranking    (LLMComponent::RerankerPort)
    "tts": 8880,        # Kokoro-FastAPI           (TTSComponent::Port)
    "lipsync": 8881,    # NeuroSync local API      (TTSComponent::NeuroSyncPort)
}


# --------------------------------------------------------------------------
# CLI helpers
# --------------------------------------------------------------------------
def add_common_args(p: argparse.ArgumentParser, ports: Iterable[str] = ()) -> None:
    """Arguments shared by all scripts: host, ports, output, tag, GPU monitor."""
    p.add_argument("--host", default="127.0.0.1",
                   help="Host of the local servers (default 127.0.0.1; 'localhost' can add "
                        "~2 s of IPv6 fallback per request on Windows).")
    for name in ports:
        p.add_argument(f"--{name}-port", type=int, default=DEFAULT_PORTS[name],
                       help=f"Port of the {name} server (default {DEFAULT_PORTS[name]}).")
    p.add_argument("--out-dir", type=Path, default=DEFAULT_OUT_DIR,
                   help="Where CSV/JSON results are written (default Evaluation/results).")
    p.add_argument("--tag", default=None,
                   help="Label used in output file names, e.g. 'qwen2.5-14b-q4'. "
                        "Defaults to the script name.")
    p.add_argument("--note", default="",
                   help="Free text stored in the run metadata (e.g. server versions, model, flags).")
    p.add_argument("--gpu-pid", action="append", default=[], metavar="NAME=PID",
                   help="Process to track for peak VRAM, e.g. --gpu-pid llm=12345. Repeatable. "
                        "Total GPU memory is always tracked if an NVIDIA GPU is present.")


def base_url(host: str, port: int) -> str:
    return f"http://{host}:{port}"


def new_session() -> requests.Session:
    s = requests.Session()
    s.trust_env = False  # never route localhost traffic through a system proxy
    return s


def require_server(session: requests.Session, name: str, url: str, timeout: float = 5.0) -> None:
    """Exit with a clear message if nothing answers on `url` (any HTTP status counts as up)."""
    try:
        session.get(url, timeout=timeout)
    except requests.RequestException as e:
        sys.exit(f"[error] {name} server not reachable at {url} ({e.__class__.__name__}). "
                 f"Start it first (see Evaluation/README.md).")


def read_text_lines(path: Path) -> list[str]:
    with open(path, encoding="utf-8-sig") as f:
        return [ln.strip() for ln in f if ln.strip()]


def read_csv(path: Path) -> list[dict]:
    with open(path, encoding="utf-8-sig", newline="") as f:
        return list(csv.DictReader(f))


def write_csv(path: Path, rows: list[dict], fieldnames: Optional[list[str]] = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if fieldnames is None:
        fieldnames = list(rows[0].keys()) if rows else []
    with open(path, "w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames, extrasaction="ignore")
        w.writeheader()
        for r in rows:
            w.writerow(r)


def out_path(args, script_name: str, suffix: str) -> Path:
    tag = args.tag or script_name
    return Path(args.out_dir) / f"{tag}_{suffix}"


def save_run_metadata(args, script_name: str, extra: Optional[dict] = None) -> Path:
    meta = {
        "script": script_name,
        "timestamp": datetime.now().isoformat(timespec="seconds"),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "args": {k: (str(v) if isinstance(v, Path) else v) for k, v in vars(args).items()},
    }
    if extra:
        meta.update(extra)
    path = out_path(args, script_name, "run.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(meta, indent=2, default=str), encoding="utf-8")
    return path


# --------------------------------------------------------------------------
# Timing / statistics
# --------------------------------------------------------------------------
def now_ms() -> float:
    return time.perf_counter() * 1000.0


def stats(values: Iterable[float]) -> dict:
    """mean / median / std / p90 / p95 / min / max, ignoring None and NaN."""
    v = np.array([x for x in values if x is not None and not (isinstance(x, float) and math.isnan(x))],
                 dtype=float)
    if v.size == 0:
        return {"count": 0, "mean": float("nan"), "median": float("nan"), "std": float("nan"),
                "p90": float("nan"), "p95": float("nan"), "min": float("nan"), "max": float("nan")}
    return {"count": int(v.size), "mean": float(v.mean()), "median": float(np.median(v)),
            "std": float(v.std()), "p90": float(np.percentile(v, 90)),
            "p95": float(np.percentile(v, 95)), "min": float(v.min()), "max": float(v.max())}


def stats_rows(named_values: dict[str, list], group: str = "") -> list[dict]:
    """One summary row per metric (same layout as the thesis 'runtime_metrics_summary.csv')."""
    rows = []
    for metric, vals in named_values.items():
        s = stats(vals)
        row = {"Group": group, "Metric": metric}
        row.update({k: round(v, 4) if isinstance(v, float) else v for k, v in s.items()})
        rows.append(row)
    return rows


def print_table(rows: list[dict], title: str = "") -> None:
    if title:
        print(f"\n=== {title} ===")
    if not rows:
        print("(no data)")
        return
    cols = list(rows[0].keys())
    widths = {c: max(len(str(c)), *(len(str(r.get(c, ""))) for r in rows)) for c in cols}
    print("  ".join(str(c).ljust(widths[c]) for c in cols))
    for r in rows:
        print("  ".join(str(r.get(c, "")).ljust(widths[c]) for c in cols))


# --------------------------------------------------------------------------
# Audio helpers (no external dependency for WAV)
# --------------------------------------------------------------------------
def wav_info(data: bytes) -> tuple[float, int, int]:
    """(duration_s, sample_rate, channels) of a WAV byte string.

    Tolerant of streamed WAVs whose header carries a bogus data size
    (0 or 0xFFFFFFFF): the real payload length is used instead.
    """
    if data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        raise ValueError("not a RIFF/WAVE file")
    pos, channels, rate, bits, data_len = 12, 1, 0, 16, None
    while pos + 8 <= len(data):
        cid = data[pos:pos + 4]
        size = struct.unpack("<I", data[pos + 4:pos + 8])[0]
        body = pos + 8
        if cid == b"fmt ":
            _fmt, channels, rate, _br, _ba, bits = struct.unpack("<HHIIHH", data[body:body + 16])
        elif cid == b"data":
            remaining = len(data) - body
            data_len = remaining if size in (0, 0xFFFFFFFF) or size > remaining else size
            break
        pos = body + size + (size & 1)
    if not rate or data_len is None:
        raise ValueError("malformed WAV header")
    return data_len / (rate * channels * bits / 8), rate, channels


def audio_duration_s(path: Path) -> float:
    """Duration of a WAV or FLAC file in seconds."""
    path = Path(path)
    if path.suffix.lower() == ".wav":
        return wav_info(path.read_bytes())[0]
    import soundfile as sf  # needed only for non-WAV input (LibriSpeech .flac)
    return float(sf.info(str(path)).duration)


# --------------------------------------------------------------------------
# Text helpers mirroring the plugin
# --------------------------------------------------------------------------
def _remove_all(pattern: str, text: str) -> str:
    return re.sub(pattern, "", text)


def sanitize_asr_text(s: str) -> str:
    """UASRComponent::SanitizeString."""
    s = _remove_all(r"\[[^\]]*\]", s)
    s = _remove_all(r"\*[^\*]*\*", s)
    s = s.replace('"', "").replace("\n", " ").replace("\r", " ")
    return s.strip()


def sanitize_llm_text(s: str) -> str:
    """ULLMComponent::SanitizeString."""
    s = _remove_all(r"\[\[action: .*?\]\]", s)
    s = _remove_all(r"\[[^\]]*\]", s)
    s = _remove_all(r"\*[^\*]*\*", s)
    s = _remove_all(r"<[^>]*>", s)
    s = s.replace('"', "").replace("\n", " ").replace("\r", " ")
    return s.strip()


_ABBREVIATIONS = ("Mr.", "Mrs.", "Ms.", "Dr.", "Jr.")


class SentenceChunker:
    """Incremental sentence splitter, a port of ULLMComponent::HandleStreamChunk.

    feed(token) returns the chunks that became complete with this token.
    flush() emits the remainder once the stream is done.
    A chunk is everything up to the *last* delimiter ('.', '!', '?', ';', newline)
    in the accumulated text, ignoring a few abbreviations; chunks of length <= 1
    after sanitising are dropped, exactly as in the plugin.
    """

    DELIMS = ".!?;\n\r"

    def __init__(self) -> None:
        self.acc = ""

    def feed(self, token: str) -> list[str]:
        self.acc += token
        last = -1
        for i, ch in enumerate(self.acc):
            if ch in self.DELIMS:
                if ch == ".":
                    start = max(0, i - 8 + 1)
                    if any(self.acc[start:i + 1].endswith(a) for a in _ABBREVIATIONS):
                        continue
                last = i
        if last == -1:
            return []
        chunk, self.acc = self.acc[:last + 1], self.acc[last + 1:]
        chunk = sanitize_llm_text(chunk)
        return [chunk] if len(chunk) > 1 else []

    def flush(self) -> list[str]:
        chunk = sanitize_llm_text(self.acc)
        self.acc = ""
        return [chunk] if len(chunk) > 1 else []


def split_sentences(text: str) -> list[str]:
    """Sentence splitting used for RAG chunking (ULLMComponent::GenerateKnowledge)."""
    sentences, acc = [], ""
    n = len(text)
    for i, c in enumerate(text):
        acc += c
        if c in ".!?" and (i + 1 >= n or text[i + 1] in " \n\r\t"):
            s = acc.strip()
            if s:
                sentences.append(s)
            acc = ""
    if acc.strip():
        sentences.append(acc.strip())
    return sentences


def count_sentences(text: str) -> int:
    return max(1, len(split_sentences(text)))


# --------------------------------------------------------------------------
# GPU memory monitor
# --------------------------------------------------------------------------
class GpuMonitor:
    """Samples VRAM in a background thread and keeps the peaks.

    Per-process numbers need `pynvml` (pip install nvidia-ml-py) and are driver
    dependent (on Windows/WDDM some drivers report no per-process memory);
    total GPU memory used is always recorded when an NVIDIA GPU is present.
    Report the *delta* peak - baseline for a given server, or run one server at a time.
    """

    def __init__(self, pids: Optional[dict[str, int]] = None, interval_s: float = 0.25) -> None:
        self.pids = pids or {}
        self.interval = interval_s
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self.available = False
        self.baseline_mb: Optional[float] = None
        self.peak_total_mb = 0.0
        self.peak_by_name: dict[str, float] = {n: 0.0 for n in self.pids}
        self._nvml = None
        try:
            import pynvml  # type: ignore
            pynvml.nvmlInit()
            self._nvml = pynvml
            self._handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            self.available = True
        except Exception:
            self._nvml = None
            self.available = self._smi_total() is not None

    @staticmethod
    def parse_pid_args(items: list[str]) -> dict[str, int]:
        out = {}
        for it in items:
            if "=" not in it:
                sys.exit(f"[error] --gpu-pid expects NAME=PID, got '{it}'")
            name, pid = it.split("=", 1)
            out[name.strip()] = int(pid)
        return out

    def _smi_total(self) -> Optional[float]:
        try:
            r = subprocess.run(["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                               capture_output=True, text=True, timeout=5)
            return float(r.stdout.strip().splitlines()[0]) if r.returncode == 0 else None
        except Exception:
            return None

    def _sample(self) -> None:
        if self._nvml is not None:
            nv = self._nvml
            total = nv.nvmlDeviceGetMemoryInfo(self._handle).used / 2**20
            procs = {}
            for getter in (nv.nvmlDeviceGetComputeRunningProcesses, nv.nvmlDeviceGetGraphicsRunningProcesses):
                try:
                    for p in getter(self._handle):
                        procs[p.pid] = max(procs.get(p.pid, 0), (p.usedGpuMemory or 0) / 2**20)
                except Exception:
                    pass
            for name, pid in self.pids.items():
                self.peak_by_name[name] = max(self.peak_by_name[name], procs.get(pid, 0.0))
        else:
            total = self._smi_total() or 0.0
        if self.baseline_mb is None:
            self.baseline_mb = total
        self.peak_total_mb = max(self.peak_total_mb, total)

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self._sample()
            except Exception:
                pass
            self._stop.wait(self.interval)

    def __enter__(self) -> "GpuMonitor":
        if self.available:
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)

    def report(self) -> dict:
        if not self.available:
            return {"gpu_monitor": "unavailable (no NVIDIA GPU / nvidia-smi / pynvml found)"}
        rep = {"gpu_baseline_used_mb": round(self.baseline_mb or 0.0, 1),
               "gpu_peak_total_used_mb": round(self.peak_total_mb, 1)}
        for name, v in self.peak_by_name.items():
            rep[f"gpu_peak_{name}_mb"] = round(v, 1)
        return rep


# --------------------------------------------------------------------------
# Server clients - one class per local service, same wire format as the plugin
# --------------------------------------------------------------------------
class AsrClient:
    """whisper.cpp server, POST /inference (ASRComponent::TranscribeAudio).

    mode='path'   : the 'file' form field carries the *path* of the audio file as plain text,
                    exactly as the plugin does. whisper-server hands that string to
                    read_audio_data(), which opens it from disk, so server and client must
                    share a filesystem (always true locally).
    mode='upload' : the audio bytes are uploaded as a regular multipart file. Use this if the
                    server runs on another machine or inside a container.
    """

    def __init__(self, session: requests.Session, url: str, mode: str = "path") -> None:
        self.s, self.url, self.mode = session, url.rstrip("/") + "/inference", mode

    def transcribe(self, audio_path: Path, timeout: float = 300.0) -> tuple[str, float]:
        audio_path = Path(audio_path).resolve()
        form = {"temperature": (None, "0.0"), "temperature_inc": (None, "0.2"),
                "response_format": (None, "text")}
        if self.mode == "path":
            files = {"file": (None, str(audio_path)), **form}
            t0 = now_ms()
            r = self.s.post(self.url, files=files, timeout=timeout)
        else:
            with open(audio_path, "rb") as fh:
                files = {"file": (audio_path.name, fh), **form}
                t0 = now_ms()
                r = self.s.post(self.url, files=files, timeout=timeout)
        dt = now_ms() - t0
        r.raise_for_status()
        return sanitize_asr_text(r.text), dt


class TtsClient:
    """Kokoro-FastAPI, POST /v1/audio/speech (TTSComponent::CreateSoundWave)."""

    def __init__(self, session: requests.Session, url: str, voice: str) -> None:
        self.s, self.url, self.voice = session, url.rstrip("/") + "/v1/audio/speech", voice

    def synthesize(self, text: str, voice: Optional[str] = None, timeout: float = 120.0) -> tuple[bytes, float]:
        body = {"input": text, "voice": voice or self.voice, "response_format": "wav"}
        t0 = now_ms()
        r = self.s.post(self.url, json=body, timeout=timeout)
        dt = now_ms() - t0
        r.raise_for_status()
        if not r.content:
            raise RuntimeError("TTS server returned an empty body")
        return r.content, dt


class LipSyncClient:
    """NeuroSync local API, POST /audio_to_blendshapes (TTSComponent::PlaySoundWithNeuroSync)."""

    def __init__(self, session: requests.Session, url: str) -> None:
        self.s, self.url = session, url.rstrip("/") + "/audio_to_blendshapes"

    def blendshapes(self, wav_bytes: bytes, timeout: float = 120.0) -> tuple[list, float]:
        t0 = now_ms()
        r = self.s.post(self.url, data=wav_bytes,
                        headers={"Content-Type": "application/octet-stream"}, timeout=timeout)
        dt = now_ms() - t0
        r.raise_for_status()
        frames = r.json().get("blendshapes")
        if frames is None:
            raise RuntimeError("NeuroSync response has no 'blendshapes' field")
        return frames, dt


def cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    va, vb = np.asarray(a, dtype=np.float64), np.asarray(b, dtype=np.float64)
    den = np.linalg.norm(va) * np.linalg.norm(vb)
    return float(va @ vb / den) if den > 1e-7 else 0.0


class LlmClient:
    """llama.cpp chat server + optional RAG, mirroring LLMComponent.

    Request body is exactly what ULLMComponent::CreateJsonRequest sends: only `stream` and
    `messages` - no sampling parameters, so the server defaults apply (set them on llama-server).

    RAG (rag_mode 'embedding' or 'rerank') follows SendChatMessage: the question is embedded,
    cosine top-k chunks above `threshold` are kept, optionally reranked to top-n, and appended
    to the system message after 'Answer questions using the provided context:'.
    """

    CONTEXT_HEADER = "\n\nAnswer questions using the provided context: \n"

    def __init__(self, session: requests.Session, host: str, port: int, *, system_prompt: str = "",
                 rag_mode: str = "off", embedding_port: int = DEFAULT_PORTS["embedding"],
                 reranker_port: int = DEFAULT_PORTS["reranker"], knowledge_path: Optional[Path] = None,
                 top_k: int = 5, top_n: int = 3, sentences_per_chunk: int = 2, sentence_overlap: int = 1,
                 threshold: float = 0.5) -> None:
        assert rag_mode in ("off", "embedding", "rerank")
        self.s = session
        self.chat_url = f"{base_url(host, port)}/v1/chat/completions"
        self.emb_url = f"{base_url(host, embedding_port)}/v1/embeddings"
        self.rerank_url = f"{base_url(host, reranker_port)}/v1/rerank"
        self.rag_mode = rag_mode
        self.top_k, self.top_n, self.threshold = top_k, top_n, threshold
        self.sentences_per_chunk, self.sentence_overlap = sentences_per_chunk, sentence_overlap
        self.knowledge_path = knowledge_path
        self._base_system = system_prompt + (self.CONTEXT_HEADER if rag_mode != "off" else "")
        self.system = self._base_system
        self.history: list[dict] = []
        self.index: list[tuple[str, list[float]]] = []

    # -- conversation state ------------------------------------------------
    def reset(self) -> None:
        """ULLMComponent::ClearChatHistory (also drops retrieved context from the system message)."""
        self.history, self.system = [], self._base_system

    # -- RAG ---------------------------------------------------------------
    def embed(self, text: str) -> list[float]:
        r = self.s.post(self.emb_url, json={"input": text}, timeout=120)
        r.raise_for_status()
        return r.json()["data"][0]["embedding"]

    def build_index(self) -> float:
        """Chunk and embed the knowledge base (ULLMComponent::GenerateKnowledge). Returns seconds."""
        if self.rag_mode == "off":
            return 0.0
        if not self.knowledge_path:
            sys.exit("[error] RAG enabled but no --knowledge file given")
        t0 = time.perf_counter()
        sents = split_sentences(Path(self.knowledge_path).read_text(encoding="utf-8-sig"))
        step = max(1, self.sentences_per_chunk - self.sentence_overlap)
        self.index = []
        for i in range(0, len(sents), step):
            chunk = " ".join(sents[i:i + self.sentences_per_chunk])
            self.index.append((chunk, self.embed(chunk)))
        return time.perf_counter() - t0

    def retrieve(self, question: str) -> tuple[list[str], float, float]:
        """Returns (documents, embedding_ms, reranking_ms)."""
        t0 = now_ms()
        q = self.embed(question)
        t_emb = now_ms() - t0
        scored = sorted(((cosine(q, e), t) for t, e in self.index), key=lambda x: -x[0])
        docs = [t for sc, t in scored[:self.top_k] if sc >= self.threshold]
        t_rer = 0.0
        if self.rag_mode == "rerank" and docs:
            t1 = now_ms()
            r = self.s.post(self.rerank_url, json={"query": question, "top_n": self.top_n, "documents": docs},
                            timeout=120)
            r.raise_for_status()
            res = sorted(r.json()["results"], key=lambda x: -x["relevance_score"])
            docs = [docs[x["index"]] for x in res[:self.top_n]]
            t_rer = now_ms() - t1
        return docs, t_emb, t_rer

    # -- chat --------------------------------------------------------------
    def ask(self, question: str, *, stream: bool = True,
            on_chunk: Optional[Callable[[str, float], None]] = None, timeout: float = 600.0) -> dict:
        """Send one user turn. All times are ms since the call started (i.e. including RAG).

        Returns dict(answer, chunks, total_ms, first_token_ms, first_chunk_ms, embedding_ms,
        reranking_ms, docs). `on_chunk(text, t_ms)` is called for every sentence chunk when streaming.
        """
        t0 = now_ms()
        self.history.append({"role": "user", "content": question})
        docs, t_emb, t_rer = [], 0.0, 0.0
        if self.rag_mode != "off":
            docs, t_emb, t_rer = self.retrieve(question)
            for d in docs:
                if d not in self.system:
                    self.system += d + "\n"
        messages = ([{"role": "system", "content": self.system}] if self.system else []) + self.history
        body = {"stream": stream, "messages": messages}

        res = {"docs": docs, "embedding_ms": t_emb, "reranking_ms": t_rer,
               "first_token_ms": None, "first_chunk_ms": None, "chunks": []}
        if not stream:
            r = self.s.post(self.chat_url, json=body, timeout=timeout)
            r.raise_for_status()
            raw = r.json()["choices"][0]["message"]["content"]
            res["total_ms"] = now_ms() - t0
            answer = sanitize_llm_text(raw)
        else:
            chunker, raw_parts = SentenceChunker(), []

            def emit(chs: list[str]) -> None:
                for c in chs:
                    t = now_ms() - t0
                    if res["first_chunk_ms"] is None:
                        res["first_chunk_ms"] = t
                    res["chunks"].append(c)
                    if on_chunk:
                        on_chunk(c, t)

            with self.s.post(self.chat_url, json=body, stream=True, timeout=timeout,
                             headers={"Accept": "text/event-stream"}) as r:
                r.raise_for_status()
                for line in r.iter_lines(decode_unicode=False):
                    if not line.startswith(b"data:"):
                        continue
                    payload = line[5:].strip()
                    if payload == b"[DONE]":
                        break
                    try:
                        choice = json.loads(payload)["choices"][0]
                    except (ValueError, KeyError, IndexError):
                        continue
                    tok = (choice.get("delta") or {}).get("content") or ""
                    if tok:
                        if res["first_token_ms"] is None:
                            res["first_token_ms"] = now_ms() - t0
                        raw_parts.append(tok)
                        emit(chunker.feed(tok))
                emit(chunker.flush())
            res["total_ms"] = now_ms() - t0
            raw = "".join(raw_parts)
            answer = sanitize_llm_text(raw)
        self.history.append({"role": "assistant", "content": answer})
        res["answer"] = answer
        return res

    def server_props(self) -> dict:
        """Best-effort snapshot of llama-server /props (model, context size) for the run metadata."""
        try:
            r = self.s.get(self.chat_url.replace("/v1/chat/completions", "/props"), timeout=5)
            return r.json() if r.ok else {}
        except Exception:
            return {}


def add_llm_args(p: argparse.ArgumentParser) -> None:
    """LLM / RAG options shared by eval_llm.py and eval_e2e.py (defaults = plugin defaults)."""
    g = p.add_argument_group("LLM / RAG")
    g.add_argument("--system-prompt-file", type=Path, default=DATA_DIR / "system_prompt.txt",
                   help="Character system prompt (the plugin's LLMComponent::SystemMessage).")
    g.add_argument("--rag", choices=["off", "embedding", "rerank"], default="rerank",
                   help="RAG mode: off | embedding | rerank (embedding + reranker). Default rerank.")
    g.add_argument("--knowledge", type=Path, default=DATA_DIR / "knowledgebase.txt",
                   help="Knowledge base text file (LLMComponent::KnowledgePath).")
    g.add_argument("--top-k", type=int, default=5, help="EmbeddingTopK (default 5).")
    g.add_argument("--top-n", type=int, default=3, help="RerankingTopN (default 3).")
    g.add_argument("--sentences-per-chunk", type=int, default=2, help="SentencesPerChunk (default 2).")
    g.add_argument("--sentence-overlap", type=int, default=1, help="SentenceOverlap (default 1).")
    g.add_argument("--similarity-threshold", type=float, default=0.5, help="SimilarityThreshold (default 0.5).")


def make_llm(args, session: requests.Session) -> LlmClient:
    prompt = ""
    if Path(args.system_prompt_file).exists():  # '#' lines are comments and are not sent to the model
        lines = Path(args.system_prompt_file).read_text(encoding="utf-8-sig").splitlines()
        prompt = "\n".join(l for l in lines if not l.lstrip().startswith("#")).strip()
    return LlmClient(session, args.host, args.llm_port, system_prompt=prompt, rag_mode=args.rag,
                     embedding_port=args.embedding_port, reranker_port=args.reranker_port,
                     knowledge_path=args.knowledge, top_k=args.top_k, top_n=args.top_n,
                     sentences_per_chunk=args.sentences_per_chunk, sentence_overlap=args.sentence_overlap,
                     threshold=args.similarity_threshold)


def check_llm_servers(session: requests.Session, args) -> None:
    require_server(session, "LLM (llama-server)", base_url(args.host, args.llm_port))
    if args.rag != "off":
        require_server(session, "embedding (llama-server --embedding)", base_url(args.host, args.embedding_port))
    if args.rag == "rerank":
        require_server(session, "reranker (llama-server --reranking)", base_url(args.host, args.reranker_port))
