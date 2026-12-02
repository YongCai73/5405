# Meeting Copilot in a container: the Python backend and the desktop UI, served to a browser.
#
#   docker compose up --build      then open http://localhost:8765
#
# A container cannot open the native macOS or Windows window, so desktop/web_host.py
# takes their place and serves the same UI (desktop/ui) to the browser. See DOCKER.md.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    # A container has no OS credential store. A key pasted in Settings is kept in this
    # owner-only file on the data volume instead; MEETING_COPILOT_API_KEY (compose.yaml)
    # still works and takes priority.
    MEETING_COPILOT_KEY_FILE=/data/secrets/api-keys.json

WORKDIR /app

# Dependencies first, read from pyproject.toml so the image installs exactly what the
# desktop builds declare: the core plus the "audio" extra (local Whisper transcription,
# decoding, optional speaker labels).
COPY pyproject.toml ./
RUN python -c "import tomllib; p = tomllib.load(open('pyproject.toml', 'rb'))['project']; \
print('\n'.join(p['dependencies'] + p['optional-dependencies']['audio']))" > /tmp/requirements.txt \
    && pip install -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt

COPY src ./src
COPY desktop/bridge.py desktop/minutes.py desktop/web_host.py ./desktop/
COPY desktop/ui ./desktop/ui
COPY desktop/web ./desktop/web

RUN useradd --create-home --uid 10001 --shell /usr/sbin/nologin copilot \
    && mkdir -p /data \
    && chown copilot:copilot /data \
    && python -m compileall -q src desktop

USER copilot

# Ship the default speech model (Whisper tiny.en, about 75 MB) so the first import works
# offline. It is placed where the app looks for it (<data dir>/data/models); Docker copies
# it into the named volume the first time the volume is created.
RUN python -c "from faster_whisper.utils import download_model; download_model('tiny.en', cache_dir='/data/data/models')"

VOLUME ["/data"]
EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=4)"

# 0.0.0.0 inside the container only: compose.yaml publishes the port on the host's 127.0.0.1.
CMD ["python", "desktop/web_host.py", "--data-dir", "/data", "--bind", "0.0.0.0", "--port", "8765"]
