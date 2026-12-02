# Windows Performance & Efficiency Daemon

A single-file Python desktop utility for managing power, thermals, and background CPU usage on Windows 10/11 laptops. It runs strictly on Python's standard library and native Win32 APIs (no `pip install`, no kernel drivers, and no vendor bloatware required).

I put this together because Windows laptops tend to waste a lot of power and heat in predictable ways: boosting the CPU to max clocks just to decode a YouTube video, letting background apps eat CPU cycles on battery, or letting the CPU starve a shared heatpipe during 3D loads. This script watches what the system is actually doing and adjusts standard Windows power controls accordingly, then puts everything back the way it found it when you stop or exit.

<!-- Uncomment after uploading a screenshot of the live GUI to docs/dashboard.png
![Windows Performance & Efficiency Daemon Dashboard](docs/dashboard.png)
-->

## What it does

Everything runs out of a single script (`perf_efficiency_daemon.py`) with a dark-mode Tkinter dashboard and a native Windows system tray icon.

### Telemetry (read-only)
- **Power state & battery %** via `GetSystemPowerStatus`
- **System CPU utilization** via `GetSystemTimes`
- **Universal GPU load (3D & Video Decode)** via Windows PDH (`\GPU Engine(...)`), compatible across Intel, AMD, NVIDIA, and Qualcomm WDDM drivers
- **User idle time** combining keyboard/mouse input (`GetLastInputInfo`) and XInput gamepads (all 4 slots, with stick/trigger deadzones)
- **Active audio detection** via Core Audio COM (`IAudioSessionManager2`) so background music or voice chat isn't throttled

### Power states
The daemon uses a 4-state machine with dwell-time hysteresis (so brief load spikes don't cause it to thrash) and separate AC/battery behavior:

- **`IDLE (ECO)`:** Engages after the configured idle timeout (default 120s) when CPU/GPU load is low. Drops max processor state, disables boost, switches to the Best Power Efficiency overlay, and slows its own polling rate.
- **`ACTIVE (MEDIA)`:** Engages when hardware video decode is active without heavy 3D load. Turns CPU boost off while letting the GPU media engine handle playback, cutting fan noise and temps during video streaming.
- **`ACTIVE (GPU-HEAVY)`:** Engages above the 3D threshold (default 35%). Keeps GPU power available, tunes CPU EPP/boost so the CPU doesn't choke shared-TDP thermal budgets, unparks cores, and enables the 1ms timer on AC.
- **`ACTIVE (CPU-RESPONSIVE)`:** Load-gated into two sub-modes: **Light** (stays calm and parked during casual desktop use) and **Burst** (ramps up EPP/boost when CPU load crosses 20%, with hysteresis before dropping back down).

### Hardware & OS controls
On startup, the script probes your hardware and caches your current AC and DC baselines before changing anything:

- **Windows Power Mode Overlays** (`powrprof.dll`)
- **CPU `powercfg` settings** (Max Processor State, EPP, Boost Mode, Core Parking Min Cores)
- **Background EcoQoS** (`PROCESS_POWER_THROTTLING`): Throttles background processes using more than 2.5% system-wide CPU. Automatically exempts critical Windows processes, the entire foreground window's process tree (parents, children, siblings), and anything actively playing audio, and immediately unthrottles apps the moment you alt-tab back to them.
- **Adaptive 1ms system timer** (`timeBeginPeriod(1)`): Only acquired on AC when needed; never held on battery.
- **GPU backends:** Supports `nvidia-smi -pl` TDP adjustments (if unlocked by VBIOS) and Intel/AMD `powercfg` graphics settings; gracefully falls back to OS overlays on locked GPUs or ARM64 laptops.

## Requirements

- Windows 10 or Windows 11 (x64 or ARM64)
- Python 3.9+ (with standard `tkinter` included, which is the default on the official Windows installer)
- Administrator privileges for live hardware control (runs safely in **Dry-Run Mode** by default as a standard user)

## Quick start

Clone the repo or grab `perf_efficiency_daemon.py`, then run:

```powershell
python perf_efficiency_daemon.py
```

- **Without Admin:** Starts in **Dry-Run Mode** so you can inspect detected hardware, watch telemetry, and see what actions it *would* take in the log without changing any system settings.
- **With Admin:** Unlocks live control. Run your terminal as Administrator and launch the same command.

Any checkboxes or thresholds you change in the UI are automatically saved to `daemon_config.json` next to the script.

### Command-line flags

| Flag | What it does |
| --- | --- |
| `--autostart` | Starts the daemon automatically once the initial ~2s hardware probe finishes |
| `--minimized` | Launches directly into the Windows System Tray (hidden from the taskbar) |
| `--dry-run` | Forces Dry-Run Mode on startup even when running as Administrator |

### System tray behavior

- Clicking **`X`** on the window hides the dashboard to the system tray while the daemon stays active in the background.
- **Left-click** the tray icon (or launch the script again) to bring the dashboard back up.
- **Right-click** the tray icon to pause/resume the daemon or **Quit & Restore Baselines**.
- Tray icon ring colors: **Green** = Live, **Amber** = Dry-Run, **Gray** = Stopped/Probing.

## Running silently on Windows startup

If you want it running passively in the background every time you log in (elevated, with no terminal window or UAC prompt), you can register a Scheduled Task from an **Administrator PowerShell** window:

```powershell
$script  = "C:\path\to\perf_efficiency_daemon.py"
$workDir = Split-Path $script
$pythonw = Join-Path (Split-Path (Get-Command python.exe).Source) "pythonw.exe"

$action    = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`" --autostart --minimized" -WorkingDirectory $workDir
$trigger   = New-ScheduledTaskTrigger -AtLogOn -User $env:USERNAME
$principal = New-ScheduledTaskPrincipal -UserId $env:USERNAME -LogonType Interactive -RunLevel Highest
$settings  = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit ([TimeSpan]::Zero) -MultipleInstances IgnoreNew

Register-ScheduledTask -TaskName "WindowsPerfEfficiencyDaemon" -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force
Start-ScheduledTask -TaskName "WindowsPerfEfficiencyDaemon"
```

To remove the startup task later:

```powershell
Unregister-ScheduledTask -TaskName "WindowsPerfEfficiencyDaemon" -Confirm:$false
```

## Safety & restoring defaults

This script only calls standard user-mode Windows APIs. It never writes CPU voltage offsets, MSR registers, fan curves, or BIOS/EC settings.

- Stopping the daemon, clicking **Quit**, or shutting down/signing out of Windows (`WM_ENDSESSION`) automatically restores your cached Power Mode Overlay, AC/DC `powercfg` values, NVIDIA TDP limit, timer resolution, and throttled EcoQoS processes.
- If the process is ever force-killed from Task Manager or loses power mid-run, the 1ms timer and EcoQoS states clear automatically on exit/reboot, and you can reset Windows power schemes anytime with:

```powershell
powercfg /restoredefaultschemes
```

## Limitations (what this isn't)

- **Not a replacement for ThrottleStop / UXTU / MSI Afterburner.** Because it avoids Ring-0 kernel drivers, it can't undervolt your CPU or directly override hardware PL1/PL2 registers.
- **Locked laptop GPUs.** Most consumer gaming laptops lock `nvidia-smi -pl` in the VBIOS. If yours is locked, the daemon detects the refusal once, marks the GPU read-only for the session, and continues handling everything else normally.
- **OEM firmware overrides.** Some vendor utilities (Armoury Crate, Vantage, etc.) manage power inside the Embedded Controller and may ignore parts of `powercfg`. Windows Power Mode Overlays and EcoQoS still work reliably on those machines.

## License

MIT. Feel free to fork, tweak the state thresholds, or adapt it for your own setup.
