# Blink Monitor

A lightweight cross-platform tray / menu-bar app (Windows & macOS) that uses your webcam to monitor blink rate and encourage healthy screen breaks.

## Features

- **Blink rate monitoring:** Tracks blinks in real time using MediaPipe Face Mesh and displays a subtle corner toast reminder when your blink rate drops too low.
- **20-20-20 break reminders:** Dims every screen for a short countdown break after continuous screen time, with **Snooze** and **Skip** controls.
- **Adaptive eye threshold:** Automatically learns your open-eye baseline and ignores long eye closures.
- **Status indicator:** Tray / menu-bar icon (and macOS Dock icon) changes colour by status — green (OK), yellow (getting close), red (needs attention), or gray (idle / paused / measuring).
- **Today's stats & Camera view:** View daily screen time, blink rate trends, breaks, 7-day history, and live eye-tracking verification.
- **Privacy-first:** Camera frames are processed entirely in memory and never saved or transmitted. Only per-minute counts and break events are stored locally in `~/.blink_monitor/history.db`.

## Requirements

- **OS:** Windows 10/11 (64-bit x64) or macOS 14 Sonoma or newer
- **Python:** 3.10, 3.11, or 3.12 (Python 3.13+ is not supported by `mediapipe==0.10.21`)
- **Hardware:** Webcam

## Quick Start

1. Create and activate a Python 3.10–3.12 virtual environment, then install dependencies:

   **macOS:**
   ```bash
   python3.12 -m venv venv
   ./venv/bin/python -m pip install -r requirements.txt
   ./venv/bin/python blink_tracker.py
   ```

   **Windows (PowerShell):**
   ```powershell
   py -3.12 -m venv venv
   .\venv\Scripts\python.exe -m pip install -r requirements.txt
   .\venv\Scripts\python.exe blink_tracker.py
   ```

2. Use `--test` for a quick demo with short timers (nothing is saved):
   ```bash
   python blink_tracker.py --test
   ```

For detailed installation, permissions, auto-start at login, and troubleshooting instructions, see [SETUP.md](SETUP.md).
