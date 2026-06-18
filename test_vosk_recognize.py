# test_vosk_recognize.py
import sounddevice as sd
import vosk, json
SR = 16000
DUR = 5
MODEL = r"C:/Users/yatin/Music/SoundAutoApp/vosk-model-small-en-in-0.4"  # adjust if your folder name differs
print("Recording for", DUR, "s. Say: 'next y k' clearly.")
rec = sd.rec(int(DUR*SR), samplerate=SR, channels=1, dtype='int16')
sd.wait()
data = rec.tobytes()
model = vosk.Model(MODEL)
recog = vosk.KaldiRecognizer(model, SR)
chunk = 4000
i = 0
while i < len(data):
    part = data[i:i+chunk]
    recog.AcceptWaveform(part)
    i += chunk
res = recog.FinalResult()
print("VOSK raw result:", res)
try:
    j = json.loads(res)
    print("Recognized text:", repr(j.get("text","")))
except Exception as e:
    print("Parse error:", e)
