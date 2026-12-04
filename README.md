# UniVerse

A local-first study workspace for university courses that uses two kinds of AI: local models on the Mac's GPU for the daily, private work (transcription, sorting, a tutor), and Meta's Muse Spark for the one heavy job, turning a whole semester into exam practice with checked sources.

![License: MIT](https://img.shields.io/badge/license-MIT-blue)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)
![PySide6](https://img.shields.io/badge/UI-PySide6%20(Qt)-41CD52)
![macOS Apple Silicon](https://img.shields.io/badge/platform-macOS%20Apple%20Silicon-lightgrey)
![Meta Model API](https://img.shields.io/badge/Meta%20Model%20API-muse--spark--1.3-0467DF)

## Demo

Video: [DEMO_VIDEO_URL]

![A lecture with notes, slides and the transcript, exam-relevant line starred](docs/screenshot-lecture.png)

![The Claude tab with API mode pointed at the Meta Model API](docs/screenshot-claude-tab.png)

## The problem

Students sit through lectures, slides, past exams and tutorial sheets, but the material ends up scattered across folders, recordings nobody re-listens to and notes that miss what the professor said would be on the exam. General chatbots can help, but they don't see the course material, they make up sources, and pasting a whole semester into a chat is slow and error-prone.

## What it does

- **Records and transcribes lectures offline** with whisper.cpp on the Mac's GPU, and stars lines like "this will be on the exam".
- **Keeps each lecture in one place:** notes with clickable timestamps into the audio, the slides, and the transcript side by side.
- **Builds exam practice from the course's own material.** The whole subject (slides as Markdown, transcripts, notes) goes to a large model, and the reply comes back as questions, a study guide and exam-relevance labels. Every claim must quote its source page or transcript line, and the app checks those quotes before importing anything.
- **Lets you practise offline** with spaced repetition (FSRS), track progress towards the exam date, and search the whole subject semantically (LanceDB).
- **Runs AI on the Mac itself:** a local model sorts each transcript into lecture content, questions and classmates' side talk (which stays on the laptop), tutors you from the course's own passages with clickable citations, and double-checks answers the automatic grader marked wrong.

## How we use Meta's models

UniVerse has an optional **API mode** (off by default) that runs the two heavy steps through one OpenAI-compatible API. The **Meta Model API** is the built-in preset: `https://api.meta.ai/v1` with the model `muse-spark-1.3` ([`universe/services/api_mode.py`](universe/services/api_mode.py), `PRESETS`).

With API mode on, *Run everything through the API* in the Claude tab does two things with Muse Spark:

| Task | What is sent | Code |
|---|---|---|
| **PDF → Markdown** | Slide and exam pages rendered as images, 10 pages per call, with a prompt to rebuild text, formulas and tables as Markdown. Pages a reply skipped get a second pass. | `convert_pdfs`, `_convert_run` in [`api_mode.py`](universe/services/api_mode.py); prompt in [`pdf_conversion.py`](universe/services/pdf_conversion.py) |
| **Study material** | The full subject export (the same Markdown a student would paste into a chat). Muse Spark answers in JSON Lines: questions, guide entries and transcript labels, each with a verbatim source quote. Long replies are continued automatically, then one round each asks for fixes to records that failed the checks and for pages nothing covered. | `exchange`, `_read_reply` in [`api_mode.py`](universe/services/api_mode.py); prompt in [`claude_export.py`](universe/services/claude_export.py); checks in [`claude_reply.py`](universe/services/claude_reply.py) |
| **Weak spots** | *New questions for my weak spots* sends the practice history with the slide pages and transcript excerpts of the weakest topics, and asks for new questions there. | `tutor_questions_prompt` in [`claude_export.py`](universe/services/claude_export.py), called from [`claude_panel.py`](universe/ui/claude_panel.py) |

**Why Meta:** one multimodal model covers both steps (reading page images, then writing long structured output), so the student needs one key instead of a separate chat tool per step. The endpoint is OpenAI-compatible, so the client needs no SDK, just the standard library's `urllib`, and any other OpenAI-compatible provider can be dropped in from the same settings tab.

Whatever comes back goes through the same checks as a pasted reply: unknown ids, quotes that don't appear on the cited page and broken lines are rejected, so a bad answer costs no more than a bad paste. Each run asks before sending, because it sends course material to the provider and costs money. The key is read from `UNIVERSE_API_KEY` or the settings file and is never part of an error message. HTTP redirects are refused so the key can't follow one to another host.

**What does *not* use Meta's models:** everything that runs on the Mac (next section) and the default copy & paste flow. The optional fine-tuning scaffold in [`modal_training/`](modal_training/) defaults to Qwen2.5 and accepts any Hugging Face base model, including Llama, via `--base-model`.

### How Muse Code was used to build it

Parts of the code work ran through Muse Code: Claude Code running on `muse-spark-1.3` through the Meta Model API. It did first-pass code reviews and test-first fixes from written briefs, with only file tools and the test runner allowed. Every diff it produced was reviewed and the test suite run before committing. It never saw real student data.

## Local AI on the Mac

Apple Silicon's GPU and unified memory run small models fast enough for everyday work, so UniVerse keeps everything except the whole-course job on the laptop: free, offline, and private.

| What | Runs with | Code |
|---|---|---|
| **Transcription** of lectures, German and English mixed | whisper.cpp on the GPU via Metal | [`transcriber.py`](universe/services/transcriber.py) |
| **Live check while recording:** every 45 s to 3 min it transcribes the last 15 s and shows how clearly the lecturer comes through, so a bad mic is noticed during the lecture | whisper.cpp | [`live_check.py`](universe/services/live_check.py) |
| **Sorting the transcript** into lecture content, questions, answers and side talk, in the background after each transcription | a local LLM through any OpenAI-compatible server (LM Studio, Ollama, `mlx_lm`); Qwen 3.5 9B is preferred when loaded | [`local_llm.py`](universe/services/local_llm.py), [`relevance.py`](universe/services/relevance.py) |
| **Tutor chat** (explain, quiz me as we go, start from zero): each turn first searches the course and hands the model the best passages, numbered, so answers cite them as clickable [1], [2]. *Start from zero* follows a learning path built from the study data (a topic's objectives, or the course's topics, without the ones marked minor), keeps the tutor on the current step and shows the progress above the chat. Replies and Claude's study sheets show typeset formulas, function graphs and diagrams (flowcharts, cycles, mind maps, comparisons, timelines, bar and pie charts; Mermaid works too), so learning is not a wall of text | the same local LLM | [`tutor.py`](universe/services/tutor.py), [`learning_path.py`](universe/services/learning_path.py), [`rich_text.py`](universe/ui/rich_text.py), [`diagrams.py`](universe/ui/diagrams.py), [`formulas.py`](universe/ui/formulas.py) |
| **Second opinion in practice:** when the string-and-number grader marks an answer wrong ("1,2 Mio." vs. 1200000), the local model re-reads it and may suggest counting it; the student decides | the same local LLM | [`answer_check.py`](universe/services/answer_check.py) |
| **PDF → Markdown without the cloud** (optional): Marker reads every page, MinerU's vision model re-reads pages with formulas or tables, and the version that better matches the PDF's own text wins | PyTorch on the GPU (MPS), in separate environments | [`local_conversion.py`](universe/services/local_conversion.py), [`install_converters.sh`](tools/install_converters.sh) |
| **Semantic search** over slides, transcripts and notes | local embeddings, LanceDB | [`vector_index.py`](universe/services/vector_index.py) |
| **Who spoke** (optional): lecturer vs. neighbours | sherpa-onnx speaker embeddings | [`speakers.py`](universe/services/speakers.py) |

**Privacy:** side talk the local model attributes to other voices (classmates near the microphone) stays on the Mac unless the student opts in, and lines the student marks private never leave it. Lines in the lecturer's own voice that the small model calls off-topic are still sent, because small models misjudge noisy audio.

**Battery:** background AI pauses on battery below 20 %, a local model idle for 5 minutes is unloaded from memory, and the status bar shows the running job's progress, time left and battery ([`system_monitor.py`](universe/services/system_monitor.py), [`lmstudio.py`](universe/services/lmstudio.py)).

## Claude as a connector (no copy & paste)

UniVerse also runs as a local MCP server ([`mcp_server.py`](universe/mcp_server.py)), so Claude Desktop or Claude Code works on the material directly: it reads the export, writes its JSON Lines reply back through the same checks as a pasted reply, fixes what the checks report, and fixes the PDF pages the app's local converters got wrong (all missing pages, if they are not installed). Each page goes in the cheapest form that is enough: its PDF text, or an image only for scans, formulas, tables and figures. With `tight: true` rounds get smaller and images rarer, for when the usage limit is scarce. Every chat starts with `next_step`: Claude says what comes next and which model fits it (Haiku for copying page text, Sonnet for page images, tutoring and tight rounds, Opus for a study round) before it starts, and waits if you would rather switch. To have everything done in one go, the Claude tab's *Copy: do all to-dos* button copies an autopilot prompt: Claude calls `todos` once for every subject's plan (nearest exam first), then converts pages, runs study rounds and fixes replies step by step, one short line per step, and says when a fresh chat is cheaper than a full one. *limit scarce* is the sparing version. To study with Claude, `study` runs a session in one of five exam modes, each with a fixed checklist of objectives taken from the practice data and the slides behind them: *learn* (Neu lernen: never-practised exam objectives, teach then check), *gaps* (Lücken schließen: what was answered wrong or blank), *review* (Wiederholen: quick recall of what is fading), *mock* (Probeklausur: exam conditions, graded at the end) and *final* (Endspurt: cheat sheet and quick check for the last day or two); *auto* picks the one that helps most now. Claude logs every answer with `log_answer`, which saves it as practice (blank counts as wrong) and says what is still open, so the session is complete only when the app says so, not when the chat feels done. Tools: `list_subjects`, `todos`, `next_step`, `pages_to_convert`/`submit_converted`, `start_round`, `read_material`, `submit_reply`, `study`/`log_answer`, `weak_spot_round`, `undo_last_import`.

Add it to `~/Library/Application Support/Claude/claude_desktop_config.json` and restart Claude:

```json
"mcpServers": {
  "universe": {
    "command": "/path/to/Learning hub/.venv/bin/python",
    "args": ["-m", "universe.mcp_server"],
    "env": {"PYTHONPATH": "/path/to/Learning hub"}
  }
}
```

Then ask Claude, for example: *"Use UniVerse: convert the missing pages of Finanzbuchführung, then do a study round and submit the reply."* It works on `~/.universe_data`; reopen the subject in UniVerse to see the result.

## Architecture

```mermaid
flowchart LR
    Mic[Microphone] --> Rec[Recorder<br/>sounddevice]
    Rec --> Whisper[whisper.cpp<br/>Metal, offline]
    Whisper --> Store[(~/.universe_data<br/>subjects, lectures,<br/>transcripts, notes, PDFs)]
    PDF[Slides & past exams] --> Store
    Store --> Local[Local LLM<br/>LM Studio / Ollama]
    Local -->|labels, tutor answers| Store
    Store --> Export[Subject export<br/>Markdown + prompt]
    Export -->|API mode| Meta[Meta Model API<br/>muse-spark-1.3]
    Export -->|copy & paste| Chat[Any chat tool]
    Meta --> Check[Reply checks<br/>ids, quotes, coverage]
    Chat --> Check
    Check --> Study[(Study store<br/>questions, guide)]
    Study --> Practice[Practice · FSRS<br/>Progress · Search]
```

UniVerse is a PySide6 desktop app ([`universe/ui/`](universe/ui/)) on top of plain Python services ([`universe/services/`](universe/services/)) that the UI calls from background jobs. All data lives in files under `~/.universe_data`, one folder per subject and lecture, so nothing needs a database server. A subject is read into a single view model ([`subject_model.py`](universe/services/subject_model.py)) that feeds the export, the checks and the practice tabs. The large model sits behind one boundary: the export goes out, and the reply only gets in through [`claude_reply.py`](universe/services/claude_reply.py)'s checks, whether it came from the Meta API or a pasted chat.

## Getting started

**Prerequisites:** macOS on Apple Silicon, Python 3.11 or newer, [Homebrew](https://brew.sh) (only for transcription). macOS ships Python 3.9, so install a newer one if `python3 --version` is older (`brew install python@3.13`).

```bash
git clone https://github.com/marcfischer026/StudyHub.git
```

```bash
cd StudyHub
```

```bash
python3 -m venv .venv
```

```bash
.venv/bin/pip install -r requirements.txt
```

```bash
.venv/bin/python -m universe
```

The app opens with an empty workspace. Create a subject and a lecture, import a PDF, and the Claude tab is ready.

**Use Muse Spark (API mode):** open *Settings → API* (`⌘,`), turn on API mode, and pick the **Meta Model API** preset. Paste the key there, or keep it out of the settings file and pass it in the environment:

```bash
cp .env.example .env
```

Put the key into `UNIVERSE_API_KEY` in `.env`, then start the app with it loaded:

```bash
set -a && source .env && set +a && .venv/bin/python -m universe
```

**Environment variables** (see [`.env.example`](.env.example)):

| Variable | Needed for |
|---|---|
| `UNIVERSE_API_KEY` | API mode; wins over the key in settings |
| `UNIVERSE_DATA_DIR` | a different data folder, e.g. a throwaway one for testing (default `~/.universe_data`) |
| `HF_TOKEN` | only `modal_training/`, for gated base models |

**Optional, for recording:** offline transcription needs whisper.cpp and a model (~550 MB):

```bash
brew install whisper-cpp
```

```bash
mkdir -p ~/.universe_data/models && curl -L -o ~/.universe_data/models/ggml-large-v3-turbo-q5_0.bin https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-large-v3-turbo-q5_0.bin
```

**Optional, for the local AI:** install [LM Studio](https://lmstudio.ai), download a chat model (the app prefers Qwen 3.5 9B; any chat model works), load it and start the local server on its default port 1234. UniVerse finds it on its own; Ollama on port 11434 and `mlx_lm.server` on 8080 work too. Without a server, sorting and the tutor say so and stay off.

**Tests and lint:**

```bash
QT_QPA_PLATFORM=offscreen UNIVERSE_DATA_DIR="$(mktemp -d)" .venv/bin/python -m unittest discover -s tests
```

```bash
pipx run ruff check .
```

The full feature guide (keyboard shortcuts, local PDF conversion, the local AI sorting, speaker recognition, data layout, troubleshooting) is in [`docs/USER_GUIDE.md`](docs/USER_GUIDE.md).

## Run it as an app (stable and Dev)

```bash
.venv/bin/python tools/install_app.py   # --stable or --dev for just one
```

This puts two apps into `~/Applications` (needs git and the Xcode command line tools):

| App | Code it runs | Data | Updates |
|---|---|---|---|
| **UniVerse** | its own clone on the `stable` branch, in `~/Library/Application Support/UniVerse/app`, with its own Python environment | `~/.universe_data`, your real lectures | by itself |
| **UniVerse Dev** (graphite icon, DEV tag) | this checkout as it is | `~/.universe_data_dev`; only the speech models are shared | never |

- **Updates:** a few seconds after start UniVerse fetches the `stable` branch, fast-forwards to it, installs new requirements if `requirements.txt` changed, and asks you to quit and reopen. It never updates over changes made in its copy, and a failed install leaves the old version in place. Switch it off in *Settings → General*; *Tools → Check for Updates* runs it by hand.
- **Releasing:** `tools/release.sh` (or `tools/release.sh 0.2.0` to set the version and tag) runs the tests, pushes `main` and moves `stable` to it.
- **Why a real app:** the launcher ([`tools/launcher.c`](tools/launcher.c)) runs Python inside the app itself, so the Dock and menu bar show UniVerse and macOS asks for the microphone on behalf of UniVerse, not of a terminal.
- **Keys and logs:** optional keys such as `UNIVERSE_API_KEY` are read from `.env` in the app's code folder or from `~/.config/universe/env`; logs go to `~/Library/Logs/UniVerse/`.

Starting from a terminal (`.venv/bin/python -m universe`) works as before.

## Tech stack

- **App:** Python 3.11+, PySide6 (Qt 6), PyObjC for native macOS chrome
- **Cloud AI:** Meta Model API (`muse-spark-1.3`) in API mode
- **Local AI:** whisper.cpp (Metal) for speech-to-text; any OpenAI-compatible local server (LM Studio, Ollama, `mlx_lm`), Qwen 3.5 9B preferred, for sorting, the tutor and answer re-checks; Marker and MinerU (PyTorch, MPS) for on-device PDF conversion
- **Documents:** PyMuPDF; optional Marker and MinerU for on-device PDF conversion
- **Search:** LanceDB with an offline hashing embedder (sentence-transformers optional)
- **Practice:** FSRS spaced repetition, implemented in [`fsrs.py`](universe/services/fsrs.py)
- **Audio:** sounddevice, pygame-ce
- **Optional training:** Modal + PEFT LoRA ([`modal_training/`](modal_training/))

## Hackathon context

Built for the **Meta Global AI Hackathon**.

- **Track:** [TRACK]
- **Problem statement:** [PROBLEM_STATEMENT]
- **Team:** [TEAM]

## What's next and limitations

- **macOS on Apple Silicon only.** Recording, whisper.cpp with Metal and the native window chrome are Mac-specific; the UI has a platform layer so Windows could follow.
- **API mode is covered by tests against a fake server** ([`tests/test_api_mode.py`](tests/test_api_mode.py)), not live calls. How well Muse Spark handles very long subjects or dense formula pages still needs more real runs.
- **API mode sends course material to the provider.** It asks before every run, but students should check what their university allows.
- **The tutor and transcript sorting need a local model server** running; without one, those features say so and stay off.
- **Fine-tuning is a scaffold**, not part of the main flow.
- Next: run the tutor through the Meta Model API as well for machines without a local model, and a podcast-style audio summary per lecture.

## License

[MIT](LICENSE). The bundled Lucide icons are under the [ISC license](universe/ui/assets/icons/LICENSE).
