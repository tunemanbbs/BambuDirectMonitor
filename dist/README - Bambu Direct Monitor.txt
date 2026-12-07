Bambu Direct Monitor
====================

Run:
  Run Bambu Direct Monitor.bat

This app connects directly to your Bambu printer. It does not need an ESP32
BambuHelper device and does not open a helper web page.

Cloud mode is the default. Use:
  - Cloud sign in / pick printer

That signs into Bambu's website/API, fetches your printer list, and stores an
access token beside the exe. Your password is not stored.

LAN mode is still available if you ever enable printer LAN mode. It requires:
  - Printer IP address
  - Printer serial number
  - LAN access code

Settings are saved beside the exe:
  BambuDirectMonitor-config.json
The app keeps one backup, BambuDirectMonitor-config.json.bak, beside the config
and uses it to recover if the main config is missing or unusable. Both files
contain private settings.

The monitor stays always on top by default.
It also shows AMS humidity when the printer/cloud MQTT payload includes it:
raw percent as "AMS 42%" or the unit level as "AMS L3".
ETA shows both remaining duration and the calculated local finish clock time.
Total shows the locally stored cumulative print-hours counter.
If the app reconnects to a running print, it estimates and adds uncounted time
for that current job from progress and remaining time.
Use Settings > Appearance > Total print hours to set the starting value.
Use Settings > Connection > Auto-refresh connection to recover from stalled
updates. If its latest status request goes unanswered for at least 10 seconds,
the monitor reconnects after 60 seconds of silence in LAN mode or 5 minutes in
Cloud mode.
Use Settings > Dashboard to enable the read-only phone dashboard.
The default dashboard URL is http://<windows-pc-ip>:8765 and JSON is available
at /api/status.

Small display controls:
  - Resize it like a normal Windows window
  - Drag the title bar to move it
  - Double-click to open settings
  - Right-click for settings, layout editor, dashboard info, reconnect, light controls,
    always-on-top, exit
