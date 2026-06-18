# test_worker_debug.py (fixed)
import sounddevice as sd, vosk, time
MODEL = r"C:/Users/yatin/Music/SoundAutoApp/vosk-model-small-en-in-0.4"
SR = 16000

try:
    model = vosk.Model(MODEL)
except Exception as e:
    print("Failed to load model:", e)
    raise SystemExit(1)

recog = vosk.KaldiRecognizer(model, SR)
print("Streaming — speak 'next yk' now. Ctrl+C to stop.")

def cb(indata, frames, t, status):
    if status:
        print("Status:", status)
    # convert cffi buffer to bytes safely
    try:
        data_bytes = bytes(indata)
    except Exception:
        # fallback
        data_bytes = memoryview(indata).tobytes()
    if recog.AcceptWaveform(data_bytes):
        print("VOSK result:", recog.Result())

try:
    with sd.RawInputStream(samplerate=SR, blocksize=8000, dtype='int16', channels=1, callback=cb):
        while True:
            time.sleep(0.1)
except KeyboardInterrupt:
    print("Stopped by user.")
except Exception as e:
    print("Stream error:", e)
