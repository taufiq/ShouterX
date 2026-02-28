# ShouterX

Voice-to-text macOS menu bar app. Hold a hotkey to record, release to transcribe and paste.

## Requirements

- macOS
- Python 3.13+
- [uv](https://docs.astral.sh/uv/)
- PortAudio (`brew install portaudio`)

## Setup

```bash
git clone https://github.com/taufiq/ShouterX.git
cd ShouterX
uv sync
```

## Run

```bash
uv run python main.py
```

Hold **Right Option** to record. Release to transcribe and auto-paste into the active window.

## Permissions

macOS will prompt for:
- **Microphone** access
- **Accessibility** access (for keyboard listening and simulating paste)
