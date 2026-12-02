# Run Meeting Copilot 0.4.1 with Docker

This runs Meeting Copilot in a container on macOS, Windows or Linux and opens it
in your browser. Nothing is installed on the computer apart from Docker, and
removing the container removes everything it stored.

## What you need

- [Docker Desktop](https://www.docker.com/products/docker-desktop/) (macOS or
  Windows) or Docker Engine with the Compose plugin (Linux), running.
- About 2 GB of free disk space for the image.
- An internet connection for the first build only. The speech-recognition model
  is included in the image, so the app itself works offline.

## Start it

1. Get the project, either with Git:

   ```
   git clone https://github.com/YongCai73/5405.git
   cd 5405
   ```

   or by downloading the repository as a ZIP from GitHub and unzipping it, or
   download **Source code (zip)** from the
   [0.4.1 release page](https://github.com/YongCai73/5405/releases/tag/v0.4.1)
   and unzip it.

2. Open a terminal in the `Testing Field` folder and start the container:

   ```
   cd "Testing Field"
   docker compose up --build -d
   ```

   The first build downloads Python packages and the speech model and takes a
   few minutes. Later starts take seconds.

3. Open **http://localhost:8765** in any browser.

## Try it

- **Sample meeting.** The workspace opens on *Atlas technical design*, a
  simulated meeting with 19 transcript segments. Ask a question in the panel on
  the right, for example *"What did they decide about the database?"*. The answer
  cites the transcript lines it is based on; click a citation to see its source.
- **Your own audio.** Click **New meeting**, give it a name, then **Import
  audio** and choose a recording (WAV, MP3, M4A, MP4, FLAC, OGG or WebM). It is
  transcribed locally in the container, and the transcript appears row by row
  while it is processed. The default model (Whisper `tiny.en`) is English-only
  and runs on the CPU, so a long recording takes a while; **Cancel** stops it
  without saving anything.
- **Summary and export.** The **Summary** tab writes meeting notes, and
  **Export** downloads the meeting as `meeting-export.json`.

Without an API key, answers are local excerpts from the transcript. To get
answers written by a language model, see *Optional: a model API key* below.

## Stop it, or remove it completely

```
docker compose down        # stop; your meetings are kept for next time
docker compose down -v     # stop and delete all meetings and settings
docker image rm meeting-copilot:0.4.1   # also delete the image
```

## What is different from the desktop apps

The macOS and Windows apps open the same interface in a native window. A
container cannot show a native window, so here the interface is served to your
browser instead, by a small local server (`desktop/web_host.py`) that does what
the native window does: it passes requests to the same Python backend, takes the
file you choose for **Import audio**, and hands back **Export** as a download.

**Live recording is not available in Docker.** Docker on macOS and Windows does
not give containers access to the microphone or to system audio, so **Record**
reports that no microphone could be loaded. Use **Import audio** with a recording
instead; it goes through the same transcription and question answering.

## Optional: a model API key

For answers written by a language model (DeepSeek, OpenAI, Anthropic, ...), open
**Settings**, choose the provider, paste the key, tick the box that allows
meeting excerpts to be sent to that provider, and click **Save**. **Test
connection** checks it.

A container has no Keychain or Credential Manager, so the key is kept in a
private file on the container's data volume, readable only by the app inside the
container. It is not shown again, it is sent only to the provider you chose,
**Remove saved key** deletes it, and `docker compose down -v` deletes it with
everything else.

Alternatively, pass the key as an environment variable, which takes priority
over a saved key: create a file named `.env` in the `Testing Field` folder
containing one line, `MEETING_COPILOT_API_KEY=sk-...` (on Windows make sure the
file is named `.env`, not `.env.txt`; in Notepad choose Save as type: All
files), then run `docker compose up -d`. The `.env` file is ignored by Git.

## How it is kept safe

- The port is published on `127.0.0.1` only, so other computers on the network
  cannot reach it. The server also refuses requests that do not come from the
  Meeting Copilot page itself (other websites cannot drive it).
- The app runs as an unprivileged user, with a read-only file system, no Linux
  capabilities and `no-new-privileges`. It can write only to its data volume
  and a small temporary area.
- Meetings, settings, a saved API key and imported audio stay in the Docker
  volume `meeting-copilot_meeting-copilot-data`. Uploaded recordings are deleted
  once they have been transcribed; only the transcript is kept.
- Nothing is sent anywhere unless you configure a model provider in Settings
  and allow it.

## Troubleshooting

- **Port 8765 is already in use.** In `compose.yaml`, change
  `"127.0.0.1:8765:8765"` to, say, `"127.0.0.1:8766:8765"` and open
  http://localhost:8766.
- **The page says Meeting Copilot is not running.** Check
  `docker compose ps` and `docker compose logs`.
- **Apple Silicon Macs** build a native arm64 image from the same files; every
  dependency publishes arm64 Linux packages, so no extra settings are needed.
