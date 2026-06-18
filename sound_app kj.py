"""
sound_app.py
Offline voice + clap automation app with editable keyword->action mappings.

How to prepare (quick):
1) Create project folder (example):
   C:/Users/yatin/Music/SoundAutoApp

2) Download & extract VOSK small model into project folder:
   Example:
   C:/Users/yatin/Music/SoundAutoApp/vosk-model-small-en-in-0.4

3) Create & activate venv:
   cd C:/Users/yatin/Music/SoundAutoApp
   python -m venv venv
   venv/Scripts/activate

4) Install required Python packages:
   pip install PyQt5 sounddevice vosk pyautogui numpy pywinauto pygetwindow

5) Save this file as sound_app.py and run:
   python sound_app.py

Packaging (PyInstaller) example:
   pip install pyinstaller
   pyinstaller --onefile --windowed --add-data "vosk-model-small-en-in-0.4;vosk-model-small-en-in-0.4" sound_app.py
"""

import sys
import os
import json
import time
from pathlib import Path
from queue import Queue, Empty

# Silence pywinauto UserWarning about STA thread mode (optional)
import warnings
warnings.filterwarnings("ignore", category=UserWarning, module="pywinauto")

# GUI and audio
from PyQt5 import QtWidgets, QtCore
import numpy as np
import sounddevice as sd
import pyautogui

# try to import focus helpers if available
try:
    from pywinauto import Desktop
    _HAS_PYWIN = True
except Exception:
    _HAS_PYWIN = False

try:
    import pygetwindow as gw
    _HAS_PYGET = True
except Exception:
    _HAS_PYGET = False

# --------- CONFIG (edit as needed) ----------
MODEL_FOLDER_NAME = "vosk-model-small-en-in-0.4"  # change if you use a different model folder name
DEFAULT_THRESHOLD = 0.25  # RMS threshold for clap detection (0.0..1.0)
CLAP_DEBOUNCE = 0.5
KEYWORD_DEBOUNCE = 0.8
SETTINGS_FILE = Path.home() / ".sound_auto_keyword_settings.json"
# --------------------------------------------

def bundled_model_path(default_name):
    """
    Try to locate the model folder:
      1) environment variable SOUND_AUTO_MODEL_PATH
      2) if running from PyInstaller onefile, check sys._MEIPASS/default_name
      3) cwd/default_name
      4) script_dir/default_name
      5) return default_name (as fallback)
    """
    env_path = os.environ.get("SOUND_AUTO_MODEL_PATH")
    if env_path and os.path.isdir(env_path):
        return env_path

    if getattr(sys, "_MEIPASS", None):
        candidate = os.path.join(sys._MEIPASS, default_name)
        if os.path.isdir(candidate):
            return candidate

    candidate = os.path.join(os.getcwd(), default_name)
    if os.path.isdir(candidate):
        return candidate

    script_dir = os.path.dirname(os.path.abspath(__file__))
    candidate = os.path.join(script_dir, default_name)
    if os.path.isdir(candidate):
        return candidate

    return default_name

# Window focusing utilities (Windows). Try pywinauto, then pygetwindow, then Win32 fallback.
def focus_window_by_title(substring, timeout=3.0):
    substring = substring.lower()
    deadline = time.time() + timeout

    if _HAS_PYWIN:
        try:
            desktop = Desktop(backend="uia")
            while time.time() < deadline:
                try:
                    wins = desktop.windows()
                except Exception:
                    wins = []
                for w in wins:
                    try:
                        title = (w.window_text() or "").lower()
                        if substring in title:
                            try:
                                w.set_focus()
                            except Exception:
                                try:
                                    w.wrapper_object().set_focus()
                                except Exception:
                                    pass
                            time.sleep(0.12)
                            return True
                    except Exception:
                        continue
                time.sleep(0.15)
        except Exception:
            pass

    if _HAS_PYGET:
        try:
            windows = gw.getAllWindows()
            for w in windows:
                try:
                    title = (w.title or "").lower()
                    if substring in title:
                        try:
                            w.activate()
                            time.sleep(0.12)
                            return True
                        except Exception:
                            pass
                except Exception:
                    continue
        except Exception:
            pass

    # Win32 fallback
    try:
        import ctypes
        import ctypes.wintypes
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32

        EnumWindows = user32.EnumWindows
        EnumWindowsProc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)

        def foreach(hwnd, lParam):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buff = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buff, length + 1)
                title = buff.value
                if substring in title.lower():
                    ctypes.cast(lParam, ctypes.POINTER(ctypes.c_void_p)).contents.value = hwnd
                    return False
            return True

        while time.time() < deadline:
            hwnd_holder = ctypes.c_void_p(0)
            EnumWindows(EnumWindowsProc(foreach), ctypes.byref(hwnd_holder))
            hwnd = hwnd_holder.value
            if hwnd and hwnd != 0:
                try:
                    current_thread = kernel32.GetCurrentThreadId()
                    fg_window = user32.GetForegroundWindow()
                    fg_thread = user32.GetWindowThreadProcessId(fg_window, 0)
                    user32.AttachThreadInput(fg_thread, current_thread, True)
                    user32.ShowWindow(hwnd, 5)
                    user32.SetForegroundWindow(hwnd)
                    user32.AttachThreadInput(fg_thread, current_thread, False)
                    time.sleep(0.12)
                    return True
                except Exception:
                    try:
                        user32.SetForegroundWindow(hwnd)
                        time.sleep(0.12)
                        return True
                    except Exception:
                        return False
            time.sleep(0.15)
    except Exception:
        pass

    return False

def try_focus_target():
    for name in ["powerpoint slide show", "powerpoint", "vlc", "vlc media player", "chrome", "firefox", "microsoft edge"]:
        if focus_window_by_title(name, timeout=0.7):
            return True
    return False

# ---------- Audio worker (VOSK + clap) ----------
class AudioWorker(QtCore.QObject):
    clap_detected = QtCore.pyqtSignal()
    keyword_detected = QtCore.pyqtSignal(str)
    error = QtCore.pyqtSignal(str)
    started = QtCore.pyqtSignal()
    stopped = QtCore.pyqtSignal()

    def __init__(self, model_path, samplerate=16000, threshold=DEFAULT_THRESHOLD, mappings=None):
        super().__init__()
        self.model_path = model_path
        self.samplerate = samplerate
        self.threshold = threshold
        self._queue = Queue()
        self._stream = None
        self._rec = None
        self._running = False
        self._last_clap = 0
        self._last_keyword = 0
        self.mappings = mappings if mappings else {}

    def start(self):
        # lazy import vosk
        try:
            import vosk
        except Exception as e:
            self.error.emit(f"VOSK import error: {e}")
            return

        if not os.path.isdir(self.model_path):
            self.error.emit(f"Model path not found: {self.model_path}")
            return

        try:
            model = vosk.Model(self.model_path)
            self._rec = vosk.KaldiRecognizer(model, float(self.samplerate))
        except Exception as e:
            self.error.emit(f"VOSK model load error: {e}")
            return

        try:
            self._stream = sd.RawInputStream(samplerate=self.samplerate, blocksize=8000,
                                            dtype='int16', channels=1, callback=self._callback)
            self._stream.start()
        except Exception as e:
            self.error.emit(f"sounddevice stream error: {e}")
            return

        self._running = True
        self.started.emit()

        try:
            while self._running:
                try:
                    data = self._queue.get(timeout=0.2)
                except Empty:
                    continue
                if not data:
                    continue

                # Clap detection (RMS)
                try:
                    arr = np.frombuffer(data, dtype=np.int16).astype(np.float32) / 32768.0
                    if arr.size > 0:
                        rms = float(np.sqrt(np.mean(arr ** 2)))
                        if rms >= self.threshold:
                            now = time.time()
                            if now - self._last_clap > CLAP_DEBOUNCE:
                                self._last_clap = now
                                self.clap_detected.emit()
                except Exception:
                    pass

                # VOSK keyword spotting (patched and robust)
                try:
                    if self._rec.AcceptWaveform(data):
                        res = self._rec.Result()
                        import json as _json
                        j = _json.loads(res)
                        text = j.get("text", "").strip().lower()

                        if text:
                            now = time.time()
                            if now - self._last_keyword < KEYWORD_DEBOUNCE:
                                continue

                            def toks(s):
                                import re
                                s2 = re.sub(r"[^a-z0-9 ]+", " ", s.lower())
                                return [t.strip() for t in s2.split() if t.strip()]

                            tokens = toks(text)
                            matched = None

                            # direct substring match
                            for k in self.mappings.keys():
                                if k in text:
                                    matched = k
                                    break

                            # heuristics fallback
                            def find_mapping_start(prefix):
                                for m in self.mappings.keys():
                                    if m.startswith(prefix):
                                        return m
                                return None

                            if not matched:
                                if ("next" in tokens or "forward" in tokens):
                                    matched = find_mapping_start("next")

                                if not matched and ("previous" in tokens or "back" in tokens or "prev" in tokens):
                                    matched = find_mapping_start("previous")

                                if not matched and ("pause" in tokens or "stop" in tokens):
                                    matched = find_mapping_start("pause")

                                if not matched and ("play" in tokens or "resume" in tokens or "start" in tokens):
                                    matched = find_mapping_start("play")

                            if matched:
                                self._last_keyword = now
                                self.keyword_detected.emit(matched)

                except Exception:
                    pass

        except Exception as e:
            self.error.emit(f"Audio worker loop error: {e}")

        try:
            if self._stream:
                self._stream.stop()
                self._stream.close()
                self._stream = None
        except Exception:
            pass

        self.stopped.emit()

    def _callback(self, indata, frames, time_info, status):
        try:
            self._queue.put(bytes(indata))
        except Exception:
            pass

    def stop(self):
        self._running = False

# ---------- action performer ----------
def perform_action(action_type, action_value):
    try:
        if action_type == "next":
            pyautogui.press("right")
        elif action_type == "previous":
            pyautogui.press("left")
        elif action_type == "playpause":
            pyautogui.press("space")
        elif action_type == "custom":
            v = action_value.strip()
            if not v:
                return
            if "+" in v:
                parts = [p.strip() for p in v.split("+") if p.strip()]
                pyautogui.hotkey(*parts)
            elif "," in v:
                parts = [p.strip() for p in v.split(",") if p.strip()]
                for p in parts:
                    pyautogui.press(p)
            else:
                pyautogui.press(v)
    except Exception as e:
        print("perform_action error:", e)

# ---------- GUI ----------
class MainWindow(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Sound Automation - Offline (VOSK) - Editor")
        self.resize(760, 560)

        self.model_path_edit = QtWidgets.QLineEdit(bundled_model_path(MODEL_FOLDER_NAME))
        self.browse_btn = QtWidgets.QPushButton("Browse Model")
        self.threshold_slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.threshold_slider.setRange(1, 100)
        self.threshold_slider.setValue(int(DEFAULT_THRESHOLD * 100))
        self.threshold_label = QtWidgets.QLabel(f"Threshold: {DEFAULT_THRESHOLD:.2f}")
        self.calib_btn = QtWidgets.QPushButton("Calibrate (clap)")
        self.list_dev_btn = QtWidgets.QPushButton("List Audio Devices (console)")
        self.start_btn = QtWidgets.QPushButton("Start Listening")
        self.stop_btn = QtWidgets.QPushButton("Stop")
        self.add_map_btn = QtWidgets.QPushButton("Add Mapping")
        self.remove_map_btn = QtWidgets.QPushButton("Remove Selected")
        self.save_map_btn = QtWidgets.QPushButton("Save Mappings")
        self.load_map_btn = QtWidgets.QPushButton("Reload Mappings")
        self.use_clap_chk = QtWidgets.QCheckBox("Enable single-clap action")
        self.use_clap_chk.setChecked(True)
        self.auto_focus_chk = QtWidgets.QCheckBox("Try to auto-focus target app before sending keys")
        self.auto_focus_chk.setChecked(True)

        self.mapping_table = QtWidgets.QTableWidget(0, 3)
        self.mapping_table.setHorizontalHeaderLabels(["Keyword (phrase)", "Action Type", "Action Value"])
        self.mapping_table.horizontalHeader().setStretchLastSection(True)

        self.log = QtWidgets.QTextEdit()
        self.log.setReadOnly(True)

        top_layout = QtWidgets.QHBoxLayout()
        top_layout.addWidget(QtWidgets.QLabel("VOSK Model Path:"))
        top_layout.addWidget(self.model_path_edit)
        top_layout.addWidget(self.browse_btn)

        ctrl_layout = QtWidgets.QHBoxLayout()
        ctrl_layout.addWidget(self.threshold_label)
        ctrl_layout.addWidget(self.threshold_slider)
        ctrl_layout.addWidget(self.calib_btn)
        ctrl_layout.addWidget(self.list_dev_btn)

        run_layout = QtWidgets.QHBoxLayout()
        run_layout.addWidget(self.start_btn)
        run_layout.addWidget(self.stop_btn)
        run_layout.addWidget(self.use_clap_chk)
        run_layout.addWidget(self.auto_focus_chk)

        map_btn_layout = QtWidgets.QHBoxLayout()
        map_btn_layout.addWidget(self.add_map_btn)
        map_btn_layout.addWidget(self.remove_map_btn)
        map_btn_layout.addWidget(self.save_map_btn)
        map_btn_layout.addWidget(self.load_map_btn)

        layout = QtWidgets.QVBoxLayout()
        layout.addLayout(top_layout)
        layout.addLayout(ctrl_layout)
        layout.addLayout(run_layout)
        layout.addWidget(QtWidgets.QLabel("Keyword mappings (saved to settings):"))
        layout.addWidget(self.mapping_table)
        layout.addLayout(map_btn_layout)
        layout.addWidget(QtWidgets.QLabel("Log:"))
        layout.addWidget(self.log)
        self.setLayout(layout)

        self.worker = None
        self.thread = None
        self.settings = {}
        self.load_settings_and_populate()

        self.browse_btn.clicked.connect(self.browse_model)
        self.calib_btn.clicked.connect(self.calibrate)
        self.list_dev_btn.clicked.connect(self.list_audio_devices)
        self.start_btn.clicked.connect(self.start_listening)
        self.stop_btn.clicked.connect(self.stop_listening)
        self.add_map_btn.clicked.connect(self.add_mapping_row)
        self.remove_map_btn.clicked.connect(self.remove_selected_rows)
        self.save_map_btn.clicked.connect(self.save_mappings)
        self.load_map_btn.clicked.connect(self.load_settings_and_populate)
        self.threshold_slider.valueChanged.connect(self.on_threshold_change)

    # ---------------- UI helpers ----------------
    def log_msg(self, *parts):
        ts = time.strftime("%H:%M:%S")
        self.log.append(f"[{ts}] " + " ".join(map(str, parts)))

    def browse_model(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Select VOSK model folder", str(Path.cwd()))
        if d:
            self.model_path_edit.setText(d)

    def list_audio_devices(self):
        try:
            devs = sd.query_devices()
            print("Audio devices:")
            for i, d in enumerate(devs):
                print(i, d['name'])
            self.log_msg("Listed audio devices to console.")
        except Exception as e:
            self.log_msg("Error listing devices:", e)

    def calibrate(self):
        self.log_msg("Calibrating: record 3 seconds, clap once.")
        try:
            d = sd.rec(int(3 * 16000), samplerate=16000, channels=1, dtype='int16')
            sd.wait()
            peak = float(max(abs(d.flatten()))) / 32768.0
            suggested = float(np.clip(peak * 0.45, 0.02, 0.9))
            self.threshold_slider.setValue(int(suggested * 100))
            self.log_msg(f"Calibration done: peak={peak:.4f} suggested={suggested:.2f}")
        except Exception as e:
            self.log_msg("Calibration error:", e)

    def on_threshold_change(self, val):
        thr = val / 100.0
        self.threshold_label.setText(f"Threshold: {thr:.2f}")
        self.settings['threshold'] = thr

    # ---------------- mapping table ----------------
    def add_mapping_row(self, default_kw="next yk", default_type="next", default_val=""):
        r = self.mapping_table.rowCount()
        self.mapping_table.insertRow(r)

        kw_item = QtWidgets.QTableWidgetItem(default_kw)
        action_type_combo = QtWidgets.QComboBox()
        action_type_combo.addItems(["next", "previous", "playpause", "custom"])
        idx = action_type_combo.findText(default_type)
        action_type_combo.setCurrentIndex(idx if idx >= 0 else 0)

        action_val_item = QtWidgets.QTableWidgetItem(default_val)

        self.mapping_table.setItem(r, 0, kw_item)
        self.mapping_table.setCellWidget(r, 1, action_type_combo)
        self.mapping_table.setItem(r, 2, action_val_item)

    def remove_selected_rows(self):
        selected = sorted(set(idx.row() for idx in self.mapping_table.selectedIndexes()), reverse=True)
        for r in selected:
            self.mapping_table.removeRow(r)

    def save_mappings(self):
        mappings = {}
        for r in range(self.mapping_table.rowCount()):
            kw_item = self.mapping_table.item(r, 0)
            if kw_item is None:
                continue
            keyword = kw_item.text().strip().lower()
            widget = self.mapping_table.cellWidget(r, 1)
            action_type = widget.currentText() if widget else "custom"
            val_item = self.mapping_table.item(r, 2)
            action_val = val_item.text().strip() if val_item else ""
            if keyword:
                mappings[keyword] = (action_type, action_val)
        self.settings['mappings'] = mappings
        self.settings['model_path'] = self.model_path_edit.text().strip()
        self.settings['threshold'] = self.threshold_slider.value() / 100.0
        self.settings['use_clap'] = bool(self.use_clap_chk.isChecked())
        self.settings['auto_focus'] = bool(self.auto_focus_chk.isChecked())
        try:
            SETTINGS_FILE.write_text(json.dumps(self.settings))
            self.log_msg("Mappings saved to", str(SETTINGS_FILE))
        except Exception as e:
            self.log_msg("Error saving mappings:", e)

    def load_settings_and_populate(self):
        self.settings = {}
        if SETTINGS_FILE.exists():
            try:
                self.settings = json.loads(SETTINGS_FILE.read_text())
            except Exception:
                self.settings = {}
        model_path = self.settings.get('model_path', None)
        if not model_path:
            model_path = bundled_model_path(MODEL_FOLDER_NAME)
        self.model_path_edit.setText(model_path)
        thr = float(self.settings.get('threshold', DEFAULT_THRESHOLD))
        self.threshold_slider.setValue(int(thr * 100))
        use_clap = bool(self.settings.get('use_clap', True))
        self.use_clap_chk.setChecked(use_clap)
        self.auto_focus_chk.setChecked(bool(self.settings.get('auto_focus', True)))

        self.mapping_table.setRowCount(0)
        maps = self.settings.get('mappings', {})
        if maps:
            for k, (atype, aval) in maps.items():
                r = self.mapping_table.rowCount()
                self.mapping_table.insertRow(r)
                kw_item = QtWidgets.QTableWidgetItem(k)
                action_type_combo = QtWidgets.QComboBox()
                action_type_combo.addItems(["next", "previous", "playpause", "custom"])
                idx = action_type_combo.findText(atype) if atype else 0
                action_type_combo.setCurrentIndex(idx if idx >= 0 else 0)
                val_item = QtWidgets.QTableWidgetItem(aval)
                self.mapping_table.setItem(r, 0, kw_item)
                self.mapping_table.setCellWidget(r, 1, action_type_combo)
                self.mapping_table.setItem(r, 2, val_item)
        else:
            self.add_mapping_row("next yk", "next", "")
            self.add_mapping_row("previous yk", "previous", "")
            self.add_mapping_row("pause yk", "playpause", "")
            self.add_mapping_row("play yk", "playpause", "")

        self.log_msg("Loaded settings.")

    # ---------------- start/stop worker ----------------
    def start_listening(self):
        if self.worker:
            self.log_msg("Already running.")
            return
        model_path = self.model_path_edit.text().strip()
        if not model_path or not os.path.isdir(model_path):
            self.log_msg("Please set a valid VOSK model folder path.")
            return

        mappings = {}
        for r in range(self.mapping_table.rowCount()):
            kw_item = self.mapping_table.item(r, 0)
            if not kw_item:
                continue
            keyword = kw_item.text().strip().lower()
            widget = self.mapping_table.cellWidget(r, 1)
            action_type = widget.currentText() if widget else "custom"
            val_item = self.mapping_table.item(r, 2)
            action_val = val_item.text().strip() if val_item else ""
            if keyword:
                mappings[keyword] = (action_type, action_val)

        thr = self.threshold_slider.value() / 100.0
        self.worker = AudioWorker(model_path=model_path, samplerate=16000, threshold=thr, mappings=mappings)
        self.thread = QtCore.QThread()
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.start)
        self.worker.clap_detected.connect(self.on_clap)
        self.worker.keyword_detected.connect(self.on_keyword)
        self.worker.error.connect(lambda s: self.log_msg("Worker error:", s))
        self.worker.started.connect(lambda: self.log_msg("Worker started."))
        self.worker.stopped.connect(lambda: self.log_msg("Worker stopped."))
        self.thread.start()
        self.log_msg("Audio worker thread starting...")

    def stop_listening(self):
        if not self.worker:
            self.log_msg("Not running.")
            return
        try:
            self.worker.stop()
            self.thread.quit()
            self.thread.wait(2000)
        except Exception:
            pass
        self.worker = None
        self.thread = None
        self.log_msg("Stopped listening.")

    # ---------------- event handlers ----------------
    def on_clap(self):
        self.log_msg("Clap detected.")
        if self.use_clap_chk.isChecked():
            if self.auto_focus_chk.isChecked():
                try_focus_target()
            perform_action("next", "")
            self.log_msg("Clap -> executed 'next' action.")

    def on_keyword(self, keyword):
        self.log_msg("Keyword detected:", keyword)
        mapping = self.worker.mappings.get(keyword) if self.worker else None
        if not mapping:
            mapping = self.settings.get('mappings', {}).get(keyword)
        if not mapping:
            self.log_msg("No mapping found for", keyword)
            return
        action_type, action_val = mapping
        if self.auto_focus_chk.isChecked():
            try_focus_target()
        perform_action(action_type, action_val)
        self.log_msg(f"Executed mapping: {action_type} {action_val}")

    def closeEvent(self, event):
        self.stop_listening()
        super().closeEvent(event)

# ---------- Main ----------
def main():
    app = QtWidgets.QApplication(sys.argv)
    w = MainWindow()
    w.show()
    sys.exit(app.exec_())

if __name__ == "__main__":
    main()
