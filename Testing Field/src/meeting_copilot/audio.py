"""Upstream capture/ASR with independent bounded chunk and ingestion queues."""
import asyncio
import hashlib
import os
import queue
import shutil
import tarfile
import tempfile
import threading
import time
import uuid
import wave
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from local_meeting_ai.adapters.audio_capture.factory import create_audio_capture_backend
from local_meeting_ai.infrastructure.storage import MeetingStorage
from local_meeting_ai.paths import AppPaths

class Pipeline:
    def __init__(self,transcribe,ingest,trace=None,capacity=4):
        self.transcribe=transcribe;self.ingest=ingest;self.trace=trace
        self.audio=queue.Queue(capacity);self.segments=queue.Queue(32);self.dropped=0;self.errors=0;self.processed=0;self.stop_event=threading.Event();self.error=None
        self.started=time.monotonic();self.peak_audio=0;self.peak_segments=0;self.lags=deque(maxlen=10000);self.closed=False
        self.threads=[threading.Thread(target=self._asr,name='local-asr'),threading.Thread(target=self._ingest,name='evidence-ingest')]
        for t in self.threads:t.start()
    def submit(self,item):
        if self.closed:raise RuntimeError('pipeline closed')
        try:
            self.audio.put_nowait((item,time.monotonic()));self.peak_audio=max(self.peak_audio,self.audio.qsize());return True
        except queue.Full:
            self.dropped+=1
            if self.trace:self.trace.emit('audio_drop',dropped_segments=self.dropped,queue_depth=self.audio.qsize())
            return False
    def _asr(self):
        while True:
            packet=self.audio.get()
            try:
                if packet is None:break
                item,submitted=packet
                try:
                    for segment in self.transcribe(item):
                        try:
                            self.segments.put((segment,submitted),timeout=2);self.peak_segments=max(self.peak_segments,self.segments.qsize())
                        except queue.Full:self.dropped+=1
                except Exception as e:self.errors+=1;self.error=type(e).__name__
                finally:
                    if isinstance(item,dict) and item.get('temporary'):Path(item['path']).unlink(missing_ok=True)
            finally:self.audio.task_done()
        self.segments.put(None)
    def _ingest(self):
        while True:
            item=self.segments.get()
            try:
                if item is None:break
                try:
                    segment,submitted=item
                    self.ingest(segment);self.processed+=1;self.lags.append(time.monotonic()-submitted)
                except Exception as e:self.errors+=1;self.error=type(e).__name__
            finally:self.segments.task_done()
    def close(self):
        if self.closed:return self.stats()
        self.closed=True
        self.audio.put(None)
        for t in self.threads:t.join()
        if self.trace:self.trace.emit('capture_complete',dropped_segments=self.dropped,reason=self.error or 'ok')
        return self.stats()
    def stats(self):
        lags=sorted(self.lags)
        return {'processed':self.processed,'dropped_segments':self.dropped,'errors':self.errors,'last_error_type':self.error,
                'audio_queue_depth':self.audio.qsize(),'segment_queue_depth':self.segments.qsize(),'peak_audio_queue':self.peak_audio,
                'peak_segment_queue':self.peak_segments,'audio_queue_capacity':self.audio.maxsize,'segment_queue_capacity':self.segments.maxsize,
                'ingestion_lag_p95_seconds':lags[max(0,int(len(lags)*.95)-1)] if lags else None,
                'ingestion_lag_max_seconds':max(lags) if lags else None,'wall_seconds':time.monotonic()-self.started,
                'lag_definition':'chunk submission to committed segment; last 10000 segments; excludes chunk accumulation'}

MAX_TERMS=60
MAX_PROMPT_CHARS=600

# The pack comes from Sherpa-ONNX's own GitHub releases.  It contains the MIT
# licensed pyannote segmentation export and the Apache-2.0 3D-Speaker embedding
# model.  The engine itself is installed with the normal audio dependency; the
# approximately 45 MB model pack remains opt-in and private to this workspace.
SPEAKER_PACK_VERSION = 'sherpa-pyannote-3d-speaker-v1'
SPEAKER_SEGMENTATION_URL = ('https://github.com/k2-fsa/sherpa-onnx/releases/download/'
                            'speaker-segmentation-models/sherpa-onnx-pyannote-segmentation-3-0.tar.bz2')
SPEAKER_EMBEDDING_URL = ('https://github.com/k2-fsa/sherpa-onnx/releases/download/'
                         'speaker-recongition-models/3dspeaker_speech_eres2net_base_sv_zh-cn_3dspeaker_16k.onnx')
# Pinned to the official speaker-recognition release asset published in November 2026.
SPEAKER_EMBEDDING_SHA256 = 'f1ee61be04000b50392a63442e5dd9feaea7e81dddd494d3647cf1c3d88a1498'
SPEAKER_DOWNLOAD_LIMIT = 90 * 1024 * 1024


class SpeakerLabelError(RuntimeError):
    """An actionable failure from the optional, offline speaker-label feature."""


def _speaker_pack(root):
    return Path(root) / 'models' / 'speaker-labels'


def speaker_label_status(root):
    """Status for the optional local diarization pack; never downloads anything."""
    pack = _speaker_pack(root)
    segmentation = pack / 'segmentation.onnx'
    embedding = pack / 'embedding.onnx'
    installed = (segmentation.is_file() and segmentation.stat().st_size > 1_000_000
                 and embedding.is_file() and embedding.stat().st_size > 30_000_000
                 and (pack / 'LICENSE-pyannote.txt').is_file()
                 and (pack / 'ATTRIBUTION.txt').is_file())
    return {'installed': installed, 'version': SPEAKER_PACK_VERSION,
            'directory': str(pack), 'downloadBytes': 46_000_000}


def _download_file(url, destination):
    """Download a bounded HTTPS release asset atomically to a private model pack."""
    from urllib.request import Request, urlopen

    temporary = destination.with_name(destination.name + '.part')
    written = 0
    try:
        request = Request(url, headers={'User-Agent': 'Meeting-Copilot/0.3'})
        with urlopen(request, timeout=45) as response, temporary.open('wb') as output:
            length = response.headers.get('Content-Length')
            if length and (not length.isdigit() or int(length) > SPEAKER_DOWNLOAD_LIMIT):
                raise SpeakerLabelError('The speaker-label model download is unexpectedly large.')
            while True:
                block = response.read(1024 * 1024)
                if not block:
                    break
                written += len(block)
                if written > SPEAKER_DOWNLOAD_LIMIT:
                    raise SpeakerLabelError('The speaker-label model download is unexpectedly large.')
                output.write(block)
        if written == 0:
            raise SpeakerLabelError('The speaker-label model download was empty.')
        os.replace(temporary, destination)
    except SpeakerLabelError:
        raise
    except OSError as exc:
        raise SpeakerLabelError('Could not download the local speaker-label model pack. Check the connection and try again.') from exc
    finally:
        temporary.unlink(missing_ok=True)


def _extract_segmentation(archive, destination):
    """Copy only the expected model and license out of Sherpa's tarball."""
    with tarfile.open(archive, mode='r:bz2') as source:
        model = next((item for item in source.getmembers() if item.name.endswith('/model.onnx') and item.isfile()), None)
        license_file = next((item for item in source.getmembers() if item.name.endswith('/LICENSE') and item.isfile()), None)
        if model is None or license_file is None or model.size < 1_000_000:
            raise SpeakerLabelError('The downloaded speaker-label pack is missing its model or license.')
        for item, name in ((model, 'segmentation.onnx'), (license_file, 'LICENSE-pyannote.txt')):
            content = source.extractfile(item)
            if content is None:
                raise SpeakerLabelError('The downloaded speaker-label pack could not be read.')
            with content, (destination / name).open('wb') as output:
                shutil.copyfileobj(content, output, length=1024 * 1024)


def download_speaker_label_pack(root):
    """Install the opt-in local diarization models without an account or API key."""
    root = Path(root)
    status = speaker_label_status(root)
    if status['installed']:
        return status
    pack = _speaker_pack(root)
    pack.parent.mkdir(parents=True, exist_ok=True)
    temporary = Path(tempfile.mkdtemp(prefix='speaker-labels-', dir=pack.parent))
    try:
        archive = temporary / 'segmentation.tar.bz2'
        _download_file(SPEAKER_SEGMENTATION_URL, archive)
        _extract_segmentation(archive, temporary)
        embedding = temporary / 'embedding.onnx'
        _download_file(SPEAKER_EMBEDDING_URL, embedding)
        digest = hashlib.sha256(embedding.read_bytes()).hexdigest()
        if digest != SPEAKER_EMBEDDING_SHA256:
            raise SpeakerLabelError('The speaker-label embedding model did not pass its integrity check.')
        (temporary / 'ATTRIBUTION.txt').write_text(
            'Speaker labels use Sherpa-ONNX with pyannote/segmentation-3.0 (MIT) and '
            '3D-Speaker ERes2Net (Apache-2.0). Downloaded from the official Sherpa-ONNX '\
            'GitHub releases. See LICENSE-pyannote.txt and the application repository licenses.\n',
            encoding='utf-8',
        )
        if pack.exists():
            shutil.rmtree(pack)
        os.replace(temporary, pack)
    except SpeakerLabelError:
        raise
    except (OSError, tarfile.TarError) as exc:
        raise SpeakerLabelError('Could not prepare the local speaker-label model pack. Try downloading it again.') from exc
    finally:
        if temporary.exists():
            shutil.rmtree(temporary, ignore_errors=True)
    return speaker_label_status(root)


def _speaker_audio(path):
    """Decode an imported media file to the diarizer's required mono 16 kHz samples."""
    import av
    import numpy as np

    container = None
    try:
        container = av.open(str(path))
        stream = next(item for item in container.streams if item.type == 'audio')
        resampler = av.audio.resampler.AudioResampler(format='fltp', layout='mono', rate=16_000)
        chunks = []
        for frame in container.decode(stream):
            # Some AAC/MP4 streams return no output for a decoder frame while
            # the resampler buffers it.  Treat that as an empty batch instead
            # of failing the whole import.
            for converted in resampler.resample(frame) or ():
                chunks.append(np.asarray(converted.to_ndarray(), dtype=np.float32).reshape(-1))
        for converted in resampler.resample(None) or ():
            chunks.append(np.asarray(converted.to_ndarray(), dtype=np.float32).reshape(-1))
    except (OSError, StopIteration, av.FFmpegError, TypeError, ValueError) as exc:
        raise SpeakerLabelError(
            'Could not prepare this file for speaker labels. Turn speaker labels off to import the transcript normally, '
            'or use an MP3/WAV copy of the audio.'
        ) from exc
    finally:
        if container is not None:
            container.close()
    if not chunks:
        raise SpeakerLabelError('No audio was found for speaker labels. Turn speaker labels off to import the transcript normally.')
    # Native ONNX expects a contiguous finite float32 vector. Video decoders can
    # occasionally yield non-contiguous buffers or samples outside that range.
    return np.ascontiguousarray(np.nan_to_num(np.concatenate(chunks), nan=0.0, posinf=1.0, neginf=-1.0), dtype=np.float32)


MAX_AUTO_SPEAKERS = 12


def diarize_audio(path, root, *, expected_speakers=0):
    """Return anonymous speaker time ranges for an imported file, processed locally."""
    # A developer may launch the desktop host with a different Python than the
    # project venv.  Keep this optional add-on from failing the whole import in
    # that situation; bridge.py will preserve the completed transcript and show
    # the user a speaker-label warning instead.
    try:
        import sherpa_onnx
    except ModuleNotFoundError as exc:
        raise SpeakerLabelError(
            'The local speaker-label engine is unavailable in this app environment. '
            'Open the app with desktop\\launch.cmd run, then try again.'
        ) from exc

    if type(expected_speakers) is not int or not 0 <= expected_speakers <= 8:
        raise SpeakerLabelError('Choose an expected speaker count from 0 to 8.')
    status = speaker_label_status(root)
    if not status['installed']:
        raise SpeakerLabelError('Download the local speaker-label pack in Settings before importing with labels.')
    pack = _speaker_pack(root)
    config = sherpa_onnx.OfflineSpeakerDiarizationConfig(
        segmentation=sherpa_onnx.OfflineSpeakerSegmentationModelConfig(
            pyannote=sherpa_onnx.OfflineSpeakerSegmentationPyannoteModelConfig(
                model=str(pack / 'segmentation.onnx'), window_shift_ratio=0.1,
            ),
        ),
        embedding=sherpa_onnx.SpeakerEmbeddingExtractorConfig(model=str(pack / 'embedding.onnx')),
        # Sherpa ignores the threshold for a positive count. This is the
        # documented, deterministic route when a small meeting's participant
        # count is known; automatic threshold clustering remains available.
        clustering=sherpa_onnx.FastClusteringConfig(
            num_clusters=expected_speakers if expected_speakers else -1, threshold=0.5,
        ),
        min_duration_on=0.3, min_duration_off=0.5,
    )
    if not config.validate():
        raise SpeakerLabelError('The local speaker-label model pack is incomplete. Download it again in Settings.')
    try:
        diarizer = sherpa_onnx.OfflineSpeakerDiarization(config)
        rows = diarizer.process(_speaker_audio(path)).sort_by_start_time()
    except SpeakerLabelError:
        raise
    except Exception as exc:
        raise SpeakerLabelError(
            'Could not identify speakers in this file. Turn speaker labels off to import the transcript normally, '
            'or use an MP3/WAV copy of the audio.'
        ) from exc
    ranges = [(max(0, round(row.start * 1000)), max(0, round(row.end * 1000)), int(row.speaker)) for row in rows]
    detected = len({speaker for _, _, speaker in ranges})
    if not expected_speakers and detected > MAX_AUTO_SPEAKERS:
        raise SpeakerLabelError(
            f'Automatic speaker detection split this recording into {detected} voices, so labels were omitted. '
            'Choose the expected participant count in Settings and import again if you need speaker labels.'
        )
    return ranges


def speaker_for_segment(segment, speaker_ranges):
    """Assign the dominant anonymous voice to one readable ASR segment."""
    overlap = {}
    for start, end, speaker in speaker_ranges:
        duration = max(0, min(segment.end_ms, end) - max(segment.start_ms, start))
        if duration:
            overlap[speaker] = overlap.get(speaker, 0) + duration
    if not overlap:
        return None
    speaker = max(overlap, key=overlap.get)
    return f'Speaker {speaker + 1}'

def glossary_prompt(terms):
    """Turn a list of technical terms into a Whisper prompt, e.g. 'Glossary: SQLite, Kafka.'

    Whisper uses the prompt as preceding context, so spelled-out terms become much more
    likely in the transcript. Duplicates are removed and the prompt is kept short, since
    Whisper only reads the last ~224 tokens of a prompt.
    """
    seen=[];keys=set()
    for raw in terms or ():
        term=' '.join(str(raw).split()).strip(' ,;')
        if term and term.lower() not in keys:
            keys.add(term.lower());seen.append(term)
        if len(seen)>=MAX_TERMS:break
    prompt='Glossary: '
    for term in seen:
        piece=(', ' if prompt!='Glossary: ' else '')+term
        if len(prompt)+len(piece)+1>MAX_PROMPT_CHARS:break
        prompt+=piece
    return prompt+'.' if prompt!='Glossary: ' else None

def read_terms(text=None,path=None):
    """Terms from a comma/newline separated string and/or a text file (one term per line or comma separated)."""
    import re
    parts=[]
    if text:parts+=re.split(r'[,\n]',text)
    if path:parts+=re.split(r'[,\n]',Path(path).read_text(encoding='utf-8'))
    return [p.strip() for p in parts if p.strip() and not p.strip().startswith('#')]

def junk_reason(segment):
    """Why a Whisper segment looks invented rather than spoken, or None to keep it.

    Measured on a real recording: every invented segment ("Okay.", "call.", "I will see
    you in the next one.") was under 0.3 s long with mean word probability <= 0.52, while
    every real segment was at least 1.7 s long. The rules are deliberately conservative so
    a short but confidently heard "Yes." is kept.
    """
    import re
    text=getattr(segment,'text','') or ''
    if not re.search(r'[A-Za-z0-9]',text):return 'no_words'
    md=getattr(segment,'metadata',None) or {}
    words=[w.get('probability') for w in (md.get('words') or []) if isinstance(w,dict) and w.get('probability') is not None]
    mean_word=sum(words)/len(words) if words else None
    seconds=(segment.end_ms-segment.start_ms)/1000
    if seconds<0.5 and mean_word is not None and mean_word<0.6:return 'short_low_confidence'
    no_speech=md.get('no_speech_prob');logprob=md.get('avg_logprob')
    if no_speech is not None and logprob is not None and no_speech>0.6 and logprob<-1.0:return 'no_speech'
    return None


@dataclass(frozen=True)
class SentenceSegment:
    """A readable transcript span while preserving its audio bounds."""
    text: str
    start_ms: int
    end_ms: int


def word_fragments(segments):
    """Yield word-level timestamped fragments when Whisper exposes them.

    Feeding words rather than Whisper's coarse decoding windows into
    ``sentence_segments`` means a single long ASR window can still split at a
    sentence end, a pause, or the readable-size guardrail.
    """
    for segment in segments:
        metadata = getattr(segment, 'metadata', None) or {}
        words = metadata.get('words') if isinstance(metadata, dict) else None
        parsed_words = []
        for word in words or ():
            text = ' '.join(str(word.get('word', '')).split()) if isinstance(word, dict) else ''
            start = word.get('start') if isinstance(word, dict) else None
            end = word.get('end') if isinstance(word, dict) else None
            if not text or not isinstance(start, (int, float)) or not isinstance(end, (int, float)):
                parsed_words = []
                break
            start_ms = max(0, round(start * 1000))
            end_ms = max(start_ms, round(end * 1000))
            parsed_words.append((text, start_ms, end_ms))
        if parsed_words:
            for text, start_ms, end_ms in parsed_words:
                yield SentenceSegment(text, start_ms, end_ms)
        else:
            start_ms = int(getattr(segment, 'start_ms'))
            end_ms = int(getattr(segment, 'end_ms'))
            yield SentenceSegment(
                ' '.join(str(getattr(segment, 'text', '') or '').split()), start_ms, end_ms,
            )


def sentence_segments(segments, *, pause_ms=1200, max_chars=240, max_duration_ms=12000):
    """Merge adjacent ASR fragments into sentence-sized transcript rows.

    Whisper's timestamps describe acoustic decoding boundaries, not grammar.  This
    deliberately uses only its text, punctuation and timing: it never asks a model
    to rewrite speech, and the resulting row still points at the full original
    audio range.  A long pause, a terminal punctuation mark, or a size cap ends a
    row so one missing full stop cannot create an unmanageably large citation.
    """
    builder = SentenceBuilder(pause_ms=pause_ms, max_chars=max_chars, max_duration_ms=max_duration_ms)
    for segment in segments:
        yield from builder.push(segment)
    yield from builder.flush()


class SentenceBuilder:
    """``sentence_segments`` for a caller that receives ASR fragments one at a time.

    ``push`` returns the rows that a fragment completes and ``flush`` returns the
    unfinished row.  Pushing every fragment and then flushing gives exactly the
    rows of ``sentence_segments``, so a transcript shown while it is being
    decoded has the same boundaries as the one that is stored afterwards.
    """

    def __init__(self, *, pause_ms=1200, max_chars=240, max_duration_ms=12000):
        self.pause_ms = pause_ms
        self.max_chars = max_chars
        self.max_duration_ms = max_duration_ms
        self._parts = []
        self._start = self._end = None

    def _take(self):
        row = SentenceSegment(' '.join(self._parts), self._start, self._end)
        self._parts = []
        self._start = self._end = None
        return row

    def push(self, segment):
        import re

        text = ' '.join(str(getattr(segment, 'text', '') or '').split())
        if not text:
            return []
        rows = []
        item_start = int(getattr(segment, 'start_ms'))
        item_end = int(getattr(segment, 'end_ms'))
        if self._parts and (
                item_start - self._end > self.pause_ms
                or item_end - self._start > self.max_duration_ms
                or len(' '.join([*self._parts, text])) > self.max_chars):
            rows.append(self._take())
        if self._start is None:
            self._start = item_start
        self._end = max(self._end if self._end is not None else item_end, item_end)
        self._parts.append(text)
        if re.search(r'[.!?。！？]["\'\)\]]*$', text):
            rows.append(self._take())
        return rows

    def flush(self):
        return [self._take()] if self._parts else []

class LocalASR:
    def __init__(self,root,model='tiny.en',allow_download=False,terms=()):
        from local_meeting_ai.adapters.transcription.faster_whisper import FasterWhisperEngine
        self.engine=FasterWhisperEngine(Path(root)/'models');self.model=model;self.allow_download=allow_download
        self.prompt=glossary_prompt(terms)
        # MC_FILTER_JUNK=0 turns the filter off (for experiments).
        self.filter_junk=os.environ.get('MC_FILTER_JUNK','1').strip()!='0';self.junk_dropped=0;self.last_text=None
        self.cpu_threads=None  # set by listen() from its preset; None = MC_ASR_THREADS or 2
    def _is_repeat(self,segment):
        """A short segment (<= 3 words) that exactly repeats the previous kept one.

        Whisper sometimes loops on a filler: a live run produced "All right." five times
        in a row in the gaps between sentences.
        """
        repeat,self.last_text=self._repeat_after(segment,self.last_text)
        return repeat
    @staticmethod
    def _repeat_after(segment,last_text):
        """(is a repeat, the last kept text afterwards) without touching the engine's own state."""
        import re
        key=' '.join(re.findall(r"[a-z0-9']+",(segment.text or '').lower()))
        repeat=bool(key) and key==last_text and len(key.split())<=3
        return repeat,(last_text if repeat else key)
    def transcribe(self,path,on_segment=None,on_progress=None):
        """Transcribe a file and return its kept segments.

        ``on_segment`` receives each kept segment as soon as Whisper has decoded it and
        ``on_progress`` the engine's (fraction, message).  Both are called on the engine's
        worker thread and are for display only: the returned list stays the transcript.
        """
        from local_meeting_ai.domain.entities import TranscriptionEngineRequest
        req=TranscriptionEngineRequest(audio_path=Path(path),model=self.model,device='cpu',compute_type='int8',language='en',task='transcribe',beam_size=1,vad_filter=True,allow_model_download=self.allow_download,cpu_threads=self.cpu_threads or _env_number('MC_ASR_THREADS',2,1,16,int),num_workers=1,
            # temperature 0 = no retries at higher temperatures. With a glossary those retries
            # made decoding 4.4x slower (8.0 vs 3.0 s per chunk) and invented more text.
            provider_options={'initial_prompt':self.prompt,'temperature':0.0} if self.prompt else {},
            # With a glossary, do not also feed earlier output back in: on long audio the
            # combination produced invented sentences in our A/B test.
            condition_on_previous_text=not self.prompt)
        preview_last=self.last_text
        def ready(segment):
            # The same two filters as below, with their own repeat state, so that what is
            # shown early is what is returned at the end.
            nonlocal preview_last
            if self.filter_junk:
                if junk_reason(segment) is not None:return
                repeat,preview_last=self._repeat_after(segment,preview_last)
                if repeat:return
            on_segment(segment)
        segments=asyncio.run(self.engine.transcribe(req,on_progress or (lambda *a:None),lambda:False,ready if on_segment else (lambda s:None))).segments
        if not self.filter_junk:return segments
        kept=[s for s in segments if junk_reason(s) is None and not self._is_repeat(s)]
        self.junk_dropped+=len(segments)-len(kept)
        return kept
    def warm_up(self):
        """Load the ASR model before capture starts.

        The model otherwise loads on the first chunk; that burst of CPU work starved the
        microphone callback and lost ~3 s of audio at the start of every recording.
        """
        import tempfile
        with tempfile.TemporaryDirectory() as folder:
            path=Path(folder)/'warmup.wav'
            with wave.open(str(path),'wb') as f:
                f.setnchannels(1);f.setsampwidth(2);f.setframerate(16000);f.writeframes(b'\0\0'*16000)
            self.transcribe(path)
    def close(self):self.engine.shutdown()

def _env_number(name,default,low,high,kind=float):
    """Experiment knob read from an environment variable, e.g. MC_CHUNK_SECONDS=5."""
    raw=os.environ.get(name)
    if raw is None or not raw.strip():return default
    value=kind(raw)
    if not low<=value<=high:raise ValueError(f'{name} must be between {low} and {high}')
    return value

class PauseCutter:
    """Ends a chunk at a pause in speech instead of a fixed length.

    Audio is checked in 20 ms frames. A frame counts as speech when its loudness (RMS)
    is above max(speech_rms, 3 x background noise). Once speech has been heard, a pause of
    pause_ms ends the chunk, as long as the chunk is at least min_seconds long.

    Background noise is tracked as a running minimum: it drops quickly to quiet frames and
    creeps up slowly otherwise, so a noisy room still gets a sensible threshold.
    """
    def __init__(self,pause_ms=500,min_seconds=1.0,speech_rms=100.0):
        self.pause_ms=pause_ms;self.min_ms=min_seconds*1000;self.speech_rms=speech_rms
        self.noise=None;self.frames=0;self.speech_frames=0;self.reset()
    def reset(self):
        self.speech=False;self.silence_ms=0.0;self.chunk_ms=0.0;self.peak=0.0
    def is_silent(self,silence_rms):
        """True when the current chunk never got louder than near-silence.

        Deliberately separate from the speech threshold: quiet or distant speech may never
        reach speech_rms, but it must still be transcribed rather than skipped.
        """
        # Noise is not used here: if recording starts mid-sentence, the noise estimate
        # begins at speech level and would make real speech look like silence.
        return self.peak<silence_rms
    def diagnostics(self):
        return {'noise_rms':round(self.noise or 0,1),'speech_threshold_rms':round(max(self.speech_rms,3*(self.noise or 0)),1),
                'speech_frame_ratio':round(self.speech_frames/self.frames,2) if self.frames else None}
    def update(self,pcm,rate,channels):
        """Feed new 16-bit audio; returns True when the chunk should be sent now."""
        import numpy as np
        samples=np.frombuffer(bytes(pcm),dtype='<i2').astype(np.float32)
        step=max(1,int(rate*channels*.02))
        for i in range(0,len(samples),step):
            frame=samples[i:i+step]
            rms=float(np.sqrt(np.mean(frame*frame)))
            if self.noise is None:self.noise=rms
            elif rms<self.noise:self.noise=.7*self.noise+.3*rms
            else:self.noise=self.noise*1.001+.01
            self.chunk_ms+=len(frame)*1000/(rate*channels);self.frames+=1;self.peak=max(self.peak,rms)
            if rms>=max(self.speech_rms,3*self.noise):
                self.speech=True;self.silence_ms=0.0;self.speech_frames+=1
            else:
                self.silence_ms+=len(frame)*1000/(rate*channels)
        return self.speech and self.silence_ms>=self.pause_ms and self.chunk_ms>=self.min_ms

def _latency_summary(values):
    """Speech end -> segment committed (seconds): mean, p50, p95, max."""
    v=sorted(values)
    if not v:return {'speech_to_ready_mean_s':None,'speech_to_ready_p50_s':None,'speech_to_ready_p95_s':None,'speech_to_ready_max_s':None,'speech_to_ready_count':0}
    pick=lambda q:round(v[min(len(v)-1,int(len(v)*q))],2)
    return {'speech_to_ready_mean_s':round(sum(v)/len(v),2),'speech_to_ready_p50_s':pick(.5),'speech_to_ready_p95_s':pick(.95),'speech_to_ready_max_s':round(v[-1],2),'speech_to_ready_count':len(v)}

def microphones():return [asdict(x) for x in create_audio_capture_backend().list_sources()]

# Opt-in settings measured on Windows (results/asr-chunking-experiment.md): 4 ASR threads and
# a 300 ms pause cut. Not the default until they are also checked on macOS. The speech
# loudness threshold is unchanged because it depends on the microphone and speaker.
PRESETS={'default':{'asr_threads':2,'pause_ms':500},'low-latency':{'asr_threads':4,'pause_ms':300}}

def listen(store,user,meeting,root,source,seconds,consent,model='tiny.en',download=False,trace=None,on_status=None,status_interval=5,terms=(),low_latency=False):
    if not consent:raise ValueError('recording requires explicit participant consent (--consent)')
    if not 0<=seconds<=28800:raise ValueError('duration limit 0 (until Ctrl+C) or 1..28800 seconds')
    with store.lock:store._check(user,meeting,True)
    storage=MeetingStorage(AppPaths(Path(root)),128*1024*1024)
    backend=create_audio_capture_backend()
    asr=None;pipe=None;stream=uuid.uuid4().hex;seq=0;last_end=0
    pcm=bytearray();chunk_start=None;rate=channels=0;interrupted=False;started=False
    chunk_seconds=_env_number('MC_CHUNK_SECONDS',10,1,30)
    # 'pause' = cut at pauses (chunk_seconds is then the maximum); 'fixed' = cut every chunk_seconds.
    cut_mode=os.environ.get('MC_CUT_MODE','pause').strip() or 'pause'
    if cut_mode not in ('pause','fixed'):raise ValueError("MC_CUT_MODE must be 'pause' or 'fixed'")
    preset_name='low-latency' if low_latency else 'default';preset=PRESETS[preset_name]
    # Explicit MC_* environment variables still override the preset (for experiments).
    asr_threads=_env_number('MC_ASR_THREADS',preset['asr_threads'],1,16,int)
    pause_ms=_env_number('MC_PAUSE_MS',preset['pause_ms'],100,3000)
    cutter=PauseCutter(pause_ms,1.0,_env_number('MC_SPEECH_RMS',100,1,30000))
    silence_rms=_env_number('MC_SILENCE_RMS',50,1,30000)
    # Warn when the device stops delivering audio (e.g. a Bluetooth headset was disconnected).
    stall_seconds=_env_number('MC_STALL_SECONDS',3,1,60)
    silent_skipped=0;quiet_sent=0;cuts={'pause_cuts':0,'max_length_cuts':0}
    stall={'active':False,'count':0,'longest':0.0,'last_audio':None}
    def stall_stats():
        current=time.monotonic()-stall['last_audio'] if stall['active'] and stall['last_audio'] else 0.0
        return {'capture_stalls':stall['count'],'longest_stall_seconds':round(max(stall['longest'],current),2)}
    def cut_stats():
        # captured_audio_seconds should track elapsed recording time; a gap means clock drift.
        audio_s=round(last_end/rate,2) if rate else None
        wall_s=round((capture_stop or time.monotonic())-capture_t0,2) if capture_t0 is not None else None
        return {'silent_chunks_skipped':silent_skipped,'quiet_chunks_sent':quiet_sent,'junk_segments_dropped':getattr(asr,'junk_dropped',0),'silence_threshold_rms':silence_rms,**cuts,**cutter.diagnostics(),**stall_stats(),'captured_audio_seconds':audio_s,'capture_wall_seconds':wall_s,
                'capture_missing_seconds':round(wall_s-audio_s,2) if audio_s is not None and wall_s is not None else None,
                'input_overflows':getattr(backend,'input_overflows',getattr(getattr(backend,'native',None),'input_overflows',None))}
    # capture_t0 = clock time when recording began; segment end_ms is relative to it.
    capture_t0=None;capture_stop=None;speech_lags=deque(maxlen=10000);lag_lock=threading.Lock()
    def ingest(e):
        store.ingest(user,meeting,e)
        if capture_t0 is not None:
            with lag_lock:speech_lags.append(time.monotonic()-(capture_t0+e['end_ms']/1000))
    def latency():
        with lag_lock:values=list(speech_lags)
        return _latency_summary(values)
    def transcribe(item):
        nonlocal seq
        # The capture cutter chooses a pause or a bounded audio window. Within
        # that window, turn Whisper's decoder fragments into readable sentences
        # so a missing full stop cannot become one large transcript paragraph.
        for s in sentence_segments(word_fragments(asr.transcribe(item['path']))):
            seq+=1;yield {'event_id':stream+str(seq),'stream':stream,'seq':seq,'segment_id':stream+str(seq),'revision':1,'start_ms':item['start_ms']+s.start_ms,'end_ms':item['start_ms']+s.end_ms,'text':s.text,'final':True}
    def flush(final=False):
        nonlocal pcm,chunk_start,silent_skipped,quiet_sent
        if not pcm:return
        heard_speech=cutter.speech;silent=cutter.is_silent(silence_rms);cutter.reset()
        if cut_mode=='pause' and silent and not final:
            # Near-silence only: skip ASR (saves time, avoids hallucinations).
            silent_skipped+=1;pcm=bytearray();chunk_start=None;return
        if not heard_speech:quiet_sent+=1  # quieter than speech_rms but not silent: still transcribe
        path=storage.new_realtime_chunk_path(meeting)
        with wave.open(str(path),'wb') as f:
            f.setnchannels(channels);f.setsampwidth(2);f.setframerate(rate);f.writeframes(bytes(pcm))
        if not pipe.submit({'path':path,'start_ms':round(chunk_start*1000/rate),'temporary':True}):path.unlink(missing_ok=True)
        pcm=bytearray();chunk_start=None
    def drain():
        nonlocal rate,channels,last_end,chunk_start
        batch=backend.drain_frames()
        if batch:
            now=time.monotonic()
            if stall['active']:
                gap=now-stall['last_audio'];stall['longest']=max(stall['longest'],gap);stall['active']=False
                if on_status:on_status({'event':'capture_resumed','seconds_without_audio':round(gap,1)})
                if trace:trace.emit('capture_resumed',seconds_without_audio=round(gap,1))
            stall['last_audio']=now
            if pcm and (batch.sample_rate!=rate or batch.channels!=channels or batch.start_frame!=last_end):flush()
            rate=batch.sample_rate;channels=batch.channels
            if batch.start_frame>last_end:
                pipe.dropped+=1
                if trace:trace.emit('capture_gap',dropped_segments=pipe.dropped)
            last_end=batch.end_frame
            if chunk_start is None:chunk_start=batch.start_frame
            pcm.extend(batch.pcm_s16le)
            pause=cutter.update(batch.pcm_s16le,rate,channels)
            if cut_mode=='pause' and pause:cuts['pause_cuts']+=1;flush()
            elif len(pcm)>=rate*channels*2*chunk_seconds:cuts['max_length_cuts']+=1;flush()
    def check_stall():
        if stall['active'] or stall['last_audio'] is None:return
        gap=time.monotonic()-stall['last_audio']
        if gap<stall_seconds:return
        stall['active']=True;stall['count']+=1
        flush()  # transcribe what was captured before the device went quiet
        warning=f'No audio received for {gap:.0f} s. The microphone may be disconnected; recording continues and will resume if audio returns.'
        if on_status:on_status({'event':'capture_stalled','seconds_without_audio':round(gap,1),'warning':warning})
        if trace:trace.emit('capture_stalled',seconds_without_audio=round(gap,1))
    def check_source():
        lister=getattr(backend,'list_sources',None)
        if lister is None:return
        sources=lister()
        if any(s.id==source for s in sources):return
        mics=', '.join(f'{s.id} ({s.name})' for s in sources if getattr(s,'kind','')=='microphone') or 'none'
        raise ValueError(f"Audio source '{source}' not found. Device IDs change when Bluetooth or USB devices connect or disconnect; run mic-list again. Microphones now: {mics}")
    try:
        check_source()
        asr=LocalASR(root,model,download,terms) if terms else LocalASR(root,model,download)
        asr.cpu_threads=asr_threads
        warm_up=getattr(asr,'warm_up',None)
        if warm_up:warm_up()
        pipe=Pipeline(transcribe,ingest,trace)
        backend.start(session_id=meeting,source_id=source,destination=storage.new_live_capture_path(meeting));started=True
        start=time.monotonic();last_status=start;capture_t0=start;stall['last_audio']=start
        if on_status:on_status({'event':'recording_started','source':source,'meeting':meeting,'chunk_seconds':chunk_seconds,'cut_mode':cut_mode,'glossary_terms':len(terms or ()),'preset':preset_name,'asr_threads':asr_threads,'pause_ms':pause_ms})
        try:
            while not seconds or time.monotonic()-start<seconds:
                time.sleep(.1);drain();check_stall()
                if on_status and time.monotonic()-last_status>=status_interval:
                    on_status({'event':'recording_status',**pipe.stats(),**latency(),**cut_stats()});last_status=time.monotonic()
        except KeyboardInterrupt:
            interrupted=True
        finally:
            # Stop callbacks first, then ingest the final partial chunk as well.
            backend.stop();started=False;capture_stop=time.monotonic()
            drain();flush(final=True)
    finally:
        try:backend.shutdown()
        finally:
            try:result=pipe.close() if pipe else {'errors':1}
            finally:
                if asr:asr.close()
    return {**result,**latency(),'chunk_seconds':chunk_seconds,'cut_mode':cut_mode,'preset':preset_name,'asr_threads':asr_threads,'pause_ms':pause_ms,**cut_stats(),'interrupted':interrupted,'source':source,'mode':'microphone / local ASR'}
