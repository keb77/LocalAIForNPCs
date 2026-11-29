# Results: RTX 5090 (university PC), original thesis logs

These are the **original, unconverted logs** behind the numbers in the paper. They were produced
during the thesis work by the Unreal Engine plugin and by ad-hoc notebooks/scripts, **not** by the
standalone Python harness in `Evaluation/` (whose output is in `../RX9070XT/`).
File formats therefore differ from the harness output and are kept exactly as recorded, so nothing has been
re-computed or re-formatted.

- Hardware: AMD Ryzen 9 9900X3D, 64 GB RAM, NVIDIA GeForce RTX 5090 (32 GB), Windows.
- All timings were taken inside the Unreal Engine plugin; durations are in milliseconds unless the column says otherwise.
- VRAM usage of each component was recorded manually and is reported in Tables 1 and 2 of the paper; there is no file for it here.
- The NVIDIA Audio2Face start-up latency (about 0.5 s before the animation starts) was also recorded manually in the Unreal editor, since Audio2Face only runs inside Unreal; there is no file for it here.

## Contents and paper mapping

| Folder | Files | Used for |
|---|---|---|
| `asr/` | `WhisperEvaluation<Size>[Q5\|Q8]_{Detailed,Summary}.csv` (18 configs: Tiny/Base/Small/Medium/Large/Turbo x none/Q5/Q8) | Table 1 (the paper reports the Q5 models) |
| `llm/` | `LlamaResults<Size><Q4\|Q8>_evaluated_judged.csv` (13 models), `metrics_summary.csv` | Table 2 (`metrics_summary.csv`), Fig. 2 (`Correct`/`Good` columns) |
| `tts/` | `<voice>_per_item.csv`, `<voice>_duration_stats.csv`, `<voice>_summary.csv`, `<voice>_neurosync.csv` (voices `af_bella`, `am_michael`) | Table 3 / MOS / WER (voice `am_michael`), NeuroSync latency (`*_neurosync.csv`) |
| `e2e/` | `E2EResultsStream.csv`, `E2EResultsNoStream.csv` | Table 4 |

## Notes on individual files

- **ASR**: `Detailed` = per-utterance rows (280 LibriSpeech test-clean utterances), `Summary` = one row per duration bin. `DurationMs` is about 340 ms for almost every clip regardless of its length: Whisper encodes audio in fixed 30-second windows (shorter clips are padded), so the cost per request is roughly constant for clips under 30 s.
- **LLM**: each `*_evaluated_judged.csv` merges two original files on row order (verified identical question order): the timing/token-containment log (`Question, Answer, TotalTime, FirstChunkTime, FirstTokenTime, EmbeddingTime, RerankingTime, Token Containment`) and the LLM-judge output (`GroundTruth, Correct, Good`).
- **TTS**: 300 prompts (Harvard sentences, 100 each of 1, 2 and 4 sentences), voices `af_bella` and `am_michael`.
  - `<voice>_per_item.csv`: one row per prompt (`Input, DurationMs, AudioPath, mos_pred, Transcription, WER, CER`); `mos_pred` is the NISQA prediction, WER/CER come from transcribing the audio with Whisper.
  - `<voice>_duration_stats.csv`: mean / median / p90 / max of `DurationMs` per sentence count.
  - `<voice>_summary.csv`: `Global` and per-sentence-count rows with `AverageDurationS, WordsPerSecond, RealTimeFactor, MOS, WER, CER`.
  - `<voice>_neurosync.csv`: NeuroSync lip-sync latency per prompt (`AudioLength` in seconds, `DurationMs` in ms).
- **E2E**: the columns are `Response, TotalTime, ChunkTime`. Values are in ms. The streaming file uses `ChunkTime` (time to the first playable sentence), the non-streaming file uses `TotalTime`; the unused column is 0. Each file has 69 rows: the question "What is a computer?" is missing from these runs (the harness in `Evaluation/` uses all 70).

For a reproducible re-run with the standalone scripts, see `Evaluation/README.md` and the harness results in `../RX9070XT/`.
