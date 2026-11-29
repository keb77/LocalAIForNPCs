# LocalAIForNPCs

An Unreal Engine plugin that brings fully **local AI-driven interactions** to your NPCs.  
Includes **ASR**, **LLM (with optional RAG)**, **TTS**, and **LipSync** capabilities, all exposed through a simple, modular component system.

---

## Demo

<!-- Demo video: drag the .mp4 into this file in GitHub's web editor and paste the generated link on the line below. -->

---

## Architecture Overview

The plugin provides **three core components** (one per subsystem) and **two high-level components** that manage interactions.

### Core Components

#### **ASRComponent**
- Records speech from the microphone  
- Optional **Voice Activity Detection (VAD)** for automatic speech segmentation (no push-to-talk required)  
- Generates transcriptions via **whisper.cpp**

#### **LLMComponent**
- Performs LLM inference using **llama.cpp**  
- Supports **Retrieval Augmented Generation (RAG)** using embedding and (optional) reranker models  
- Includes an **Action System**, enabling the LLM to output actions alongside textual responses  

#### **TTSComponent**
- Generates speech audio via **Kokoro-FastAPI**  
- Produces lip-sync animation using **NeuroSync** or **Audio2Face**  
- Handles audio + animation playback

### High-Level Components

#### **NPCComponent**
Attach to any NPC Actor.  
Contains ASRComponent, LLMComponent, and TTSComponent and manages the full conversational pipeline: **listen → think → speak → animate**

#### **PlayerComponent**
Attach to the player Pawn.  
Handles sending player audio/text to NPCs and receiving/playing NPC responses.

---

## Requirements

- **Unreal Engine 5.6** (the version the plugin was developed and tested with).
- **Windows 64-bit.** The VAD libraries (`libfvad`, TEN VAD) are only shipped for Win64 and the NeuroSync Live Link
  sender is Windows-only, so other platforms are not supported without rebuilding those libraries. The external servers
  themselves are cross-platform.
- **Visual Studio 2022** with the *Game development with C++* workload (and the toolchain Epic lists for UE 5.6):
  the plugin ships as C++ source and has to be compiled. On first launch the editor offers to rebuild the missing
  module; if the project is Blueprint-only and the rebuild fails, add any C++ class (**Tools → New C++ Class**) and build
  the project from Visual Studio.
- **All servers on the same PC as Unreal.** The plugin connects to `localhost`, and the ASR request sends the *path*
  of the recorded audio file, which whisper-server reads from disk.
- **GPU memory** depends almost entirely on the models you choose; the LLM is by far the largest. As a reference, the
  model files of the configuration used in the paper are about: Whisper large-v3-turbo Q5_0 0.6 GB, Qwen2.5-14B-Instruct
  Q4_K_M 9 GB (plus the KV cache for the context size), bge-m3 Q8_0 0.6 GB and bge-reranker-v2-m3 Q8_0 0.6 GB; Kokoro
  (82M parameters) and NeuroSync are small. With Unreal running as well, the whole pipeline used about 23-25 GB on the
  RTX 5090 used for the paper. A smaller LLM (for example a 7B model in Q4) brings the total down to a mid-range GPU.

---

## External Dependencies

These systems rely on external local servers. Start only the ones you need.

### Default ports

These are the defaults of the component properties (and of the scripts in `Evaluation/`). If a server runs on a
different port, change the matching property instead.

| Server | Default port | Component property |
|---|---|---|
| whisper.cpp (`whisper-server`) | 8000 | `ASRComponent.Port` / `NPCComponent.ASRPort` / `PlayerComponent.ASRPort` |
| llama.cpp chat (`llama-server`) | 8080 | `LLMComponent.Port` / `NPCComponent.LLMPort` |
| llama.cpp embedding (`llama-server --embedding`) | 8081 | `EmbeddingPort` |
| llama.cpp reranker (`llama-server --reranking`) | 8082 | `RerankerPort` |
| Kokoro-FastAPI | 8880 (Kokoro's own default) | `TTSComponent.Port` / `NPCComponent.TTSPort` |
| NeuroSync Local API | **8881** (the API itself starts on **5000**, see below) | `NeuroSyncPort` |

### ASR — whisper.cpp server
- Follow setup instructions:  
  https://github.com/ggml-org/whisper.cpp  
- Download models (recommended: `ggml-large-v3-turbo-q5_0.bin`, the one used in the paper):  
  https://huggingface.co/ggerganov/whisper.cpp/tree/main  
- Start the server with `-nc` (`--no-context`), otherwise text from earlier requests can leak into later transcriptions:
  <pre>whisper-server -m models/ggml-large-v3-turbo-q5_0.bin --port 8000 -nc</pre>

### LLM — llama.cpp server
- Follow setup instructions:
  https://github.com/ggml-org/llama.cpp  
- Download a chat model in GGUF format. The supported model families are listed in the
  [llama.cpp README](https://github.com/ggml-org/llama.cpp). The paper used
  [Qwen2.5-14B-Instruct Q4_K_M](https://huggingface.co/Qwen/Qwen2.5-14B-Instruct-GGUF).
- Start the server using `llama-server`, e.g.
  <pre>llama-server -m qwen2.5-14b-instruct-q4_k_m.gguf --port 8080 -c 8192 -ngl 99</pre>
- For **RAG**, start additional llama.cpp servers:
  - Embedding model: `--embedding` (port 8081), e.g. [bge-m3 Q8_0](https://huggingface.co/gpustack/bge-m3-gguf)  
  - Reranker model (optional): `--reranking` (port 8082), e.g. [bge-reranker-v2-m3 Q8_0](https://huggingface.co/gpustack/bge-reranker-v2-m3-GGUF)

### TTS — Kokoro-FastAPI server
- Follow setup instructions:
  https://github.com/remsky/Kokoro-FastAPI  
- Start the server using `start-cpu` or `start-gpu` (port 8880). The first start downloads the model, so it needs
  internet access once.
- Available voices (set one in the `Voice` property, e.g. `af_bella` or `am_michael`):
  https://huggingface.co/hexgrad/Kokoro-82M/blob/main/VOICES.md

**Offline usage tip:**  
For reliable offline startup, remove these lines from the startup script (after starting it the first time):
<pre> uv pip install -e ".[cpu]" / ".[gpu]"
uv run --no-sync python docker/scripts/download_model.py --output api/src/models/v1_0 </pre>

### LipSync — NeuroSync or Audio2Face (recommended to use with MetaHumans)

#### **NeuroSync**
NeuroSync has two parts: the **NeuroSync Local API** (a server that turns audio into blendshapes) and a small
**Live Link sender** included in this plugin, which streams those blendshapes to Unreal.

1. **Set up the NeuroSync Local API.** The original repository (`AnimaVR/NeuroSync_Local_API`) has been
   deleted; an archived copy is available as a fork at https://github.com/its-DeFine/NeuroSync-Core. Use commit `9c54658`,
   the last commit before the fork diverged (i.e. the original code):
   <pre>git clone https://github.com/its-DeFine/NeuroSync-Core
cd NeuroSync-Core
git checkout 9c54658</pre>
   Then follow that repository's README (Python dependencies and model weights). Use **Python 3.10 or newer**: with
   older versions the `click` package fails with a `SyntaxError` (or pin `click<8.2`).
2. **Set the port.** `neurosync_local_api.py` listens on port **5000** by default, while the plugin expects **8881**.
   Either change the port at the bottom of `neurosync_local_api.py` to 8881, or set `NeuroSyncPort` to 5000 on the
   component. Then start the server with `python neurosync_local_api.py`.
3. **Build the Live Link sender.** In a Python environment with `pyinstaller`, `numpy`, `pandas` and `timecode`, run
   `Source/ThirdParty/NeuroSync/generate_executable.bat`. It packages `run_neurosync.py` and the emotion/idle
   animations into `Source/ThirdParty/NeuroSync/dist/run_neurosync/run_neurosync.exe`. The TTSComponent launches this
   executable for every sentence; it sends the blendshapes as Live Link Face packets over UDP to `127.0.0.1:11111`.
   The plugin looks for it under `<Project>/Plugins/LocalAIForNPCs/...`, so keep the plugin folder name unchanged.
4. **Enable Live Link in Unreal.** Enable the **Live Link**, **Apple ARKit** and **Apple ARKit Face Support** plugins
   (the latter receives the Live Link Face packets on port 11111). On the MetaHuman, set the Live Link face subject
   (`LLink Face Subj` / ARKit face subject) to the same name as the component's `FaceSubjectName` (default `face1`)
   and enable Live Link on the face.

#### **Audio2Face**
- Download plugins and models:  
  https://developer.nvidia.com/ace-for-games  
- Configure NPCs following NVIDIA’s documentation:  
  https://docs.nvidia.com/ace/ace-unreal-plugin/2.5/index.html
- The plugin detects NVIDIA's ACE plugin (`NV_ACE_Reference`) at build time; without it, the Audio2Face option is
  disabled. Set `Audio2FaceProvider` to the provider you installed (default `LocalA2F-Mark`).

---

## Getting Started

1. **Install & Enable the Plugin**  
   Copy the plugin into your project's `Plugins/LocalAIForNPCs/` folder and enable it in **Edit → Plugins**.  
   Restart the editor if prompted (it will compile the plugin, see [Requirements](#requirements)).

2. **Start the Required Servers**  
   Start the servers listed in [External Dependencies](#external-dependencies) for the features you use: whisper.cpp
   for voice input, llama.cpp (plus the embedding and reranker servers for RAG), Kokoro-FastAPI for speech, and
   NeuroSync for lip-sync. Each component logs an error in the Output Log if its server cannot be reached.

3. **Add Components to Actors**
   - **Recommended setup:**  
     - Add **NPCComponent** to NPC Actor(s). If NPC is a MetaHuman, attach it to its Face, enable Generate Overlap Events, and set Collision Preset to Pawn.
     - Add **PlayerComponent** to the player Pawn.
   - **Partial / custom setups:**  
     Add **ASRComponent**, **LLMComponent**, or **TTSComponent** individually if you only need part of the pipeline.  
     Note that **PlayerComponent** only integrates with NPCComponent, otherwise interaction must be custom-handled.

4. **Configure Component Properties**  
   All properties are under the **LocalAIForNPCs** category in the Details panel and have tooltips.

   **NPCComponent**
   - *General*: `Name` (shown in the chat).
   - *LLM*: `SystemMessage` (the character's personality and instructions), `bStream` (stream the answer sentence by
     sentence; recommended, as speech starts before the whole answer is generated).
   - *RAG*: `RagMode` (`Disabled`, `Embedding`, `Embedding + Reranker`), `KnowledgePath` (path to a plain-text file
     with the character's knowledge), `EmbeddingTopK`, `RerankingTopN`, `SentencesPerChunk`, `SentenceOverlap`,
     `SimilarityThreshold` (the defaults are the ones used in the paper).
   - *Actions*: `KnownActions` (name and description of each action the NPC may perform, and whether it needs a target)
     and `KnownObjects` (objects the NPC can refer to, with an Actor reference). Bind `OnActionReceived` to execute them.
   - *TTS*: `Voice` (required, e.g. `af_bella`), `LipSyncMode` (`Disabled`, `NeuroSync`, `Audio2Face`),
     `FaceSubjectName` (NeuroSync) or `Audio2FaceProvider` (Audio2Face).
   - *Ports*: see [Default ports](#default-ports).

   **PlayerComponent**
   - `Name`, `InteractionRadius` (distance at which NPCs can be talked to).
   - `ChatWidgetClass` = `W_ChatWidget`, `PlayerMappingContext` = `IMC_Player`, `PushToTalkAction` = `IA_PushToTalk`,
     `FocusChatAction` = `IA_FocusChat` (all included in the plugin's `Content/` folder).
   - *VAD*: `VadMode` (`Disabled` = push-to-talk, `Energy-based`, `WebRTC`, `TEN`), `SecondsOfSilenceBeforeSend`,
     `MinSpeechDuration` and the threshold of the selected VAD.

---

## Quick Start (example scene)

A minimal scene with one talking MetaHuman, starting from an empty project. It assumes the servers from
[External Dependencies](#external-dependencies) are installed.

1. **Create the project.** In Unreal Engine 5.6, create a new project from the **Third Person** template.
2. **Add the plugin.** Copy this repository into `<Project>/Plugins/LocalAIForNPCs/`, open the project, and let the
   editor compile the plugin. In **Edit → Plugins**, check that *LocalAIForNPCs* is enabled; for NeuroSync lip-sync,
   also enable **Live Link**, **Apple ARKit** and **Apple ARKit Face Support**, then restart the editor.
3. **Add a MetaHuman.** Create one with MetaHuman Creator (built into UE 5.6) or import one, and place its Blueprint in
   the level.
4. **Make it an NPC.** Open the MetaHuman Blueprint, select its **Face** component and add an **NPCComponent** as its
   child. On the Face, enable **Generate Overlap Events** and set **Collision Presets** to **Pawn**. On the
   NPCComponent, set:
   - `Name`, and a `SystemMessage` describing the character (who they are, how they speak, what they know).
   - `bStream` enabled.
   - `RagMode` = `Embedding` and `KnowledgePath` = the full path of a plain-text file with the character's knowledge
     (optional; leave `RagMode` on `Disabled` to skip RAG).
   - `Voice`, e.g. `am_michael` or `af_bella`.
   - `LipSyncMode` = `NeuroSync`, keeping `FaceSubjectName` = `face1` (or `Disabled` to start without lip-sync).
5. **Connect the face (NeuroSync only).** Build the Live Link sender once (see [NeuroSync](#neurosync)). In the
   MetaHuman Blueprint's Live Link settings, set the ARKit face subject to `face1` and enable Live Link on the face.
6. **Set up the player.** Open `BP_ThirdPersonCharacter` and add a **PlayerComponent**. Set `ChatWidgetClass` =
   `W_ChatWidget`, `PlayerMappingContext` = `IMC_Player`, `PushToTalkAction` = `IA_PushToTalk` and
   `FocusChatAction` = `IA_FocusChat` (all in the plugin's Content folder; enable *Show Plugin Content* in the
   Content Browser to see them). Optionally set `VadMode` to `TEN` for hands-free speech instead of push-to-talk.
7. **Start the servers** you need: whisper.cpp (with `-nc`), llama.cpp (chat, plus embedding for RAG),
   Kokoro-FastAPI and the NeuroSync Local API, on the ports in [Default ports](#default-ports).
8. **Play.** Press Play, walk within `InteractionRadius` (10 m by default) of the MetaHuman, then hold the
   push-to-talk key and speak, or open the chat and type. The NPC answers with voice and lip-sync.
   If nothing happens, the Output Log shows which server could not be reached.

---

## Evaluation

The [`Evaluation/`](Evaluation/README.md) folder contains standalone scripts (ASR, LLM/RAG, TTS, lip-sync and
end-to-end) that benchmark the pipeline by talking to the same local servers as the plugin, without Unreal Engine.
