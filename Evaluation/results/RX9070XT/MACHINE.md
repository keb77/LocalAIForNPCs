# Test machine: AMD Radeon RX 9070 XT (RX9070XT)

Results in this folder were produced on 2026-11-23 on one desktop PC (Windows). Machine ID: `RX9070XT`.

| Component | Details |
|---|---|
| CPU | AMD Ryzen 7 9800X3D, 8 cores |
| RAM | 32 GB DDR5 |
| GPU | AMD Radeon RX 9070 XT |
| OS | Windows (build 10.0.26200) |
| Python | 3.11.9 (harness), 3.9 (NISQA venv, CPU PyTorch 1.13.1) |

## Software and where it ran

| Stage | Software / model | Backend |
|---|---|---|
| ASR | whisper.cpp v1.8.0 (`whisper-server -nc`), `ggml-large-v3-turbo-q5_0` | Vulkan (GPU) |
| LLM | llama.cpp b6708 (`llama-server`, win-vulkan-x64), Qwen2.5-14B-Instruct Q4_K_M, context 8192, `-ngl 99` | Vulkan (GPU) |
| Embedding | llama.cpp b6708, bge-m3 Q8_0 | Vulkan (GPU) |
| Reranker | llama.cpp b6708, bge-reranker-v2-m3 Q8_0 (only in the `llm_rerank_*` run) | Vulkan (GPU) |
| TTS | Kokoro-FastAPI (`start-cpu.ps1`), voices af_bella and am_michael | **CPU** |
| Lip-sync | NeuroSync Local API from [its-DeFine/NeuroSync-Core](https://github.com/its-DeFine/NeuroSync-Core), commit `9c54658` (last commit before the fork; the original `AnimaVR/NeuroSync_Local_API` repository was deleted) | **CPU** |
| MOS | NISQA, `nisqa_tts.tar` | **CPU** |

## Differences from the paper setup

The paper used an NVIDIA RTX 5090 with every model on the GPU. Here TTS and lip-sync run on the
CPU, because the NVIDIA-only builds were not usable on AMD, so those latencies are **not comparable** with the paper
tables (the paper's original logs are in `../RTX5090/`). GPU memory was not recorded (the GPU monitor reports "unavailable" on AMD).

## Runs

| Files (prefix) | Script and options |
|---|---|
| `asr_whisper-large-v3-turbo-q5_*` | `eval_asr.py`, 280 LibriSpeech test-clean utterances, path mode, `whisper-server` started with `-nc` (see the README). |
| `llm_rerank_qwen2.5-14b-q4_*` | `eval_llm.py`, streaming, `--rag rerank` (top-k 5, top-n 3) |
| `tts_intelligibility_*` | `eval_tts.py --intelligibility` (WER/CER via whisper-server), 150 prompts x 2 voices |
| `tts_nisqa_*` | `eval_tts.py --nisqa-dir ...` (MOS), same prompts; `tts_nisqa_raw_*` are NISQA's own outputs |
| `lipsync_neurosync_*` | `eval_lipsync.py`, 300 TTS clips (voice am_michael is used for synthesis when missing) |
| `e2e_stream_embedding_*`, `e2e_nostream_embedding_*` | `eval_e2e.py --stream / --no-stream --rag embedding`, 70 questions |
