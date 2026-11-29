# Windows Performance & Efficiency Daemon

A single-file, zero-dependency (Python standard library only) Windows power-management and workload-scheduling daemon built directly on native Win32, PDH, XInput, and Core Audio COM APIs via `ctypes`.

Rather than forcing static power plans, the daemon continuously monitors CPU, WDDM GPU (3D and Video Decode), AC/battery state, user input, and active audio sessions to dynamically balance responsiveness, acoustics/thermals, and battery discharge across Intel, AMD, NVIDIA, and ARM64 laptops.

<!-- Uncomment after uploading a screenshot to docs/
![Windows Performance & Efficiency Daemon Dashboard](docs/daemon_gui_preview.png)
-->

---

## Engineering Architecture

### 1. Universal Zero-Dependency Telemetry
All telemetry is sampled directly through Windows DLLs without third-party packages (`psutil`, `pywin32`, etc.):
* **Power Source & Battery:** `kernel32.GetSystemPowerStatus` (AC vs. DC rail and charge %)
* **System CPU Load:** `kernel32.GetSystemTimes` (idle/kernel/user delta calculation)
* **Universal WDDM GPU Utilization:** `pdh.dll` (`PdhGetFormattedCounterArrayW`) summing `\GPU Engine(*engtype_3D*)` and `\GPU Engine(*engtype_VideoDecode*)` across NVIDIA, AMD, Intel, and Qualcomm Adreno drivers
* **Multi-Input Idle Detection:** Combines Win32 keyboard/mouse idle (`user32.GetLastInputInfo`) with 4-slot controller polling (`xinput1_4` / `xinput1_3` / `xinput9_1_0`) with stick deadzones and trigger thresholds
* **Active Audio Protection:** Direct COM vtable calls into Windows Core Audio (`IMMDeviceEnumerator` $\rightarrow$ `IAudioSessionManager2` $\rightarrow$ `IAudioSessionControl2`) to identify PIDs actively outputting audio

### 2. AC/Battery-Aware 4-State Machine with Hysteresis
To prevent control-loop oscillation ("thrashing") during brief load spikes, transitions pass through state-specific dwell timers (`1.5s`–`3.0s`) and adaptive polling intervals (`0.5s` active AC to `3.0s` idle DC):

| State | Trigger Conditions | Control Strategy |
| :--- | :--- | :--- |
| **`IDLE (ECO)`** | Idle $\ge$ timeout, CPU $< 35\%$, 3D $< 15\%$, VDec $< 10\%$ | Best Power Efficiency overlay, capped max CPU state ($50\%$–$65\%$), boost off, high EPP ($80$–$90$), core parking, $60\%$ NVIDIA TDP clamp |
| **`ACTIVE (MEDIA)`** | Video Decode $\ge 10\%$ (hysteresis exit $7\%$) & low 3D | Efficiency/Balanced overlay, boost disabled, iGPU active for hardware decode, default GPU TDP |
| **`ACTIVE (GPU-HEAVY)`** | 3D GPU $\ge$ threshold (default $35\%$, hysteresis $-5\%$) | Performance/Balanced overlay, core unparking, adaptive 1 ms timer on AC, Perf-per-Watt ($82\%$ TDP) or max TDP on NVIDIA dGPU |
| **`ACTIVE (CPU-RESPONSIVE)`** | Active desktop/compute workload (load-gated) | Splits into **Light Desktop** ($< 12\%$ CPU, efficiency-biased) and **Active Burst** ($\ge 20\%$ CPU with $3.0\text{ s}$ hold timer) |

### 3. Layered Auto-Detected Hardware Control & Safety Guarantees
* **Windows Power Mode Overlays:** `powrprof.dll` (`PowerGetActualOverlayScheme` / `PowerSetActiveOverlayScheme`)
* **CPU & iGPU `powercfg` Controls:** Probes `SCHEME_CURRENT` via `powercfg /qh` (discovering hidden Modern Standby attributes such as Processor EPP, Boost Mode, Core Parking Min Cores, Intel Graphics Power Plan, and AMD PowerPlay)
* **NVIDIA dGPU TDP Scaling:** Auto-discovers `nvidia-smi.exe` (including DriverStore fallback), queries min/default/max power limits, and applies dynamic `-pl` caps with automatic fallback to read-only if locked by OEM firmware
* **Behavior-Based Background EcoQoS:** Applies `PROCESS_POWER_THROTTLING_EXECUTION_SPEED` via `SetProcessInformation` only to background processes exceeding $2.5\%$ system CPU, while walking the process tree to strictly exempt critical OS processes, the full foreground window hierarchy (parent chain, descendants, siblings, UWP children), and active audio processes
* **Adaptive System Timer:** Acquires `winmm.timeBeginPeriod(1)` only during high-responsiveness AC workloads and releases it immediately when idle or on battery
* **Guaranteed Cleanup & Dry-Run Mode:** Caches all original AC/DC baselines at startup and restores every setting idempotently on stop, GUI close, or Windows shutdown (`WM_QUERYENDSESSION`). Automatically defaults to **Dry-Run Mode** (logging intended actions without mutating hardware) when launched without Administrator privileges

---

## Requirements & Usage

* **OS:** Windows 10 / Windows 11 (x64 or ARM64)
* **Runtime:** Python 3.9+ (standard library only — `pip install` not required)
* **Permissions:** Standard user runs safely in **Dry-Run Mode**; **Run as Administrator** for live `powercfg`, NVIDIA `-pl`, and EcoQoS hardware control.

### Run Locally
```powershell
python perf_efficiency_daemon.py
```

### Optional CLI Flags
```powershell
# Launch minimized directly to the native Windows System Tray
python perf_efficiency_daemon.py --minimized

# Auto-start the daemon loop immediately upon launch
python perf_efficiency_daemon.py --autostart
```

---

## Planned Validation & Benchmarks

*(Populate with your measured before/after test results on your laptop hardware)*

| Workload Scenario | Baseline (Default Windows) | With Daemon Active | Delta |
| :--- | :---: | :---: | :---: |
| Idle on Battery (15 min avg. discharge, $\text{W}$) | *TBD* | *TBD* | *TBD* |
| 1080p Video Playback (CPU Package Power, $\text{W}$) | *TBD* | *TBD* | *TBD* |
| Sustained 3D Load — Perf-per-Watt ($82\%$ TDP) (GPU Temp $^\circ\text{C}$ / FPS) | *TBD* | *TBD* | *TBD* |