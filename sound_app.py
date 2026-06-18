# sound_app_ui_opt2_with_events.py
"""
Less-stuffed UI (tabbed, spaced) for the sound automation app.
This variant writes machine-friendly event lines to `sound_app_events.log` so external orchestrators
(UiPath, other apps) can read detected keywords and claps.

Save into project (e.g. C:/Users/yatin/Music/SoundAutoApp) and run:
    venv\Scripts\activate
    python sound_app_ui_opt2_with_events.py

It uses your existing VOSK model & worker logic; no recognition changes were made,
only small logging/IPC additions (APP_DIR & EVENT_LOG and event writes).
"""

import sys, os, json, time
from pathlib import Path
from queue import Queue, Empty

from PyQt5 import QtWidgets, QtCore, QtGui
import numpy as np
import sounddevice as sd
import pyautogui
import warnings
warnings.filterwarnings("ignore", category=UserWarning, module="pywinauto")

# Optional focus libs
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

# --- Event log (for UiPath / external watchers) ---
APP_DIR = Path(__file__).parent
EVENT_LOG = APP_DIR / "sound_app_events.log"

# config
MODEL_FOLDER_NAME = "vosk-model-small-en-in-0.4"
DEFAULT_THRESHOLD = 0.25
CLAP_DEBOUNCE = 0.5
KEYWORD_DEBOUNCE = 0.8
SETTINGS_FILE = Path.home() / ".sound_auto_keyword_settings.json"

# bundled_model_path and focusing helpers (same as previous implementation)
def bundled_model_path(default_name):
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

def focus_window_by_title(substring, timeout=1.0):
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
                        if substring in (w.window_text() or "").lower():
                            try:
                                w.set_focus()
                            except Exception:
                                try:
                                    w.wrapper_object().set_focus()
                                except Exception:
                                    pass
                            time.sleep(0.08)
                            return True
                    except Exception:
                        continue
                time.sleep(0.06)
        except Exception:
            pass
    if _HAS_PYGET:
        try:
            for w in gw.getAllWindows():
                try:
                    if substring in (w.title or "").lower():
                        try:
                            w.activate()
                            time.sleep(0.08)
                            return True
                        except Exception:
                            pass
                except Exception:
                    continue
        except Exception:
            pass
    # basic Win32 fallback
    try:
        import ctypes, ctypes.wintypes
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
        end = time.time() + timeout
        while time.time() < end:
            holder = ctypes.c_void_p(0)
            EnumWindows(EnumWindowsProc(foreach), ctypes.byref(holder))
            hwnd = holder.value
            if hwnd:
                try:
                    curr = kernel32.GetCurrentThreadId()
                    fg = user32.GetForegroundWindow()
                    fg_thread = user32.GetWindowThreadProcessId(fg, 0)
                    user32.AttachThreadInput(fg_thread, curr, True)
                    user32.ShowWindow(hwnd, 5)
                    user32.SetForegroundWindow(hwnd)
                    user32.AttachThreadInput(fg_thread, curr, False)
                    time.sleep(0.08)
                    return True
                except Exception:
                    try:
                        user32.SetForegroundWindow(hwnd)
                        time.sleep(0.08)
                        return True
                    except Exception:
                        return False
            time.sleep(0.06)
    except Exception:
        pass
    return False

def try_focus_target():
    for name in ["powerpoint slide show", "powerpoint", "vlc", "vlc media player", "chrome", "firefox", "microsoft edge"]:
        if focus_window_by_title(name, timeout=0.5):
            return True
    return False

# Audio worker (same core as before)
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

                # clap RMS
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

                # VOSK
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
                            for k in self.mappings.keys():
                                if k in text:
                                    matched = k
                                    break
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

# performer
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

# ---------- Compact/tabbed GUI ----------
class MainWindow(QtWidgets.QWidget):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Sound Automation — Compact UI")
        self.resize(860, 520)

        # base fonts and spacing
        base_font = QtGui.QFont("Segoe UI", 9)
        self.setFont(base_font)
        self.main_layout = QtWidgets.QVBoxLayout()
        self.main_layout.setContentsMargins(14, 12, 14, 12)
        self.main_layout.setSpacing(12)

        # Top row: model path + buttons
        top_h = QtWidgets.QHBoxLayout()
        top_h.setSpacing(8)
        self.model_path = QtWidgets.QLineEdit(bundled_model_path(MODEL_FOLDER_NAME))
        self.model_path.setMinimumWidth(420)
        self.browse_btn = QtWidgets.QPushButton("Browse...")
        self.calib_btn = QtWidgets.QPushButton("Calibrate")
        top_h.addWidget(QtWidgets.QLabel("Model:"))
        top_h.addWidget(self.model_path)
        top_h.addWidget(self.browse_btn)
        top_h.addWidget(self.calib_btn)
        self.main_layout.addLayout(top_h)

        # Second row: Start/Stop, Threshold and status
        ctrl_h = QtWidgets.QHBoxLayout()
        ctrl_h.setSpacing(12)
        self.start_btn = QtWidgets.QPushButton("Start")
        self.start_btn.setFixedHeight(36)
        self.stop_btn = QtWidgets.QPushButton("Stop")
        self.stop_btn.setFixedHeight(36)
        self.stop_btn.setEnabled(False)
        self.threshold_slider = QtWidgets.QSlider(QtCore.Qt.Horizontal)
        self.threshold_slider.setRange(1, 100)
        self.threshold_slider.setValue(int(DEFAULT_THRESHOLD*100))
        self.threshold_label = QtWidgets.QLabel(f"Threshold: {DEFAULT_THRESHOLD:.2f}")
        self.use_clap = QtWidgets.QCheckBox("Enable clap")
        self.use_clap.setChecked(True)
        self.auto_focus = QtWidgets.QCheckBox("Auto-focus")
        self.auto_focus.setChecked(True)
        self.status_label = QtWidgets.QLabel()
        self._set_status("stopped")
        ctrl_h.addWidget(self.start_btn)
        ctrl_h.addWidget(self.stop_btn)
        ctrl_h.addWidget(self.threshold_label)
        ctrl_h.addWidget(self.threshold_slider, 1)
        ctrl_h.addWidget(self.use_clap)
        ctrl_h.addWidget(self.auto_focus)
        ctrl_h.addStretch()
        ctrl_h.addWidget(self.status_label)
        self.main_layout.addLayout(ctrl_h)

        # Tabs: Controls | Mappings | Log
        tabs = QtWidgets.QTabWidget()
        tabs.setTabPosition(QtWidgets.QTabWidget.North)
        tabs.setMovable(False)
        tabs.setDocumentMode(True)

        # Controls tab (help + device listing)
        tab_controls = QtWidgets.QWidget()
        tc_layout = QtWidgets.QVBoxLayout()
        tc_layout.setContentsMargins(8,8,8,8)
        tc_layout.setSpacing(8)
        self.device_list_btn = QtWidgets.QPushButton("List Audio Devices (console)")
        self.help_label = QtWidgets.QLabel("Click Start, then focus your slideshow/video and speak commands like 'next yk'.")
        self.help_label.setWordWrap(True)
        tc_layout.addWidget(self.help_label)
        tc_layout.addWidget(self.device_list_btn)
        tc_layout.addStretch()
        tab_controls.setLayout(tc_layout)

        # Mappings tab
        tab_maps = QtWidgets.QWidget()
        tm_layout = QtWidgets.QVBoxLayout()
        tm_layout.setContentsMargins(6,6,6,6)
        tm_layout.setSpacing(8)
        self.mapping_table = QtWidgets.QTableWidget(0,3)
        self.mapping_table.setHorizontalHeaderLabels(["Keyword","Action","Value"])
        self.mapping_table.horizontalHeader().setStretchLastSection(True)
        self.mapping_table.verticalHeader().setVisible(False)
        self.mapping_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.mapping_table.setAlternatingRowColors(True)
        # put the table into a scroll area to avoid expanding whole window
        table_frame = QtWidgets.QFrame()
        tf_layout = QtWidgets.QVBoxLayout()
        tf_layout.setContentsMargins(0,0,0,0)
        tf_layout.addWidget(self.mapping_table)
        table_frame.setLayout(tf_layout)
        map_btns = QtWidgets.QHBoxLayout()
        self.add_map_btn = QtWidgets.QPushButton("Add")
        self.del_map_btn = QtWidgets.QPushButton("Delete")
        self.save_map_btn = QtWidgets.QPushButton("Save")
        self.load_map_btn = QtWidgets.QPushButton("Reload")
        map_btns.addWidget(self.add_map_btn)
        map_btns.addWidget(self.del_map_btn)
        map_btns.addStretch()
        map_btns.addWidget(self.save_map_btn)
        map_btns.addWidget(self.load_map_btn)
        tm_layout.addWidget(table_frame)
        tm_layout.addLayout(map_btns)
        tab_maps.setLayout(tm_layout)

        # Log tab
        tab_log = QtWidgets.QWidget()
        lg_layout = QtWidgets.QVBoxLayout()
        lg_layout.setContentsMargins(6,6,6,6)
        lg_layout.setSpacing(6)
        self.log = QtWidgets.QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(180)
        lg_layout.addWidget(self.log)
        tab_log.setLayout(lg_layout)

        tabs.addTab(tab_controls, "Controls")
        tabs.addTab(tab_maps, "Mappings")
        tabs.addTab(tab_log, "Log")
        self.main_layout.addWidget(tabs)

        # bottom help row
        bottom = QtWidgets.QHBoxLayout()
        bottom.setContentsMargins(0,0,0,0)
        bottom.addWidget(QtWidgets.QLabel("Tip: click inside slideshow then give commands."))
        bottom.addStretch()
        self.main_layout.addLayout(bottom)

        self.setLayout(self.main_layout)

        # state
        self.worker = None
        self.thread = None
        self.settings = {}
        self.load_settings_and_populate()

        # connect signals
        self.browse_btn.clicked.connect(self.browse_model)
        self.calib_btn.clicked.connect(self.calibrate)
        self.start_btn.clicked.connect(self.start_listening)
        self.stop_btn.clicked.connect(self.stop_listening)
        self.device_list_btn.clicked.connect(self.list_audio_devices)
        self.add_map_btn.clicked.connect(self.add_mapping_row)
        self.del_map_btn.clicked.connect(self.remove_selected_rows)
        self.save_map_btn.clicked.connect(self.save_mappings)
        self.load_map_btn.clicked.connect(self.load_settings_and_populate)
        self.threshold_slider.valueChanged.connect(self.on_threshold_change)
        self.mapping_table.itemDoubleClicked.connect(self.mapping_table.editItem)

    def _set_status(self, state):
        if state == "listening":
            self.status_label.setText('<span style="color:green;font-weight:600">● Listening</span>')
        elif state == "error":
            self.status_label.setText('<span style="color:orange;font-weight:600">● Error</span>')
        else:
            self.status_label.setText('<span style="color:gray;font-weight:600">● Stopped</span>')

    # ---------- Updated log_msg: writes GUI log + event log ----------
    def log_msg(self, *parts):
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        line = f"[{ts}] " + " ".join(map(str, parts))
        try:
            # GUI
            self.log.append(line)
        except Exception:
            pass
        try:
            # Append to machine-readable event log as well (plain text)
            # We append full human line for general logging, but explicit EVENT: lines are written where needed
            with open(EVENT_LOG, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except Exception:
            pass

    def browse_model(self):
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Select VOSK model folder", str(Path.cwd()))
        if d:
            self.model_path.setText(d)

    def list_audio_devices(self):
        try:
            devs = sd.query_devices()
            print("Audio devices:")
            for i, d in enumerate(devs):
                print(i, d['name'])
            self.log_msg("Device list printed to console.")
        except Exception as e:
            self.log_msg("Device error:", e)

    def calibrate(self):
        self.log_msg("Calibrating for 3s (clap once).")
        try:
            d = sd.rec(int(3*16000), samplerate=16000, channels=1, dtype='int16')
            sd.wait()
            peak = float(max(abs(d.flatten()))) / 32768.0
            suggested = float(np.clip(peak * 0.45, 0.02, 0.9))
            self.threshold_slider.setValue(int(suggested*100))
            self.log_msg(f"Calibrated. suggested={suggested:.2f}")
        except Exception as e:
            self.log_msg("Calib error:", e)

    def on_threshold_change(self, v):
        thr = v / 100.0
        self.threshold_label.setText(f"Threshold: {thr:.2f}")
        self.settings['threshold'] = thr

    # mapping helpers
    def add_mapping_row(self, default_kw="next yk", default_type="next", default_val=""):
        r = self.mapping_table.rowCount()
        self.mapping_table.insertRow(r)
        self.mapping_table.setItem(r, 0, QtWidgets.QTableWidgetItem(default_kw))
        combo = QtWidgets.QComboBox()
        combo.addItems(["next","previous","playpause","custom"])
        idx = combo.findText(default_type)
        combo.setCurrentIndex(idx if idx>=0 else 0)
        self.mapping_table.setCellWidget(r,1,combo)
        self.mapping_table.setItem(r,2,QtWidgets.QTableWidgetItem(default_val))

    def remove_selected_rows(self):
        rows = sorted(set(idx.row() for idx in self.mapping_table.selectedIndexes()), reverse=True)
        for r in rows:
            self.mapping_table.removeRow(r)

    def save_mappings(self):
        maps = {}
        for r in range(self.mapping_table.rowCount()):
            kw = self.mapping_table.item(r,0)
            if not kw: continue
            k = kw.text().strip().lower()
            widget = self.mapping_table.cellWidget(r,1)
            t = widget.currentText() if widget else "custom"
            val_item = self.mapping_table.item(r,2)
            v = val_item.text().strip() if val_item else ""
            if k:
                maps[k] = (t,v)
        self.settings['mappings'] = maps
        self.settings['model_path'] = self.model_path.text().strip()
        self.settings['threshold'] = self.threshold_slider.value()/100.0
        self.settings['use_clap'] = bool(self.use_clap.isChecked())
        self.settings['auto_focus'] = bool(self.auto_focus.isChecked())
        try:
            SETTINGS_FILE.write_text(json.dumps(self.settings))
            self.log_msg("Mappings saved.")
            # Also write a compact machine event for mappings saved
            try:
                with open(EVENT_LOG, "a", encoding="utf-8") as f:
                    f.write("EVENT:MAPPINGS_SAVED\n")
            except Exception:
                pass
        except Exception as e:
            self.log_msg("Save error:", e)

    def load_settings_and_populate(self):
        self.settings = {}
        if SETTINGS_FILE.exists():
            try:
                self.settings = json.loads(SETTINGS_FILE.read_text())
            except Exception:
                self.settings = {}
        model_path = self.settings.get('model_path') or bundled_model_path(MODEL_FOLDER_NAME)
        self.model_path.setText(model_path)
        thr = float(self.settings.get('threshold', DEFAULT_THRESHOLD))
        self.threshold_slider.setValue(int(thr*100))
        self.use_clap.setChecked(bool(self.settings.get('use_clap', True)))
        self.auto_focus.setChecked(bool(self.settings.get('auto_focus', True)))
        self.mapping_table.setRowCount(0)
        maps = self.settings.get('mappings', {})
        if maps:
            for k,(t,v) in maps.items():
                self.add_mapping_row(k,t,v)
        else:
            self.add_mapping_row("next yk","next","")
            self.add_mapping_row("previous yk","previous","")
            self.add_mapping_row("pause yk","playpause","")
            self.add_mapping_row("play yk","playpause","")
        self.log_msg("Loaded settings.")

    def start_listening(self):
        if self.worker:
            self.log_msg("Already running.")
            return
        model_path = self.model_path.text().strip()
        if not model_path or not os.path.isdir(model_path):
            self.log_msg("Set valid model folder.")
            return
        maps={}
        for r in range(self.mapping_table.rowCount()):
            kw = self.mapping_table.item(r,0)
            if not kw: continue
            k = kw.text().strip().lower()
            widget = self.mapping_table.cellWidget(r,1)
            t = widget.currentText() if widget else "custom"
            v = self.mapping_table.item(r,2).text().strip() if self.mapping_table.item(r,2) else ""
            maps[k]=(t,v)
        thr=self.threshold_slider.value()/100.0
        self.worker = AudioWorker(model_path=model_path, samplerate=16000, threshold=thr, mappings=maps)
        self.thread = QtCore.QThread()
        self.worker.moveToThread(self.thread)
        self.thread.started.connect(self.worker.start)
        self.worker.clap_detected.connect(self.on_clap)
        self.worker.keyword_detected.connect(self.on_keyword)
        self.worker.error.connect(lambda s: self._on_worker_error(s))
        self.worker.started.connect(lambda: self._on_worker_started())
        self.worker.stopped.connect(lambda: self._on_worker_stopped())
        self.thread.start()
        self.log_msg("Worker starting...")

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
        self.worker=None
        self.thread=None
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self._set_status("stopped")
        self.log_msg("Stopped.")

    def _on_worker_started(self):
        self.log_msg("Worker started.")
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        self._set_status("listening")

    def _on_worker_stopped(self):
        self.log_msg("Worker stopped.")
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        self._set_status("stopped")

    def _on_worker_error(self, s):
        self.log_msg("Worker error:"+str(s))
        self._set_status("error")

    # ---------- handlers updated to emit compact EVENT lines ----------
    def on_clap(self):
        self.log_msg("Clap detected.")
        # machine event
        try:
            with open(EVENT_LOG, "a", encoding="utf-8") as f:
                f.write("EVENT:CLAP\n")
        except Exception:
            pass
        if self.use_clap.isChecked():
            if self.auto_focus.isChecked():
                try_focus_target()
            perform_action("next","")
            self.log_msg("Clap -> next executed.")

    def on_keyword(self, keyword):
        # Emit GUI log
        self.log_msg("Keyword detected: "+str(keyword))
        # machine event — write concise token
        try:
            with open(EVENT_LOG, "a", encoding="utf-8") as f:
                f.write(f"EVENT:KEYWORD:{keyword}\n")
        except Exception:
            pass

        mapping = self.worker.mappings.get(keyword) if self.worker else None
        if not mapping:
            mapping = self.settings.get('mappings', {}).get(keyword)
        if not mapping:
            self.log_msg("No mapping for "+str(keyword))
            return
        action_type, action_val = mapping
        if self.auto_focus.isChecked():
            try_focus_target()
        perform_action(action_type, action_val)
        self.log_msg(f"Executed mapping: {action_type} {action_val}")

    def closeEvent(self, event):
        self.stop_listening()
        super().closeEvent(event)

# main
def main():
    app = QtWidgets.QApplication(sys.argv)
    w = MainWindow()
    w.show()
    sys.exit(app.exec_())

if __name__ == "__main__":
    main()
