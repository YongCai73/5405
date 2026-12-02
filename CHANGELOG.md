# Changelog

## 0.4.1 (2026-12-02)

[Release page](https://github.com/YongCai73/5405/releases/tag/v0.4.1)

- Docker image of 0.4.0 for macOS, Windows and Linux: `docker compose up --build`
  in `Testing Field`, then open http://localhost:8765. A new browser host
  (`desktop/web_host.py`) serves the shared desktop UI and relays it to the same
  Python backend, including audio import (uploaded, transcribed locally, then
  deleted) and export as a download. Live recording is not available in a
  container. See `Testing Field/DOCKER.md`.
- In Docker, an API key can be pasted in Settings. It is kept in an owner-only
  file on the container's data volume (`MEETING_COPILOT_KEY_FILE`);
  `MEETING_COPILOT_API_KEY` in a `.env` file still works and takes priority.
- The macOS and Windows apps are unchanged and keep using the system credential
  store; the 0.4.0 Windows portable zip remains the Windows download.

## 0.4.0 (2026-12-01)

[Release page and Windows portable zip](https://github.com/YongCai73/5405/releases/tag/v0.4.0)

- Fixed: importing a read-only recording on Windows never finished. The window
  stayed on "Importing…" because removing the private copy of the file failed
  and the result was never delivered; the transcript only appeared after a
  restart.
- An imported file's transcript now appears row by row while it is transcribed,
  with a progress percentage, on Windows. The rows are a preview and the
  meeting is still stored once at the end, so cancelling leaves it unchanged.
  The macOS host has not opted in yet and shows the transcript when the import
  finishes.
- Fixed: rebuilding the Windows developer bundle right after closing the app
  could move every file of the project's `.venv` into `build\windows.previous`.
  The launcher now only renames bundle folders and removes a bundle's link to
  the environment before deleting the bundle.
- Local transcription now turns word-timestamped ASR output into readable,
  bounded sentence segments for both imported audio and live capture.
- Optional, offline speaker labels for imported audio: one-click model download,
  anonymous labels, a per-meeting expected-speaker choice, and a guard that
  omits implausible automatic clustering instead of showing fragmented labels.
- Imported audio can be cancelled during transcription or speaker processing;
  no partial transcript is saved and the local backend is restarted ready for
  the next request.
- Windows developer builds reuse the project virtual environment instead of
  copying it on every rebuild. The portable-package workflow remains separate.

## 0.3.1 (2026-11-28)

Documentation and repository layout only. The program is unchanged from 0.3.0.

- Root README rewritten as the project front page, with the download link and
  SHA-256 of the 0.3.0 Windows portable zip.
- Application README, launch guide and Chinese handoff brought up to date:
  current defaults, clone instructions for `main`, no machine-specific paths.
- Design notes no longer point at deleted task branches.
- Removed the unused placeholder package and placeholder test note at the
  repository root.
- Added this changelog.

## 0.3.0 (2026-11-28)

[Release page and Windows portable zip](https://github.com/YongCai73/5405/releases/tag/v0.3.0)

- Skills on top of MCP: versioned contracts, automatic routing, tool limits
  enforced in code, traces linked to tasks, recovery pinning.
- Discussion skills `clarify`, `grill_me` and `design_review`, with ratings,
  wording preferences and a user-triggered suggestion report.
- Desktop app: one-click launchers, model and API key set once in Settings,
  keys saved per provider in the system credential store, skills menu,
  portable Windows package.
- Answers beyond the meeting record, labelled apart from quotations.
- Questions in Chinese over an English record.
- Retrieval on overlapping time windows with citations mapped back to the
  original segments; whole-meeting questions receive the whole transcript.
- Agentic loops: the model's tool loop on by default, and a bounded
  answer, rewrite, retrieve cycle in the LangGraph graph.
- A direct client for OpenAI-compatible addresses.
- DeepSeek fix: `reasoning_content` is passed back across tool rounds.

## 0.2.0 and earlier

The CLI prototype, crash recovery, security hardening, the evaluation gate and
the first macOS and Windows desktop hosts. See
[BUILD_REPORT.md](Testing%20Field/docs/BUILD_REPORT.md) and the
[evidence index](Testing%20Field/results/README.md).
