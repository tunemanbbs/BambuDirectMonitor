# Bambu Direct Monitor

Small always-on-top Windows monitor for Bambu Lab printers.

The app connects directly to a Bambu printer through either Bambu Cloud or LAN
MQTT and renders a compact round gauge inspired by small ESP32 status displays.

## Features

- Bambu Cloud sign-in and printer picker
- Optional LAN mode with printer IP, serial number, and LAN access code
- Small resizable graphical gauge with square edge progress
- Built-in layout editor for lower display fields
- Editable starting value for the total print-hours counter
- Optional read-only phone dashboard and JSON status API
- Always-on-top mode
- Progress, state, file, ETA, layer, nozzle temp, bed temp, and AMS humidity
- Calculated local finish clock time under the ETA duration
- Persistent total print-hours counter
- Chamber light on/off commands when supported

## Download

Windows users can download the prebuilt portable app from the
[latest GitHub Release](https://github.com/tunemanbbs/BambuDirectMonitor/releases/latest).

Download the latest `BambuDirectMonitor-Windows-*.zip`, unzip it, and run:

```text
Run Bambu Direct Monitor.bat
```

The release build does not include any printer credentials or local config.
Windows may show a warning because the EXE is not code-signed.

## Run

Download or build the app, then run:

```text
dist\Run Bambu Direct Monitor.bat
```

The first run opens settings. For Cloud mode, use **Cloud sign in / pick
printer**. Your Bambu password is used for the login request and is not stored.
The resulting access token is saved locally in:

```text
BambuDirectMonitor-config.json
```

The app keeps one backup beside it, `BambuDirectMonitor-config.json.bak`, and
recovers from it when the main file is missing, unreadable, or lacks the printer
connection settings. Keep both files private because they contain credentials.

The app also stores its local total print-hours counter in that config file so
the counter survives closing or restarting the app. When the app reconnects to a
running job, it estimates the current job's elapsed time from progress and
remaining time, then adds any uncounted time for that job.

To seed the counter from a printer's existing lifetime print time, open the
**Appearance** tab in Settings and edit **Total print hours**.

To recover from stalled updates, turn on **Auto-refresh connection** on the
**Connection** tab. The monitor reconnects after 60 seconds without updates in
LAN mode or 5 minutes in Cloud mode if its latest status request has gone
unanswered for at least 10 seconds.

To view the monitor from a phone on the same network, enable the read-only phone
dashboard on the **Dashboard** tab in Settings and open:

```text
http://<windows-pc-ip>:8765
```

The JSON endpoint is:

```text
http://<windows-pc-ip>:8765/api/status
```

## Build

Requirements:

- Windows
- Python 3.11+ recommended
- PyInstaller
- paho-mqtt
- curl_cffi

Install dependencies:

```powershell
python -m pip install pyinstaller "paho-mqtt<3" curl_cffi
```

Build:

```powershell
.\build.ps1
```

The executable is written to:

```text
dist\BambuDirectMonitor.exe
```

## Privacy

Bambu Direct Monitor does not collect telemetry, analytics, or maintainer-run
usage data. See [PRIVACY.md](PRIVACY.md).

## Controls

- Resize it like a normal Windows window.
- Drag the title bar to move it.
- Double-click the gauge to open settings.
- Right-click for settings, layout editor, dashboard info, reconnect, light controls,
  always-on-top, and exit.

## Attribution

This project includes and adapts Bambu cloud/printer protocol code from
[Keralots/BambuHelper](https://github.com/Keralots/BambuHelper), which is MIT
licensed.
