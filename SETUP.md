# Blink Monitor – Setup Guide (macOS & Windows)

Blink Monitor is a small tray / menu-bar app that uses your webcam to:

- count your blinks and remind you when you blink too little (a small toast in the corner), and
- dim the screen for a short break after you've been at the screen too long (20-20-20 rule).

**Privacy:** camera frames are processed in memory and never saved or sent anywhere. Only per-minute
counts are stored, on your own computer (see [Where your data lives](#where-your-data-lives)).

---

## Contents

1. [Requirements](#requirements)
2. [Get the files](#get-the-files)
3. [macOS setup](#macos-setup)
4. [Windows setup](#windows-setup)
5. [Using the app](#using-the-app)
6. [Where your data lives](#where-your-data-lives)
7. [Troubleshooting](#troubleshooting)
8. [Updating and uninstalling](#updating-and-uninstalling)

---

## Requirements

| | macOS | Windows |
|---|---|---|
| **Operating system** | macOS **14 Sonoma or newer** (Apple Silicon or Intel) | Windows 10 or 11, **64-bit (x64)** |
| **Python** | **3.10, 3.11 or 3.12** | **3.10, 3.11 or 3.12** (64-bit) |
| **Hardware** | Webcam (built-in is fine) | Webcam (built-in is fine) |
| **Disk space** | about 2 GB (mostly Qt and MediaPipe) | about 2 GB |
| **Internet** | Only during install | Only during install |

> ⚠️ **Python 3.13 and newer will not work.** The face-tracking library (MediaPipe 0.10.21) and
> NumPy 1.26 only support Python up to 3.12. Python 3.12 is recommended. You can install it
> alongside any newer Python you already have.

---

## Get the files

Unzip **`BlinkMonitor.zip`**. It contains one folder:

```
BlinkMonitor/
├── blink_tracker.py     the app
├── requirements.txt     the Python packages it needs
└── SETUP.md             this guide
```

Move the `BlinkMonitor` folder to one of these locations:

- macOS: your home folder, so the path is `~/BlinkMonitor`. In Finder, press ⌘⇧H to open your home folder.
- Windows: `C:\`, so the path is `C:\BlinkMonitor`. Keep the path short, because some Qt files
  have very long names and deep folders can hit Windows' 260-character path limit during install.

**Do not copy the `venv` folder** from someone else's computer. It only works on the machine
where it was created. You'll create your own below.

---

## macOS setup

### Step 1: Check your macOS version

Open the  Apple menu, choose **About This Mac**, and confirm the version is **14 (Sonoma) or newer**.
Or run this in Terminal:

```bash
sw_vers -productVersion
```

### Step 2: Install Python 3.12

Choose **one** of these options:

- **Option A: Homebrew** (if you already use [Homebrew](https://brew.sh)):

  ```bash
  brew install python@3.12
  ```

- **Option B: python.org installer** (easiest if you don't use Homebrew):
  download the **macOS 64-bit universal2 installer** for
  [Python 3.12.10](https://www.python.org/downloads/release/python-31210/) and run it.

Then **open a new Terminal window** and check that it worked:

```bash
python3.12 --version
# Python 3.12.x
```

### Step 3: Create the virtual environment and install the packages

Open **Terminal** (press ⌘ Space and type "Terminal"), then run:

```bash
cd ~/BlinkMonitor                 # the folder that holds blink_tracker.py
python3.12 -m venv venv
./venv/bin/python -m pip install --upgrade pip
./venv/bin/python -m pip install -r requirements.txt
```

The install downloads about 1 GB and takes a few minutes.

### Step 4: Run it

```bash
./venv/bin/python blink_tracker.py
```

You'll see a "Blink Monitor is running" toast, an eye icon in the **menu bar**, and an eye icon
in the **Dock**.

### Step 5: Allow camera access

The first time it runs, macOS asks **"Terminal would like to access the camera"**. Click **Allow**.
The app retries the camera every few seconds, so it starts working right after you allow it.

If you clicked **Don't Allow**, or you see a **"Camera problem"** toast:

1. Open **System Settings → Privacy & Security → Camera**.
2. Turn on **Terminal**, or whichever app you ran the command from, such as iTerm or Visual Studio Code.
3. **Quit that app completely** (⌘Q), reopen it, and run Step 4 again.

### Step 6: Check that blinks are detected

Click the menu-bar icon (or right-click the Dock icon) and choose **Camera view…**. Green outlines
should appear around your eyes and turn red when you blink, and **Blinks counted** should go up.

> **Note:** the app runs inside Terminal, so closing that Terminal window (or pressing Ctrl+C)
> quits it. To keep it running without Terminal, set up
> [start at login](#optional-start-automatically-at-login-macos).

### Optional: Start automatically at login (macOS)

This installs a LaunchAgent that starts Blink Monitor every time you log in, without Terminal.
First quit any copy that is already running (menu-bar icon → **Quit Blink Monitor**). Then run this
**from inside the BlinkMonitor folder**:

```bash
cd ~/BlinkMonitor
mkdir -p ~/Library/LaunchAgents
cat > ~/Library/LaunchAgents/com.blinkmonitor.plist <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>             <string>com.blinkmonitor</string>
  <key>ProgramArguments</key>
  <array>
    <string>$PWD/venv/bin/python</string>
    <string>$PWD/blink_tracker.py</string>
  </array>
  <key>WorkingDirectory</key>  <string>$PWD</string>
  <key>RunAtLoad</key>         <true/>
  <key>ProcessType</key>       <string>Interactive</string>
  <key>StandardOutPath</key>   <string>/tmp/blink_monitor.log</string>
  <key>StandardErrorPath</key> <string>/tmp/blink_monitor.log</string>
</dict>
</plist>
EOF
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.blinkmonitor.plist
```

The app starts right away. You may see these prompts:

- macOS may show a **"Background Items Added"** notification. This is expected.
- Because the app is no longer started from Terminal, macOS asks again for camera access, this
  time for **"Python"**. Click **Allow**.

Useful commands:

```bash
# Start it again after choosing "Quit" from the menu
launchctl kickstart gui/$(id -u)/com.blinkmonitor

# See its log if something goes wrong
cat /tmp/blink_monitor.log

# Turn off start-at-login
launchctl bootout gui/$(id -u)/com.blinkmonitor
rm ~/Library/LaunchAgents/com.blinkmonitor.plist
```

> If you move the BlinkMonitor folder, run the "turn off" commands above, then set it up again
> from the new location. The LaunchAgent stores the full path.

---

## Windows setup

All commands below are for **PowerShell**. They also work in Command Prompt.

### Step 1: Install Python 3.12 (64-bit)

Choose **one** of these options:

- **Option A: python.org installer:** download the **Windows installer (64-bit)** for
  [Python 3.12.10](https://www.python.org/downloads/release/python-31210/) and run it.
  On the first screen, tick **"Add python.exe to PATH"**, then click **Install Now**.

- **Option B: winget:** open PowerShell and run:

  ```powershell
  winget install -e --id Python.Python.3.12
  ```

Then **open a new PowerShell window** and check that it worked:

```powershell
py -3.12 --version
# Python 3.12.x
```

> We use the `py` launcher (installed with Python) instead of `python`. On Windows, `python` may
> open the Microsoft Store or point to a different Python version.

### Step 2: Create the virtual environment and install the packages

Open PowerShell. One way: open the `C:\BlinkMonitor` folder in File Explorer, click the address
bar, type `powershell`, and press Enter. Then run:

```powershell
cd C:\BlinkMonitor                # the folder that holds blink_tracker.py
py -3.12 -m venv venv
.\venv\Scripts\python.exe -m pip install --upgrade pip
.\venv\Scripts\python.exe -m pip install -r requirements.txt
```

The install downloads about 1 GB and takes a few minutes.

### Step 3: Run it

Choose one of these:

```powershell
# With a console window (shows log messages; closing the console quits the app)
.\venv\Scripts\python.exe blink_tracker.py

# Without a console window (normal everyday use)
.\venv\Scripts\pythonw.exe blink_tracker.py
```

You'll see a "Blink Monitor is running" toast and an eye icon in the **system tray** (bottom-right).

### Step 4: Allow camera access

If you see a **"Camera problem"** toast:

1. Open **Settings → Privacy & security → Camera**.
2. Turn on **Camera access**.
3. Turn on **Let apps access your camera**.
4. Turn on **Let desktop apps access your camera**. This one is required, because Blink Monitor
   is a desktop app.

The app retries the camera every few seconds, so you don't need to restart it.

### Step 5: Find the tray icon

Windows often hides new tray icons. If you don't see the eye icon, click the **^** arrow next to
the clock. To keep the icon visible:

- **Windows 11:** go to **Settings → Personalization → Taskbar → Other system tray icons** and
  turn on **Python**.
- **Windows 10:** drag the icon from the **^** area onto the taskbar.

Right-click the icon for the menu, or double-click it to open today's stats.

### Step 6: Check that blinks are detected

Right-click the tray icon and choose **Camera view…**. Green outlines should appear around your
eyes and turn red when you blink, and **Blinks counted** should go up.

### Optional: Start automatically at login (Windows)

First quit any copy that is already running (tray icon → **Quit Blink Monitor**). Then run this in
PowerShell **from inside the BlinkMonitor folder**:

```powershell
cd C:\BlinkMonitor
$dir = (Get-Location).Path
$lnk = Join-Path ([Environment]::GetFolderPath('Startup')) 'Blink Monitor.lnk'
$s = (New-Object -ComObject WScript.Shell).CreateShortcut($lnk)
$s.TargetPath       = "$dir\venv\Scripts\pythonw.exe"
$s.Arguments        = "`"$dir\blink_tracker.py`""
$s.WorkingDirectory = $dir
$s.Save()
```

This creates a shortcut in your Startup folder, so Blink Monitor starts (without a console window)
every time you sign in. Double-click the shortcut to start it now.

- **Desktop shortcut too:** run the same commands with `'Startup'` replaced by `'Desktop'`.
- **Turn off start-at-login:** press **Win + R**, type `shell:startup`, press Enter, and delete
  **Blink Monitor**.

---

## Using the app

### Icon colours (menu bar, tray and macOS Dock)

| Colour | Meaning |
|---|---|
| 🟢 Green | All good |
| 🟡 Yellow | Getting close to a limit (low-ish blink rate, or nearing break time) |
| 🔴 Red | Needs attention (blink rate too low, or break is due) |
| ⚪ Gray | Paused, no face detected, or still measuring (it needs about 3 minutes of data at first) |

### Menu

- **Take a break now**: starts the break screen immediately.
- **Pause monitoring**: turns the camera off until you resume.
- **Snooze alerts**: silences warnings for 15 minutes to 2 hours.
- **Today's stats…**: shows screen time, blink rate through the day, breaks, and the last 7 days.
- **Camera view…**: shows live eye tracking, so you can check that detection works.
- **Settings…**: changes the thresholds and timers.
- **Show Dock icon** (macOS only): shows or hides the Dock icon.

### Default behaviour (all changeable in Settings)

| Setting | Default |
|---|---|
| Warn if you blink less than | 8 times per minute (measured over 3 minutes) |
| Break reminder after | 20 minutes of continuous screen time |
| Break length | 20 seconds |
| Time away that counts as a break | 30 seconds |
| Snooze length | 5 minutes |

### Command-line options

| Command | What it does |
|---|---|
| `blink_tracker.py --test` | Quick demo with short timers: a blink warning within about 30 s, and a break after 1 minute. Nothing is saved. |
| `blink_tracker.py --dock` | **macOS:** turns the Dock icon back on if you hid it and can't reach the menu-bar icon. |

For example, run `./venv/bin/python blink_tracker.py --test` on macOS, or
`.\venv\Scripts\python.exe blink_tracker.py --test` on Windows.

> **MacBooks with a notch:** if the menu bar is full, the menu-bar icon can hide behind the notch.
> That's why the Dock icon is on by default. Click it for stats, or right-click it for the full menu.

---

## Where your data lives

| | macOS | Windows |
|---|---|---|
| Settings | `~/.blink_monitor/settings.json` | `C:\Users\<you>\.blink_monitor\settings.json` |
| History | `~/.blink_monitor/history.db` | `C:\Users\<you>\.blink_monitor\history.db` |

- History contains only per-minute blink counts and break events, and it is kept for 90 days.
- No camera images are ever written to disk.
- Delete the `.blink_monitor` folder to reset everything.

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `No matching distribution found for mediapipe==0.10.21` | Your venv uses the wrong Python. Check with `./venv/bin/python --version` (macOS) or `.\venv\Scripts\python.exe --version` (Windows). It must be 3.10–3.12, and on Windows it must be 64-bit x64 (not 32-bit or ARM64). Delete the `venv` folder and repeat the setup with Python 3.12. |
| `No matching distribution found for PySide6==6.12.1` (macOS) | Your macOS is older than 14 Sonoma. Update macOS. |
| Windows: `ImportError: DLL load failed` when starting | Install the [Microsoft Visual C++ Redistributable (x64)](https://aka.ms/vs/17/release/vc_redist.x64.exe), then try again. |
| Windows: install fails with a "path too long" or "No such file or directory" error | Move the folder to a short path such as `C:\BlinkMonitor`, delete `venv`, and repeat Step 2. |
| `python3.12: command not found` (macOS) or `py` is not recognized (Windows) | Python isn't installed, or the terminal was open before you installed it. Open a new terminal window. If that doesn't help, reinstall Python (Step 1 or 2). |
| **"Camera problem: Could not open the webcam"** toast | 1) Allow camera access (macOS Step 5 / Windows Step 4). 2) Close other apps that may be holding the camera. 3) If you have more than one camera (external webcam, iPhone Continuity Camera), open **Settings** and try **Camera index** 1, 2, and so on. |
| Can't find the icon | **macOS:** use the Dock icon. If you hid it, run with `--dock`. **Windows:** click the **^** arrow next to the clock (see Windows Step 5). |
| Blinks are missed | Open **Camera view**. Make sure your face is well lit and fully in frame. In **Settings**, *raise* "Eye-closed level" (e.g. 0.75 → 0.80). |
| Blinks are counted when you don't blink | In **Settings**, *lower* "Eye-closed level" (e.g. 0.75 → 0.70). |
| The app quits when I close Terminal (macOS) | This is expected when it's started from Terminal. Set up [start at login](#optional-start-automatically-at-login-macos) instead. |
| Nothing happens with `pythonw.exe` (Windows) | Run it with `python.exe` instead to see the error message in the console. |

---

## Updating and uninstalling

### Update

1. Quit Blink Monitor.
2. Replace `blink_tracker.py` (and `requirements.txt`) with the new versions.
3. If `requirements.txt` changed, rerun the install command:
   - macOS: `./venv/bin/python -m pip install -r requirements.txt`
   - Windows: `.\venv\Scripts\python.exe -m pip install -r requirements.txt`
4. Start the app again.

Your settings and history are kept.

### Uninstall

1. Quit Blink Monitor from its menu.
2. Turn off start-at-login if you set it up:
   [macOS](#optional-start-automatically-at-login-macos) /
   [Windows](#optional-start-automatically-at-login-windows).
3. Delete the BlinkMonitor folder (this also removes the `venv`).
4. Optionally, delete your data:
   - macOS: `rm -rf ~/.blink_monitor`
   - Windows: `Remove-Item -Recurse "$HOME\.blink_monitor"`
