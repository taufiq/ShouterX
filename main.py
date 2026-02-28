import math
import struct
import subprocess
import sys
import tempfile
import threading
import time
import wave

import pyaudio
import pyperclip
import rumps
import whisperx
from AppKit import (
    NSAppearance,
    NSBackingStoreBuffered,
    NSColor,
    NSMakeRect,
    NSPanel,
    NSProgressIndicator,
    NSScreen,
    NSView,
    NSWindowStyleMaskBorderless,
    NSWindowStyleMaskNonactivatingPanel,
)
from objc import YES, NO
from PIL import Image, ImageDraw
from pynput import keyboard
from PyObjCTools.AppHelper import callAfter

RATE = 16000
CHANNELS = 1
CHUNK = 1024
FORMAT = pyaudio.paInt16
HOTKEY = keyboard.Key.alt_r
PILL_WIDTH = 200
PILL_HEIGHT = 36
NUM_BARS = 32
BAR_WIDTH = 3
BAR_GAP = 1

model = None
recording = False
pasting = False
frames = []
audio_thread = None
p = pyaudio.PyAudio()
controller = keyboard.Controller()
app = None
overlay_panel = None
overlay_bars = []
overlay_spinner = None
overlay_animating = False
_anim_phase = 0.0


def make_icon():
    size = 22
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    margin = 3
    draw.ellipse([margin, margin, size - margin, size - margin], fill=(0, 0, 0, 255))
    path = tempfile.mktemp(suffix=".png")
    img.save(path)
    return path


def create_overlay():
    global overlay_panel, overlay_bars, overlay_spinner
    screen = NSScreen.mainScreen()
    screen_frame = screen.frame()
    x = (screen_frame.size.width - PILL_WIDTH) / 2
    y = 80  # near bottom of screen
    rect = NSMakeRect(x, y, PILL_WIDTH, PILL_HEIGHT)

    panel = NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
        rect,
        NSWindowStyleMaskBorderless | NSWindowStyleMaskNonactivatingPanel,
        NSBackingStoreBuffered,
        NO,
    )
    panel.setLevel_(25)  # NSStatusWindowLevel
    panel.setOpaque_(NO)
    panel.setBackgroundColor_(NSColor.clearColor())
    panel.setIgnoresMouseEvents_(YES)
    panel.setCollectionBehavior_(1 << 4)  # canJoinAllSpaces
    panel.setAppearance_(NSAppearance.appearanceNamed_("NSAppearanceNameDarkAqua"))

    content = NSView.alloc().initWithFrame_(NSMakeRect(0, 0, PILL_WIDTH, PILL_HEIGHT))
    content.setWantsLayer_(YES)
    layer = content.layer()
    layer.setBackgroundColor_(NSColor.blackColor().CGColor())
    layer.setCornerRadius_(PILL_HEIGHT / 2)

    # Create waveform bars
    overlay_bars = []
    total_w = NUM_BARS * BAR_WIDTH + (NUM_BARS - 1) * BAR_GAP
    start_x = (PILL_WIDTH - total_w) / 2
    for i in range(NUM_BARS):
        bar = NSView.alloc().initWithFrame_(
            NSMakeRect(start_x + i * (BAR_WIDTH + BAR_GAP), PILL_HEIGHT / 2 - 2, BAR_WIDTH, 4)
        )
        bar.setWantsLayer_(YES)
        bar.layer().setBackgroundColor_(NSColor.whiteColor().CGColor())
        bar.layer().setCornerRadius_(BAR_WIDTH / 2)
        content.addSubview_(bar)
        overlay_bars.append(bar)

    # Create spinner (hidden until transcribing)
    spinner_size = 24
    spinner = NSProgressIndicator.alloc().initWithFrame_(
        NSMakeRect((PILL_HEIGHT - spinner_size) / 2, (PILL_HEIGHT - spinner_size) / 2, spinner_size, spinner_size)
    )
    spinner.setStyle_(1)  # NSProgressIndicatorSpinningStyle
    spinner.setControlSize_(0)  # NSControlSizeRegular
    spinner.setDisplayedWhenStopped_(NO)
    content.addSubview_(spinner)
    overlay_spinner = spinner

    panel.setContentView_(content)
    overlay_panel = panel


def _update_bars():
    max_h = PILL_HEIGHT - 10
    min_h = 4
    center = (NUM_BARS - 1) / 2

    if not frames:
        return
    n_chunks = min(len(frames), 3)
    raw = b"".join(frames[-n_chunks:])
    n_samples = len(raw) // 2
    samples = struct.unpack(f"<{n_samples}h", raw)
    per_bar = max(1, n_samples // NUM_BARS)
    needed = per_bar * NUM_BARS
    if n_samples > needed:
        samples = samples[-needed:]
    for i, bar in enumerate(overlay_bars):
        start = i * per_bar
        seg = samples[start : start + per_bar]
        if seg:
            rms = math.sqrt(sum(s * s for s in seg) / len(seg))
            h_norm = min(rms / 4000, 1.0)
        else:
            h_norm = 0
        dist = abs(i - center) / center
        falloff = math.cos(dist * math.pi / 2)
        h_norm *= falloff
        h = min_h + h_norm * (max_h - min_h)
        frame = bar.frame()
        bar.setFrame_(NSMakeRect(frame.origin.x, (PILL_HEIGHT - h) / 2, BAR_WIDTH, h))


def _animate_loop():
    while overlay_animating:
        callAfter(_update_bars)
        time.sleep(0.08)


def _show_recording():
    global overlay_animating
    if not overlay_bars:
        create_overlay()
    overlay_animating = False  # stop any previous animation thread
    overlay_spinner.stopAnimation_(None)
    # Restore pill size
    screen = NSScreen.mainScreen()
    sf = screen.frame()
    x = (sf.size.width - PILL_WIDTH) / 2
    y = 80
    overlay_panel.setFrame_display_(NSMakeRect(x, y, PILL_WIDTH, PILL_HEIGHT), YES)
    overlay_panel.contentView().setFrame_(NSMakeRect(0, 0, PILL_WIDTH, PILL_HEIGHT))
    for bar in overlay_bars:
        bar.setHidden_(NO)
    overlay_animating = True
    overlay_panel.orderFront_(None)
    threading.Thread(target=_animate_loop, daemon=True).start()


def _show_transcribing():
    global overlay_animating
    if not overlay_bars:
        create_overlay()
    overlay_animating = False  # stop bar animation thread
    for bar in overlay_bars:
        bar.setHidden_(YES)
    # Shrink to circle
    screen = NSScreen.mainScreen()
    sf = screen.frame()
    x = (sf.size.width - PILL_HEIGHT) / 2
    y = 80
    overlay_panel.setFrame_display_(NSMakeRect(x, y, PILL_HEIGHT, PILL_HEIGHT), YES)
    overlay_panel.contentView().setFrame_(NSMakeRect(0, 0, PILL_HEIGHT, PILL_HEIGHT))
    overlay_spinner.startAnimation_(None)
    overlay_panel.orderFront_(None)


def _hide_overlay():
    global overlay_animating
    overlay_animating = False
    if overlay_spinner is not None:
        overlay_spinner.stopAnimation_(None)
    if overlay_panel is not None:
        overlay_panel.orderOut_(None)
        # Reset to pill size for next use
        screen = NSScreen.mainScreen()
        sf = screen.frame()
        x = (sf.size.width - PILL_WIDTH) / 2
        y = 80
        overlay_panel.setFrame_display_(NSMakeRect(x, y, PILL_WIDTH, PILL_HEIGHT), YES)
        overlay_panel.contentView().setFrame_(NSMakeRect(0, 0, PILL_WIDTH, PILL_HEIGHT))
        for bar in overlay_bars:
            bar.setHidden_(NO)


def show_overlay(mode="recording"):
    if mode == "recording":
        callAfter(_show_recording)
    else:
        callAfter(_show_transcribing)


def hide_overlay():
    callAfter(_hide_overlay)


def record_audio():
    global frames
    frames = []
    stream = p.open(
        format=FORMAT,
        channels=CHANNELS,
        rate=RATE,
        input=True,
        frames_per_buffer=CHUNK,
    )
    while recording:
        frames.append(stream.read(CHUNK))
    stream.stop_stream()
    stream.close()


def start_recording():
    global recording, audio_thread
    if recording:
        return
    recording = True
    if app:
        app.title = "Recording..."
    show_overlay("recording")
    audio_thread = threading.Thread(target=record_audio, daemon=True)
    audio_thread.start()


def stop_recording():
    global recording
    if not recording:
        return
    recording = False
    audio_thread.join()

    if not frames:
        if app:
            app.title = None
        hide_overlay()
        return

    if app:
        app.title = "Transcribing..."
    show_overlay("transcribing")

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as f:
        wf = wave.open(f.name, "wb")
        wf.setnchannels(CHANNELS)
        wf.setsampwidth(p.get_sample_size(FORMAT))
        wf.setframerate(RATE)
        wf.writeframes(b"".join(frames))
        wf.close()
        tmp_path = f.name

    audio = whisperx.load_audio(tmp_path)
    result = model.transcribe(audio, batch_size=16)
    text = " ".join(seg["text"].strip() for seg in result["segments"]).strip()
    print(text)
    pyperclip.copy(text)
    global pasting
    pasting = True
    time.sleep(0.1)
    subprocess.run(
        ["osascript", "-e", 'tell application "System Events" to keystroke "v" using command down'],
        timeout=5,
    )
    pasting = False
    if app:
        app.title = None
    hide_overlay()


def on_press(key):
    if key == HOTKEY and not pasting:
        start_recording()


def on_release(key):
    if key == HOTKEY and not pasting:
        stop_recording()


class WhispererApp(rumps.App):
    def __init__(self, icon_path):
        super().__init__("", icon=icon_path, template=True)

    @rumps.timer(1)
    def init_once(self, timer):
        timer.stop()
        threading.Thread(target=self._load_and_start, daemon=True).start()

    def _load_and_start(self):
        global model
        self.title = "Loading..."
        model = whisperx.load_model("small.en", "cpu", compute_type="int8")
        self.title = None
        callAfter(create_overlay)
        print("Ready! Hold Right Option to record, release to transcribe.")
        listener = keyboard.Listener(on_press=on_press, on_release=on_release)
        listener.start()


def main():
    global app
    icon_path = make_icon()
    app = WhispererApp(icon_path)
    app.run()


if __name__ == "__main__":
    main()
