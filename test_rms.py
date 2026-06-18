# test_rms.py
import sounddevice as sd
import numpy as np

samplerate = 16000
duration = 6
print("Recording for", duration, "s. Speak or clap now...")
rec = sd.rec(int(duration * samplerate), samplerate=samplerate, channels=1, dtype='int16')
sd.wait()
arr = rec.flatten().astype('float32')/32768.0
# print RMS windows
win = 1024
for i in range(0, len(arr), win):
    w = arr[i:i+win]
    if w.size:
        rms = float((w**2).mean()**0.5)
        if rms > 0.002:   # only print non-trivial values
            print(f"win {i//win:04d}: rms={rms:.6f}")
print("Done.")
