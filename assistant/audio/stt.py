# Speech-to-text via Vosk (fully offline).
# Captures audio from the microphone and converts it to text for the assistant.
#
# Which microphone is used (first match wins):
#   1. environment variable ALEX_MIC            (e.g.  ALEX_MIC=3)
#   2. `input_device:` in config/audio.yaml     (index, or part of the device name)
#   3. the system default input device
# Run mic_check.py to see the available devices.
#
# How it works:
#   * The microphone stream is opened once, the first time listen() is called, and
#     kept open. Audio is only kept while listen() is running; the rest is dropped
#     immediately. (Opening and closing the stream for every question is fragile
#     with USB audio on Linux.)
#   * If the stream stops delivering audio, it is reopened automatically.
#   * Sample rate: the Vosk model was trained on 16000 Hz audio, so that is tried
#     first. Some microphones (many USB ones on a Raspberry Pi) refuse 16000 Hz; for
#     those the microphone's own native rate is used, and Vosk resamples internally.

from vosk import SetLogLevel
SetLogLevel(-1)

import json
import os
import queue
import threading
import time
from pathlib import Path

import sounddevice as sd
import yaml
from vosk import Model, KaldiRecognizer

ROOT = Path(__file__).resolve().parents[2]          # repo root (assistant/audio/stt.py -> ../..)
MODEL_PATH = ROOT / "models" / "vosk-model-small-en-us-0.15"
CONFIG_PATH = ROOT / "config" / "audio.yaml"

PREFERRED_SAMPLERATE = 16000    # what the Vosk model was trained on
BLOCK_SECONDS = 0.25            # length of each chunk of audio we process
MAX_UTTERANCE_S = 15            # force a result if end-of-speech is never detected (noisy room)
POLL_S = 1.0                    # how often listen() checks whether audio is arriving
STALL_POLLS = 3                 # this many silent polls in a row = the stream has stalled
MAX_RESTARTS = 3                # how often one listen() may reopen a stalled stream

model = None                    # initialised by init_sst()
q = queue.Queue()

_stream = None                  # the open microphone stream (kept between calls)
_stream_rate = None
_working_rate = None            # sample rate that worked last time
_listening = False              # audio is only queued while this is True
_diagnostic = False             # set by init_sst(); enables extra messages
_overflow_count = 0             # audio glitches (dropped audio) seen while listening


def _input_device():
    """Return the configured input device (int index, name fragment) or None for default."""
    device = os.environ.get("ALEX_MIC")

    if device is None and CONFIG_PATH.exists():
        try:
            data = yaml.safe_load(CONFIG_PATH.read_text()) or {}
            device = data.get("input_device")
        except Exception as e:
            print(f"[STT] Could not read {CONFIG_PATH}: {e}")

    if device is None or str(device).strip() == "":
        return None
    try:
        return int(device)
    except (TypeError, ValueError):
        return str(device)


def init_sst(diagnostic: bool = False):
    global model, _diagnostic
    _diagnostic = diagnostic

    if diagnostic:
        SetLogLevel(0)

    if not MODEL_PATH.exists():
        raise FileNotFoundError(
            f"Vosk model not found at {MODEL_PATH}.\n"
            "Download 'vosk-model-small-en-us-0.15' from https://alphacephei.com/vosk/models "
            "and unzip it into the models/ folder."
        )
    model = Model(str(MODEL_PATH))

    # tell the user which microphone will be used
    try:
        info = sd.query_devices(_input_device(), "input")
        print(f"[STT] Using microphone: [{info['index']}] {info['name']}")
    except Exception as e:
        print(f"[STT] Warning: no usable microphone found ({e})")


def callback(indata, frames, time_info, status):
    """Called by sounddevice for every block of microphone audio."""
    global _overflow_count
    if not _listening:
        return                      # not listening: drop the audio immediately
    if status:
        # Count glitches instead of printing: slow output inside the audio callback
        # makes overflows worse. They are reported after listening (diagnostic mode).
        _overflow_count += 1
    q.put(bytes(indata))


def _drain_queue():
    """Throw away audio left over from earlier."""
    try:
        while True:
            q.get_nowait()
    except queue.Empty:
        pass


def _open_stream(device):
    """
    Create the microphone stream, at 16000 Hz if it allows it, otherwise at its
    native rate. Returns (stream, samplerate); the stream is not started yet.
    """
    global _working_rate

    if _working_rate is not None:
        rates = [_working_rate]
    else:
        rates = [PREFERRED_SAMPLERATE]
        try:
            native = int(sd.query_devices(device, "input")["default_samplerate"])
            if native != PREFERRED_SAMPLERATE:
                rates.append(native)
        except Exception:
            pass

    errors = []
    for rate in rates:
        try:
            stream = sd.RawInputStream(
                samplerate=rate,
                blocksize=int(rate * BLOCK_SECONDS),
                dtype="int16",
                channels=1,
                device=device,
                latency="high",         # bigger buffer: far fewer dropped chunks on a busy Pi
                callback=callback,
            )
        except Exception as e:
            errors.append(f"  {rate} Hz: {e}")
            continue

        if rate != PREFERRED_SAMPLERATE and _working_rate is None:
            print(f"[STT] This microphone doesn't support {PREFERRED_SAMPLERATE} Hz; "
                  f"using its native {rate} Hz instead (Vosk resamples).")
        _working_rate = rate
        return stream, rate

    _working_rate = None    # re-probe next time (e.g. the mic was unplugged)
    raise RuntimeError(
        f"Could not open the microphone (device={device!r}):\n" + "\n".join(errors) +
        "\nRun mic_check.py to list the devices, then set input_device in config/audio.yaml."
    )


def _start_stream(device):
    global _stream, _stream_rate
    stream, rate = _open_stream(device)
    stream.start()
    _stream, _stream_rate = stream, rate
    return rate


def _close_stream():
    """Stop and close the microphone stream, never blocking for more than a couple of seconds."""
    global _stream, _stream_rate
    stream, _stream, _stream_rate = _stream, None, None
    if stream is None:
        return

    def _shutdown():
        try:
            stream.abort()
            stream.close()
        except Exception:
            pass

    worker = threading.Thread(target=_shutdown, daemon=True)
    worker.start()
    worker.join(timeout=2)      # a stalled stream can hang in here; don't wait for it


def _ensure_stream(device):
    """Make sure the microphone stream is running. Returns its sample rate."""
    if _stream is not None and _stream.active:
        return _stream_rate
    _close_stream()
    return _start_stream(device)


def close():
    """Release the microphone. Call this when the program is finishing."""
    _close_stream()


def listen() -> str:
    """Capture audio and return the recognised text ('' if nothing was understood)."""
    global _listening, _overflow_count

    if model is None:
        raise RuntimeError("STT model not initialised. Call init_sst() first.")

    device = _input_device()
    rate = _ensure_stream(device)
    rec = KaldiRecognizer(model, rate)

    _drain_queue()
    _overflow_count = 0
    _listening = True
    try:
        print("Listening...")
        idle_polls = 0
        restarts = 0
        speech_started = None

        while True:
            try:
                data = q.get(timeout=POLL_S)
            except queue.Empty:
                idle_polls += 1
                if idle_polls >= STALL_POLLS:
                    idle_polls = 0
                    if restarts < MAX_RESTARTS:
                        restarts += 1
                        print("[STT] No audio is arriving from the microphone; reopening it...")
                        _close_stream()
                        rate = _start_stream(device)
                        rec = KaldiRecognizer(model, rate)
                        speech_started = None
                        _drain_queue()
                    elif restarts == MAX_RESTARTS:
                        restarts += 1
                        print("[STT] Still no audio. Wrong device, or the microphone was unplugged? "
                              "Run mic_check.py.")
                continue
            idle_polls = 0

            # normal end of utterance (Vosk detected silence after speech)
            if rec.AcceptWaveform(data):
                return json.loads(rec.Result()).get("text", "")

            # safety valve: never listen to one endless utterance
            if speech_started is None:
                if json.loads(rec.PartialResult()).get("partial"):
                    speech_started = time.time()
            elif time.time() - speech_started > MAX_UTTERANCE_S:
                return json.loads(rec.FinalResult()).get("text", "")
    finally:
        _listening = False
        if _diagnostic and _overflow_count:
            print(f"[STT] {_overflow_count} audio glitch(es) (input overflow) while listening. "
                  "The Pi may be overloaded: check free -h / top.")