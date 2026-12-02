import pytest
import numpy as np

from meeting_copilot.audio import PauseCutter, _latency_summary

RATE = 16000


def tone(seconds, amplitude):
    t = np.arange(int(RATE * seconds)) / RATE
    return (amplitude * np.sin(2 * np.pi * 220 * t)).astype('<i2').tobytes()


def quiet(seconds, amplitude=20):
    rng = np.random.default_rng(0)
    return rng.integers(-amplitude, amplitude, int(RATE * seconds)).astype('<i2').tobytes()


def feed(cutter, pcm, batch_seconds=0.1):
    """Feed audio in 100 ms batches like the capture loop; return the time (s) the cutter fired."""
    step = int(RATE * batch_seconds) * 2
    for i in range(0, len(pcm), step):
        if cutter.update(pcm[i:i + step], RATE, 1):
            return (i + step) / 2 / RATE
    return None


def test_cuts_shortly_after_speech_ends():
    cutter = PauseCutter(pause_ms=500, min_seconds=1.0)
    fired = feed(cutter, quiet(0.5) + tone(2.0, 3000) + quiet(2.0))
    assert fired is not None and 2.9 <= fired <= 3.2


def test_cuts_in_a_noisy_room():
    # Background noise (RMS ~350) is louder than the absolute speech floor.
    cutter = PauseCutter(pause_ms=500, min_seconds=1.0)
    noisy = quiet(1.0, 600) + tone(2.0, 3000) + quiet(2.0, 600)
    fired = feed(cutter, noisy)
    assert fired is not None and 3.4 <= fired <= 3.8
    assert 250 < cutter.noise < 500


def test_silence_alone_never_cuts():
    cutter = PauseCutter(pause_ms=500, min_seconds=1.0)
    assert feed(cutter, quiet(5.0)) is None
    assert cutter.speech is False


def test_short_pause_inside_speech_does_not_cut():
    cutter = PauseCutter(pause_ms=500, min_seconds=1.0)
    assert feed(cutter, tone(1.5, 3000) + quiet(0.2) + tone(1.0, 3000)) is None


def test_reset_starts_a_new_chunk_but_keeps_noise_estimate():
    cutter = PauseCutter()
    feed(cutter, quiet(1.0) + tone(1.0, 3000))
    noise = cutter.noise
    cutter.reset()
    assert cutter.speech is False and cutter.chunk_ms == 0 and cutter.noise == noise


def test_quiet_speech_is_not_treated_as_silence():
    # Speech at RMS ~210 never reaches the 400 speech threshold, but must not be skipped.
    cutter = PauseCutter(speech_rms=400)
    feed(cutter, quiet(0.5) + tone(2.0, 300))
    assert cutter.speech is False
    assert cutter.is_silent(50) is False


def test_near_silence_is_skippable():
    cutter = PauseCutter(speech_rms=400)
    feed(cutter, quiet(2.0, 20))
    assert cutter.is_silent(50) is True


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def fake_capture(monkeypatch, audio_module, batches, sources=('sounddevice:7',), asr_segments=None):
    """Patch capture/ASR: the backend returns `batches` in order, then no more audio."""
    from types import SimpleNamespace
    pending = list(batches)

    class Backend:
        def list_sources(self):
            return [SimpleNamespace(id=s, kind='microphone', name='Fake mic') for s in sources]

        def start(self, **kwargs):
            pass

        def drain_frames(self):
            return pending.pop(0) if pending else None

        def stop(self):
            pass

        def shutdown(self):
            pass

    class ASR:
        def __init__(self, *args):
            pass

        def transcribe(self, path):
            return asr_segments or [SimpleNamespace(text='Before the headset dropped.', start_ms=0, end_ms=500)]

        def close(self):
            pass

    clock = FakeClock()
    monkeypatch.setattr(audio_module, 'create_audio_capture_backend', Backend)
    monkeypatch.setattr(audio_module, 'LocalASR', ASR)
    monkeypatch.setattr(audio_module.time, 'monotonic', clock.monotonic)
    monkeypatch.setattr(audio_module.time, 'sleep', clock.sleep)


def test_unknown_device_id_gives_a_clear_error(monkeypatch, store):
    import pytest
    import meeting_copilot.audio as audio
    fake_capture(monkeypatch, audio, [], sources=('sounddevice:7',))
    with pytest.raises(ValueError, match="'sounddevice:99' not found.*mic-list.*sounddevice:7"):
        audio.listen(store, 'alice', 'm', store.root, 'sounddevice:99', 5, True)


def test_disconnect_is_reported_and_earlier_speech_is_kept(monkeypatch, store):
    from types import SimpleNamespace
    import meeting_copilot.audio as audio
    speech = tone(1.0, 3000)
    batch = SimpleNamespace(sample_rate=RATE, channels=1, start_frame=0, end_frame=RATE, pcm_s16le=speech)
    fake_capture(monkeypatch, audio, [batch])
    events = []
    result = audio.listen(store, 'alice', 'm', store.root, 'sounddevice:7', 10, True,
                          on_status=events.append, status_interval=100)
    stalled = [e for e in events if e.get('event') == 'capture_stalled']
    assert len(stalled) == 1 and 'disconnected' in stalled[0]['warning']
    assert result['capture_stalls'] == 1 and result['longest_stall_seconds'] >= 3
    assert result["processed"] == 1, result


def test_latency_summary():
    s = _latency_summary([1.0, 2.0, 3.0, 4.0, 10.0])
    assert s['speech_to_ready_mean_s'] == 4.0
    assert s['speech_to_ready_p50_s'] == 3.0
    assert s['speech_to_ready_max_s'] == 10.0
    assert _latency_summary([])['speech_to_ready_count'] == 0


def test_glossary_prompt_dedupes_and_limits():
    from meeting_copilot.audio import glossary_prompt, read_terms
    assert glossary_prompt([]) is None
    assert glossary_prompt(['SQLite', ' sqlite ', 'Kafka', '']) == 'Glossary: SQLite, Kafka.'
    long = glossary_prompt([f'term{i}' for i in range(500)])
    assert long.endswith('.') and len(long) <= 600
    assert read_terms('SQLite, Kafka\nLangGraph') == ['SQLite', 'Kafka', 'LangGraph']


def test_glossary_reaches_faster_whisper_request(monkeypatch):
    import meeting_copilot.audio as audio
    seen = {}

    class Engine:
        def __init__(self, *args):
            pass

        async def transcribe(self, request, *args):
            seen['options'] = request.provider_options
            from types import SimpleNamespace
            return SimpleNamespace(segments=[])

    import local_meeting_ai.adapters.transcription.faster_whisper as fw
    monkeypatch.setattr(fw, 'FasterWhisperEngine', Engine)
    audio.LocalASR('.', 'base.en', False, ['SQLite', 'Kafka']).transcribe('x.wav')
    assert seen['options'] == {'initial_prompt': 'Glossary: SQLite, Kafka.', 'temperature': 0.0}
    audio.LocalASR('.', 'base.en', False).transcribe('x.wav')
    assert seen['options'] == {}


def seg(text, start, end, words=(), no_speech=0.0, logprob=-0.3):
    from types import SimpleNamespace
    return SimpleNamespace(text=text, start_ms=start, end_ms=end,
                           metadata={'words': [{'probability': p} for p in words],
                                     'no_speech_prob': no_speech, 'avg_logprob': logprob})


def test_junk_filter_drops_invented_fragments_and_keeps_real_speech():
    from meeting_copilot.audio import junk_reason
    # Real segments from the measured recording: long, or short but confident.
    assert junk_reason(seg('We decided to use SQLite instead of Kafka.', 0, 3800, [0.9, 0.1, 0.8])) is None
    assert junk_reason(seg('Yes.', 0, 400, [0.95])) is None
    # Invented fragments: very short with low word confidence, or no words at all.
    assert junk_reason(seg('call.', 0, 200, [0.48])) == 'short_low_confidence'
    assert junk_reason(seg('I will see you in the next one.', 0, 300, [0.1, 0.2, 0.1])) == 'short_low_confidence'
    assert junk_reason(seg('.', 0, 100, [0.5])) == 'no_words'
    assert junk_reason(seg('Thanks.', 0, 2000, [0.4], no_speech=0.8, logprob=-1.5)) == 'no_speech'


def test_imported_audio_groups_asr_fragments_into_readable_timed_sentences():
    from meeting_copilot.audio import sentence_segments

    rows = list(sentence_segments([
        seg('We should choose', 0, 700),
        seg('SQLite for the first release.', 710, 1900),
        seg('It keeps deployment simple', 2200, 3000),
        seg('and local.', 3010, 3600),
        seg('A separate point', 6000, 6800),
    ]))

    assert [(row.text, row.start_ms, row.end_ms) for row in rows] == [
        ('We should choose SQLite for the first release.', 0, 1900),
        ('It keeps deployment simple and local.', 2200, 3600),
        ('A separate point', 6000, 6800),
    ]


def test_imported_audio_does_not_make_a_large_paragraph_when_asr_misses_punctuation():
    from meeting_copilot.audio import sentence_segments

    rows = list(sentence_segments([
        seg('This is still the same speaker', 0, 4000),
        seg('and the recognizer did not add punctuation', 4100, 9000),
        seg('so the next phrase starts a new readable row', 9100, 13000),
    ]))

    assert [row.text for row in rows] == [
        'This is still the same speaker and the recognizer did not add punctuation',
        'so the next phrase starts a new readable row',
    ]
    assert [(row.start_ms, row.end_ms) for row in rows] == [(0, 9000), (9100, 13000)]


def test_word_timestamps_bound_long_single_asr_windows_without_rewriting_speech():
    from meeting_copilot.audio import sentence_segments, word_fragments
    from types import SimpleNamespace

    # One Whisper decoding window can be much longer than a readable subtitle.
    # Word timestamps let the UI cut it without inventing or rewriting words.
    decoded = [SimpleNamespace(
        text='irrelevant when word timestamps are present', start_ms=0, end_ms=7000,
        metadata={'words': [
            {'word': 'I think', 'start': 0.0, 'end': 0.8},
            {'word': 'SQLite is safer.', 'start': 0.8, 'end': 1.8},
            {'word': 'I agree', 'start': 2.0, 'end': 2.8},
            {'word': 'because deployment stays simple', 'start': 2.8, 'end': 5.1},
            {'word': 'and local', 'start': 5.1, 'end': 7.0},
        ]},
    )]
    rows = list(sentence_segments(
        word_fragments(decoded),
        max_duration_ms=4000,
    ))

    assert [row.text for row in rows] == [
        'I think SQLite is safer.',
        'I agree because deployment stays simple',
        'and local',
    ]
    assert [(row.start_ms, row.end_ms) for row in rows] == [(0, 1800), (2000, 5100), (5100, 7000)]


def test_rows_built_one_fragment_at_a_time_match_the_batch_rows():
    from meeting_copilot.audio import SentenceBuilder, sentence_segments

    fragments = [
        seg('We should choose', 0, 700), seg('', 700, 705), seg('SQLite for the first release.', 710, 1900),
        seg('It keeps deployment simple', 2200, 3000), seg('and local.', 3010, 3600),
        seg('This is still the same speaker', 6000, 10000),
        seg('and the recognizer did not add punctuation', 10100, 15000),
        seg('so the next phrase starts a new readable row', 15100, 19000),
        seg('A separate point', 30000, 30800),
    ]
    builder = SentenceBuilder()
    pushed = [row for fragment in fragments for row in builder.push(fragment)]
    # The unfinished last row is only available after a flush, and a flush leaves nothing behind.
    assert pushed[-1].text == 'so the next phrase starts a new readable row'
    last = builder.flush()
    assert [row.text for row in last] == ['A separate point']
    assert pushed + last == list(sentence_segments(fragments))
    assert len(pushed) == 4 and builder.flush() == []


def test_local_asr_previews_exactly_the_segments_it_returns(monkeypatch):
    import meeting_copilot.audio as audio
    from types import SimpleNamespace
    decoded = [seg('We decided to use SQLite.', 0, 2500, [0.9]), seg('Okay.', 2500, 2600, [0.08]),
               seg('All right.', 3000, 3900, [0.9]), seg('All right.', 4000, 4900, [0.9]),
               seg('Let us discuss the database choice.', 5000, 7500, [0.9])]
    progress = []

    class Engine:
        def __init__(self, *args):
            pass

        async def transcribe(self, request, report, is_cancelled, segment_ready):
            for number, segment in enumerate(decoded, 1):
                segment_ready(segment)
                report(number / len(decoded), f'Transcribed {number} segments')
            return SimpleNamespace(segments=list(decoded))

    import local_meeting_ai.adapters.transcription.faster_whisper as fw
    monkeypatch.setattr(fw, 'FasterWhisperEngine', Engine)
    asr = audio.LocalASR('.', 'base.en', False)
    previewed = []
    kept = asr.transcribe('x.wav', on_segment=previewed.append, on_progress=lambda fraction, message: progress.append(fraction))
    assert [s.text for s in kept] == ['We decided to use SQLite.', 'All right.', 'Let us discuss the database choice.']
    assert previewed == kept
    assert asr.junk_dropped == 2 and progress[-1] == 1.0
    # The preview keeps its own repeat state: the engine's is advanced once, by the returned list.
    assert [s.text for s in asr.transcribe('x.wav', on_segment=previewed.append)] == [s.text for s in kept]


def test_live_capture_uses_the_same_readable_boundaries_as_imported_audio(monkeypatch, store):
    from types import SimpleNamespace
    import meeting_copilot.audio as audio

    batch = SimpleNamespace(sample_rate=RATE, channels=1, start_frame=0, end_frame=RATE,
                            pcm_s16le=tone(1.0, 3000))
    raw = SimpleNamespace(text='one long decoder window', start_ms=0, end_ms=13_000, metadata={'words': [
        {'word': 'We need', 'start': 0.0, 'end': 0.5},
        {'word': 'a concrete', 'start': 0.5, 'end': 6.0},
        {'word': 'decision soon', 'start': 6.0, 'end': 11.9},
        {'word': 'today', 'start': 12.0, 'end': 13.0},
    ]})
    fake_capture(monkeypatch, audio, [batch], asr_segments=[raw])
    result = audio.listen(store, 'alice', 'm', store.root, 'sounddevice:7', 5, True)
    with store.read() as db:
        rows = db.execute("SELECT text,start_ms,end_ms FROM evidence WHERE meeting='m' ORDER BY id").fetchall()
    assert result['processed'] == 2
    assert [(row['text'], row['start_ms'], row['end_ms']) for row in rows] == [
        ('We need a concrete decision soon', 0, 11_900), ('today', 12_000, 13_000),
    ]


def test_speaker_label_uses_the_voice_with_most_overlap():
    import meeting_copilot.audio as audio

    sentence = audio.SentenceSegment('A readable sentence.', 1_000, 5_000)
    # Speaker 1 covers two seconds, while speaker 2 covers one: labels are
    # anonymous and attach to the readable ASR row without changing its text.
    assert audio.speaker_for_segment(sentence, [(0, 3_000, 0), (3_000, 4_000, 1)]) == 'Speaker 1'
    assert audio.speaker_for_segment(sentence, [(6_000, 7_000, 0)]) is None


def test_local_asr_counts_dropped_junk(monkeypatch):
    import meeting_copilot.audio as audio
    from types import SimpleNamespace

    class Engine:
        def __init__(self, *args):
            pass

        async def transcribe(self, request, *args):
            return SimpleNamespace(segments=[seg('Real sentence here.', 0, 2500, [0.9]), seg('Okay.', 0, 100, [0.08])])

    import local_meeting_ai.adapters.transcription.faster_whisper as fw
    monkeypatch.setattr(fw, 'FasterWhisperEngine', Engine)
    asr = audio.LocalASR('.', 'base.en', False)
    assert [s.text for s in asr.transcribe('x.wav')] == ['Real sentence here.']
    assert asr.junk_dropped == 1
    monkeypatch.setenv('MC_FILTER_JUNK', '0')
    assert len(audio.LocalASR('.', 'base.en', False).transcribe('x.wav')) == 2


def test_repeated_short_filler_is_dropped_across_chunks(monkeypatch):
    import meeting_copilot.audio as audio
    from types import SimpleNamespace
    batches = [[seg('We decided to use SQLite.', 0, 2500, [0.9])],
               [seg('All right.', 0, 900, [0.9])],
               [seg('All right.', 0, 900, [0.9])],
               [seg('all right', 0, 900, [0.9])],
               [seg('Let us discuss the database choice.', 0, 2500, [0.9])],
               [seg('All right.', 0, 900, [0.9])]]

    class Engine:
        def __init__(self, *args):
            pass

        async def transcribe(self, request, *args):
            return SimpleNamespace(segments=batches.pop(0))

    import local_meeting_ai.adapters.transcription.faster_whisper as fw
    monkeypatch.setattr(fw, 'FasterWhisperEngine', Engine)
    asr = audio.LocalASR('.', 'base.en', False)
    kept = [s.text for _ in range(6) for s in asr.transcribe('x.wav')]
    # The first "All right." and the one after a real sentence are kept; immediate repeats are not.
    assert kept == ['We decided to use SQLite.', 'All right.', 'Let us discuss the database choice.', 'All right.']
    assert asr.junk_dropped == 2


@pytest.mark.parametrize('low_latency,threads,pause', [(False, 2, 500), (True, 4, 300)])
def test_low_latency_preset_is_opt_in(monkeypatch, store, low_latency, threads, pause):
    from types import SimpleNamespace
    import meeting_copilot.audio as audio
    monkeypatch.delenv('MC_ASR_THREADS', raising=False)
    monkeypatch.delenv('MC_PAUSE_MS', raising=False)
    batch = SimpleNamespace(sample_rate=RATE, channels=1, start_frame=0, end_frame=RATE, pcm_s16le=tone(1.0, 3000))
    fake_capture(monkeypatch, audio, [batch])
    result = audio.listen(store, 'alice', 'm', store.root, 'sounddevice:7', 5, True, low_latency=low_latency)
    assert result['preset'] == ('low-latency' if low_latency else 'default')
    assert (result['asr_threads'], result['pause_ms']) == (threads, pause)


def test_environment_still_overrides_the_preset(monkeypatch, store):
    from types import SimpleNamespace
    import meeting_copilot.audio as audio
    monkeypatch.setenv('MC_ASR_THREADS', '3')
    batch = SimpleNamespace(sample_rate=RATE, channels=1, start_frame=0, end_frame=RATE, pcm_s16le=tone(1.0, 3000))
    fake_capture(monkeypatch, audio, [batch])
    result = audio.listen(store, 'alice', 'm', store.root, 'sounddevice:7', 5, True, low_latency=True)
    assert result['asr_threads'] == 3 and result['pause_ms'] == 300
