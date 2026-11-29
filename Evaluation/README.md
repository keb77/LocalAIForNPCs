# Evaluation

Standalone benchmarks for the LocalAIForNPCs pipeline. They talk to the same local servers as the
plugin (whisper.cpp, llama.cpp, Kokoro-FastAPI, NeuroSync) with the same requests, so the numbers can
be reproduced **without Unreal Engine**.

| Script | Component | What it measures |
|---|---|---|
| `eval_asr.py` | ASR (whisper.cpp) | WER, CER, real-time factor, per audio-length bin |
| `eval_llm.py` | LLM + RAG (llama.cpp) | Answers, total / first-token / first-sentence latency, embedding and reranking time, token containment vs. ground truth |
| `eval_tts.py` | TTS (Kokoro-FastAPI) | Synthesis time, RTF, per sentence count; optional WER (via Whisper) and MOS (NISQA) |
| `eval_lipsync.py` | Lip-sync (NeuroSync) | Audio → blendshape latency vs. audio length, output sanity checks |
| `eval_e2e.py` | Whole pipeline | Speech in → ASR → LLM/RAG → TTS → NeuroSync: latency to first playable sentence, with and without streaming |

NVIDIA Audio2Face only runs inside Unreal, so it is not covered; measure it in the editor (the paper's value, about 0.5 s
before the animation starts, was recorded manually this way).

`make_asr_subset.py` prepares the ASR dataset (see below). `common.py` holds the shared code (server clients, the plugin's sentence chunking / text sanitising /
RAG logic, statistics, VRAM sampling).

Which script backs which result of the paper:

| Script | Paper |
|---|---|
| `eval_asr.py` | Table 1 (ASR accuracy and real-time factor) |
| `eval_llm.py` | Table 2 (LLM latency) and Fig. 2 (answer quality) |
| `eval_tts.py` | Table 3 (TTS latency, MOS and WER) |
| `eval_lipsync.py` | NeuroSync latency reported in the TTS / lip-sync section |
| `eval_e2e.py` | Table 4 (end-to-end latency, streaming vs. non-streaming) |

## Setup

The scripts need **Python 3.10 or newer** (3.11 was used). They are plain Python and were run on Windows; they
should work on Linux/macOS as well, but this was not tested. Create a virtual environment and install the requirements:

```bash
cd Evaluation
python -m venv .venv
.venv\Scripts\Activate.ps1        # Windows PowerShell (Linux/macOS: source .venv/bin/activate)
pip install -r requirements.txt
```
If PowerShell refuses to run `Activate.ps1` ("running scripts is disabled on this system"), allow it for the current
window first with `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass`.

Start only the servers a script needs (default ports are the plugin's defaults):

| Server | Port | Example |
|---|---|---|
| whisper.cpp | 8000 | `whisper-server -m models/ggml-large-v3-turbo-q5_0.bin --port 8000 -nc` (see the note on `-nc` below) |
| llama.cpp (chat) | 8080 | `llama-server -m qwen2.5-14b-instruct-q4_k_m.gguf --port 8080 -c 8192 -ngl 99` |
| llama.cpp (embedding) | 8081 | `llama-server -m bge-m3-q8_0.gguf --port 8081 --embedding` |
| llama.cpp (reranker) | 8082 | `llama-server -m <reranker>.gguf --port 8082 --reranking` |
| Kokoro-FastAPI | 8880 | `start-gpu` (or `start-cpu`) |
| NeuroSync local API | 8881 | `python neurosync_local_api.py`, from [NeuroSync-Core](https://github.com/its-DeFine/NeuroSync-Core) at commit `9c54658` (see below) |

Setup of each server, with the recommended models, is described in the [main README](../README.md#external-dependencies).
The models used in the paper are
[`ggml-large-v3-turbo-q5_0.bin`](https://huggingface.co/ggerganov/whisper.cpp/tree/main),
[Qwen2.5-14B-Instruct Q4_K_M](https://huggingface.co/Qwen/Qwen2.5-14B-Instruct-GGUF),
[bge-m3 Q8_0](https://huggingface.co/gpustack/bge-m3-gguf) and
[bge-reranker-v2-m3 Q8_0](https://huggingface.co/gpustack/bge-reranker-v2-m3-GGUF). Points that matter here:

- **whisper-server**: always start it with `-nc` and restart it before each test (see [Known limitations](#known-limitations)).
- **Kokoro-FastAPI**: the start script downloads the model on its first run. If Kokoro reports
  "Model files not found", run the start script once with internet access (or its `download_model.py` step).
- **NeuroSync**: `neurosync_local_api.py` listens on port **5000** by default, while the scripts (like the plugin)
  default to **8881**. Either change the port at the bottom of `neurosync_local_api.py` to 8881, or pass
  `--lipsync-port 5000` to `eval_lipsync.py` and `eval_e2e.py` (the `RX9070XT` runs used the latter). Use Python 3.10+
  for its environment (with older versions the `click` package fails with a `SyntaxError`).

Versions used for the paper: whisper.cpp v1.8.0, llama.cpp b6708, Kokoro-FastAPI `88dcf00`,
NeuroSync Local API `56f1ada` (original repository, no longer available; see below). Pass `--host` / `--<name>-port` if your setup differs.

The original NeuroSync Local API repository (`AnimaVR/NeuroSync_Local_API`) has since been deleted. An archived copy
is available as a fork at [its-DeFine/NeuroSync-Core](https://github.com/its-DeFine/NeuroSync-Core); commit `9c54658` is the last commit before the fork
diverged, i.e. the original code, and is the version used for the `RX9070XT` re-runs.

## Running

Every script writes to `Evaluation/results/` (`--out-dir`) a `<tag>_per_item.csv`, a `<tag>_summary.csv`
and a `<tag>_run.json` with the arguments, platform and server info. Use a descriptive `--tag`
(e.g. `qwen2.5-14b-q4`); results of one run are never mixed with another.

**Order.** To reproduce everything, run the scripts in this order; each needs only the servers listed:

1. `eval_asr.py`: whisper-server.
2. `eval_llm.py`: llama-server (chat) + embedding server, + reranker server for `--rag rerank`.
3. `eval_tts.py`: Kokoro-FastAPI, + whisper-server for `--intelligibility`; NISQA for MOS (no server).
4. `eval_lipsync.py`: NeuroSync. It reuses the WAVs written by `eval_tts.py` (if they are missing it synthesises
   them with Kokoro, voice `am_michael`, so Kokoro must be running too).
5. `eval_e2e.py`: all of them (whisper, llama chat + embedding (+ reranker), Kokoro, NeuroSync).

Restart whisper-server (with `-nc`) before steps 1, 3 and 5.

**ASR**: the paper used a random sample of [LibriSpeech](https://www.openslr.org/12) test-clean (280 utterances,
about 50 per duration bin). The sampling was not seeded, so the exact utterances are listed in `data/asr_subset.txt`
and rebuilt from a local copy of test-clean (`test-clean.tar.gz`, ~350 MB, keep it outside the repository):
```bash
python make_asr_subset.py --librispeech-root /path/to/LibriSpeech/test-clean --out-dir /path/to/asr_subset
python eval_asr.py --dataset /path/to/asr_subset --tag whisper-large-v3-turbo-q5
```
Restart `whisper-server` with each model/quantisation and repeat with a new `--tag`. To evaluate all of test-clean
instead, pass its folder straight to `--dataset` (the numbers will then not be directly comparable with the paper).

**LLM**: one model/quantisation/context size per run. Start `llama-server` (plus the embedding and reranker servers for RAG), then
```bash
python eval_llm.py --tag qwen2.5-14b-q4            # streaming, embedding + reranker RAG (defaults)
python eval_llm.py --tag qwen2.5-14b-q4-nostream --no-stream
python eval_llm.py --tag qwen2.5-3b-q4-norag --rag off
```
`--rag` selects the retrieval mode, for both `eval_llm.py` and `eval_e2e.py`: `off`, `embedding` (embedding server only)
or `rerank` (embedding + reranker, the default). These match the plugin's `RagMode` values `Disabled`, `Embedding` and
`Embedding + Reranker`. The archived `RX9070XT` LLM run used `--rag rerank`, the E2E runs `--rag embedding`.
The other RAG options (`--top-k`, `--top-n`, `--sentences-per-chunk`, ...) default to the plugin's defaults.
Questions and ground truths are in `data/llm_questions.csv` (50 domain, 10 out-of-scope, 10 persona);
the knowledge base is `data/knowledgebase.txt`. The `Acceptable` column is empty on purpose: the paper's
judgement was manual.

**TTS**:
```bash
python eval_tts.py --voice af_bella am_michael                 # latency only
python eval_tts.py --intelligibility --asr-port 8000           # + WER through a whisper server
python eval_tts.py --nisqa-dir /path/to/NISQA --nisqa-python /path/to/nisqa-env/python   # + predicted MOS
```
Prompts are the 150 Harvard-sentence inputs (50 of 1, 2 and 4 sentences) in `data/tts_inputs.txt`;
the generated WAVs are kept in `results/tts_audio/` and reused by the lip-sync script. The thesis runs behind the
paper used a longer set of 300 prompts (100 of 1, 2 and 4 sentences; see `results/RTX5090/`), so the counts differ;
pass another file with `--inputs` to change the set.

*NISQA (predicted MOS)* runs in its own Python environment, because it needs an old PyTorch:

1. `git clone https://github.com/gabrielmittag/NISQA` (the TTS weights `weights/nisqa_tts.tar` are included).
2. Create a **Python 3.9** environment for it (conda is not needed, e.g. `py -3.9 -m venv nisqa-env`), install
   PyTorch 1.13.1 (the CPU build is enough) and the other packages listed in NISQA's `env.yml` with `pip`.
3. Pass the folder and that environment's interpreter to `eval_tts.py` with `--nisqa-dir` and `--nisqa-python`
   (on Windows, e.g. `C:\path\to\nisqa-env\Scripts\python.exe`).

**Lip-sync (NeuroSync)**:
```bash
python eval_lipsync.py --tag neurosync
```

**End-to-end**:
```bash
python eval_e2e.py --stream    --rag embedding --tag e2e-stream-embedding
python eval_e2e.py --no-stream --rag embedding --tag e2e-nostream-embedding
```
The questions are spoken by Kokoro (cached in `results/e2e_audio/`) and fed through ASR → LLM/RAG → TTS → NeuroSync.

**VRAM**: add `--gpu-pid name=PID` (repeatable) to any script to record the peak VRAM of a server process;
total GPU memory is always recorded when an NVIDIA GPU is present. Run one server at a time, or compare
against `gpu_baseline_used_mb`, to attribute memory to a component.

## What exactly is measured

- Times are wall-clock round trips from the client, in milliseconds (seconds in the TTS/E2E headline tables).
- **LLM**: the clock starts when the question is submitted, so embedding and reranking are included. *First sentence*
  is the first chunk emitted by a port of `ULLMComponent::HandleStreamChunk`, i.e. when TTS could start.
  The request body is exactly `stream` + `messages`; sampling parameters are the `llama-server` defaults.
- **E2E**: the clock starts when the ASR request is sent and stops when the first sentence's audio **and**
  lip-sync data are ready. Microphone capture, VAD silence threshold and in-engine playback are not included.
- **ASR**: the plugin sends the *path* of the audio file in the `file` field and whisper-server reads it from
  disk; this is the default (`--asr-mode path`). Use `--asr-mode upload` for a remote server or container.
- **Lip-sync**: NeuroSync returns 68 values per frame: the 61 LiveLink face/head/eye values (indices 0-60) followed by 7 emotion scores
  (Angry, Disgusted, Fearful, Happy, Neutral, Sad, Surprised; indices 61-67). The plugin's LiveLink sender
  (`Source/ThirdParty/NeuroSync`) uses the first 51 values for the face and the emotion scores to pick an overlay.
- Each script runs `--warmup` untimed requests first (default 1, 2 for NeuroSync) so model loading is not counted.

## Test machines

Every `results/<tag>_run.json` records the exact arguments, Python and OS of a run; the hardware is described here.

| ID | CPU | RAM | GPU | Notes |
|---|---|---|---|---|
| `RX9070XT` | AMD Ryzen 7 9800X3D (8 cores) | 32 GB DDR5 | AMD Radeon RX 9070 XT | Windows. ASR, LLM, embedding and reranker on the GPU through Vulkan builds (whisper.cpp v1.8.0, llama.cpp b6708); Kokoro, NeuroSync and NISQA on the **CPU**. GPU memory was not recorded. |
| `RTX5090` | AMD Ryzen 9 9900X3D | 64 GB | NVIDIA GeForce RTX 5090 | Windows. The machine used for the paper, all models on the GPU. Original thesis logs, **not converted** to the harness format (measured inside the Unreal Engine plugin): see [`results/RTX5090/README.md`](results/RTX5090/README.md). |

Software used on `RX9070XT`: `whisper-server` with `ggml-large-v3-turbo-q5_0`; `llama-server` with Qwen2.5-14B-Instruct
Q4_K_M (8k context) and bge-m3 Q8_0 (embeddings), plus bge-reranker-v2-m3 Q8_0 for the `rerank` runs;
Kokoro-FastAPI (`start-cpu.ps1`); NeuroSync Local API from [its-DeFine/NeuroSync-Core](https://github.com/its-DeFine/NeuroSync-Core) at commit `9c54658` (port 5000); NISQA `nisqa_tts.tar`.

Latencies depend heavily on the hardware and on which stages run on the GPU, so numbers from different machines
must not be compared directly. Archived runs are kept per machine, with a `MACHINE.md` next to them,
in `results/<machine ID>/` (for example `results/RX9070XT/`), where the machine ID is the GPU name, using the file names
`<stage>_<variant>_<per_item|summary|run>` (except `RTX5090`, which keeps the original thesis file names).

## Known limitations

- `data/system_prompt.txt` is a **reconstruction** of the character prompt: the original Blueprint prompt used for the
  paper experiments was not preserved, so LLM answers and quality scores may differ slightly from the published ones.
  Lines starting with `#` are ignored.
- Per-process VRAM readings depend on the driver (on Windows/WDDM some report none, and the monitor is unavailable
  on AMD GPUs).
- **whisper-server context (`-nc`).** Start `whisper-server` with `-nc` (`--no-context`) and restart it before each
  test. With the default settings the server appears to carry text from earlier requests into later ones: on
  `RX9070XT` this produced repeated transcripts of earlier audio (for example one LibriSpeech file transcribed as
  its sentence repeated 16 times, and "What is the most extraordinary burial found there?" returned for 62 of 70
  spoken questions in one E2E run), which inflated the ASR/TTS WER and made E2E answers unrelated to the question.
  The archived ASR, E2E and TTS-WER results were produced with a fresh server started with `-nc` and show no such
  errors. The servers for the paper's experiments were started with `-nc` as well. The cause is probable rather
  than proven: it is inferred from the reruns being clean.
- The `RTX5090` results are the original thesis logs, measured inside Unreal Engine with an earlier in-engine harness, so their
  formats and some details differ from this harness. See `results/RTX5090/README.md`.
- Token containment is a rough automatic proxy; only the `domain` questions have a meaningful ground truth.
