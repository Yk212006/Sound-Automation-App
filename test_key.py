import time
import pyautogui

print("You have 5 seconds. Switch to your slideshow window now...")
time.sleep(5)

print("Sending RIGHT arrow key now.")
pyautogui.press("right")
print("Done.")
