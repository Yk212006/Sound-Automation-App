# test_vosk_load.py
from vosk import Model
import sys, os
p = "C:/Users/yatin/Music/SoundAutoApp/vosk-model-small-en-in-0.4"
print("Checking model path:", p)
print("Exists?", os.path.isdir(p))
try:
    m = Model(p)
    print("Model loaded OK.")
except Exception as e:
    print("Model load failed:", e)
