"""
Windows Performance & Efficiency Daemon
=======================================
A single-file, zero-dependency (Python standard library only) desktop daemon
for Windows laptops across Intel, AMD, and Snapdragon/ARM64 CPUs with
integrated-only or hybrid dGPU setups (NVIDIA GeForce, AMD Radeon, Intel Arc).

Features:
  1. Universal Telemetry:
     - Power Source & Battery % via Win32 GetSystemPowerStatus
     - System-wide CPU Utilization via Win32 GetSystemTimes
     - Universal WDDM GPU 3D & VideoDecode % via PDH PdhGetFormattedCounterArrayW
     - Keyboard/Mouse (GetLastInputInfo) + XInput (4 slots) Idle Detection
     - Active Audio PID detection via Core Audio COM (IAudioSessionManager2)
  2. Layered Auto-Detected Hardware Control:
     - Windows Power Mode Overlays (powrprof.dll)
     - Standard CPU powercfg Controls (Max State, EPP, Boost, Core Parking via /qh)
     - Adaptive 1ms System Timer (winmm.timeBeginPeriod / timeEndPeriod)
     - Behavior-Based Background EcoQoS (PROCESS_POWER_THROTTLING)
     - GPU Backends: NVIDIA (nvidia-smi -pl), Intel Graphics, AMD PowerPlay, ARM64/Other
  3. AC/Battery-Aware 4-State Machine with Hysteresis, Load-Gating & Adaptive Polling
  4. DPI-Aware, Thread-Safe Tkinter GUI with Native Windows System Tray Icon,
     Persistent Preferences, Single-Instance Guard, Auto-Start (`--autostart`),
     and Minimized-to-Tray Launch (`--minimized`)
"""

from __future__ import annotations

import argparse
import atexit
import ctypes
from ctypes import wintypes
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
import glob
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox, scrolledtext, ttk
from typing import Any, Dict, List, Optional, Set, Tuple
import uuid

# Guard Windows-only modules cleanly
IS_WINDOWS = sys.platform == "win32"
if IS_WINDOWS:
    import winreg
else:
    winreg = None  # type: ignore

APP_TITLE = "Windows Performance & Efficiency Daemon"
SINGLE_INSTANCE_MUTEX_NAME = "Local\\WindowsPerfEfficiencyDaemon_SingleInstance_v1"
CONFIG_FILENAME = "daemon_config.json"
TRAY_HOST_CLASS = "WindowsPerfEfficiencyDaemon_TrayHostClass_v1"
TRAY_HOST_TITLE = "WindowsPerfEfficiencyDaemon_TrayHost_v1"


# =============================================================================
# 1. WIN32 CONSTANTS, STRUCTURES & 64-BIT SAFE CTYPES BINDINGS
# =============================================================================

CREATE_NO_WINDOW = 0x08000000
ERROR_ALREADY_EXISTS = 183
ERROR_CLASS_ALREADY_EXISTS = 1410
SW_RESTORE = 9

# Native System Tray / Window Message Constants
WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_QUERYENDSESSION = 0x0011
WM_ENDSESSION = 0x0016
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_APP = 0x8000
WM_TRAYICON = WM_APP + 1
WM_RESTORE_APP = WM_APP + 2
WM_TRAY_UPDATE = WM_APP + 3

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004
NIF_INFO = 0x00000010
NIIF_INFO = 0x00000001
NIIF_NOSOUND = 0x00000010

MF_STRING = 0x00000000
MF_GRAYED = 0x00000001
MF_DISABLED = 0x00000002
MF_SEPARATOR = 0x00000800
TPM_RIGHTBUTTON = 0x0002
TPM_BOTTOMALIGN = 0x0020
TPM_NONOTIFY = 0x0080
TPM_RETURNCMD = 0x0100
IDI_APPLICATION = 32512

# 64-bit safe Win32 message parameter aliases
LRESULT = ctypes.c_ssize_t
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, WPARAM, LPARAM)

# Power Mode Overlay GUIDs (Windows 10/11 powrprof.dll)
OVERLAY_BEST_EFFICIENCY = "961cc777-2547-4f9d-8174-7d86181b8a7a"
OVERLAY_BALANCED = "00000000-0000-0000-0000-000000000000"
OVERLAY_BEST_PERFORMANCE = "ded574b5-45a0-4f42-8737-46345c09c238"

OVERLAY_NAMES = {
    OVERLAY_BEST_EFFICIENCY: "Best Power Efficiency",
    OVERLAY_BALANCED: "Balanced",
    OVERLAY_BEST_PERFORMANCE: "Best Performance",
}

# Standard PowerCfg Subgroups & Settings
SUB_PROCESSOR = "54533251-82be-4824-96c1-47b60b740d00"
GUID_PROCTHROTTLEMAX = "bc5038f7-23e0-4960-96da-33abaf5935ec"  # Max Processor State (%)
GUID_PERFEPP = "36687f9e-e3a5-4dbf-b1dc-15eb381c50ef"          # Energy Performance Preference (0-100)
GUID_PERFBOOSTMODE = "be337238-0d82-4146-a960-4f3749d470c7"    # Processor Performance Boost Mode
GUID_CPMINCORES = "0cc5b647-c1df-4637-891a-dec35c318583"       # Core Parking Min Cores (%)

# Vendor GPU PowerCfg Subgroups & Settings
SUB_INTEL_GFX = "44f3beca-a7c0-460e-9df2-bb8b99e0cba6"
GUID_INTEL_GFX_PLAN = "3619c3f2-afb2-4afc-b0e9-e7fef372de36"

SUB_AMD_POWERPLAY = "e276e160-7cb0-43c6-b20b-73f5dce39954"
GUID_AMD_POWERPLAY = "a1662ab2-9d34-4e53-ba8b-2639b9e20857"

# PDH Constants
PDH_FMT_DOUBLE = 0x00000200
PDH_MORE_DATA = 0x800007D2
PDH_CSTATUS_VALID_DATA = 0x00000000
PDH_CSTATUS_NEW_DATA = 0x00000001

# XInput Constants
XINPUT_STICK_DEADZONE = 8500
XINPUT_TRIGGER_THRESHOLD = 30
ERROR_SUCCESS = 0

# COM / Core Audio Constants
COINIT_MULTITHREADED = 0x0
CLSCTX_ALL = 0x17
E_RENDER = 0
DEVICE_STATE_ACTIVE = 0x00000001
AUDIO_SESSION_STATE_ACTIVE = 1
S_OK = 0
S_FALSE = 1
RPC_E_CHANGED_MODE = 0x80010106

CLSID_MMDeviceEnumerator = "BCDE0395-E52F-467C-8E3D-C4579291692E"
IID_IMMDeviceEnumerator = "A95664D2-9614-4F35-A746-DE8DB63617E6"
IID_IAudioSessionManager2 = "77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F"
IID_IAudioSessionControl2 = "BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D"

# Process & EcoQoS Constants
TH32CS_SNAPPROCESS = 0x00000002
PROCESS_SET_INFORMATION = 0x0200
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
PROCESS_POWER_THROTTLING_INFO_CLASS = 4
PROCESS_POWER_THROTTLING_CURRENT_VERSION = 1
PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value
MAX_PATH = 260

# Critical OS processes that must NEVER be throttled by EcoQoS
CRITICAL_EXEMPT_EXES: Set[str] = {
    "system",
    "system idle process",
    "registry",
    "memory compression",
    "secure system",
    "ntoskrnl.exe",
    "smss.exe",
    "csrss.exe",
    "wininit.exe",
    "services.exe",
    "lsass.exe",
    "winlogon.exe",
    "svchost.exe",
    "dwm.exe",
    "fontdrvhost.exe",
    "audiodg.exe",
    "explorer.exe",
    "sihost.exe",
    "taskhostw.exe",
    "ctfmon.exe",
    "conhost.exe",
    "runtimebroker.exe",
    "shellexperiencehost.exe",
    "startmenuexperiencehost.exe",
    "searchhost.exe",
    "textinputhost.exe",
    "wudfhost.exe",
    "msmpeng.exe",
    "securityhealthservice.exe",
    "spoolsv.exe",
    "wlanext.exe",
    "dashost.exe",
    "dllhost.exe",
    "applicationframehost.exe",
    "nvdisplay.container.exe",
    "amdrsserv.exe",
    "igfxem.exe",
    "igfxtray.exe",
    "oneapp.igcc.winservice.exe",
}

# Root shell/service processes where ancestor walks stop to avoid exempting the whole desktop
TREE_WALK_STOP_EXES: Set[str] = {
    "explorer.exe",
    "services.exe",
    "wininit.exe",
    "svchost.exe",
    "smss.exe",
    "csrss.exe",
    "winlogon.exe",
    "system",
}


class GUID(ctypes.Structure):
    """Windows GUID structure compatible with powrprof and COM APIs."""
    _fields_ = [
        ("Data1", wintypes.DWORD),
        ("Data2", wintypes.WORD),
        ("Data3", wintypes.WORD),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_str(cls, guid_str: str) -> "GUID":
        u = uuid.UUID(guid_str)
        g = cls()
        g.Data1 = u.time_low
        g.Data2 = u.time_mid
        g.Data3 = u.time_hi_version
        for i, b in enumerate(u.bytes[8:]):
            g.Data4[i] = b
        return g

    def to_str(self) -> str:
        return str(uuid.UUID(bytes_le=bytes(self))).lower()


class SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", wintypes.BYTE),
        ("BatteryFlag", wintypes.BYTE),
        ("BatteryLifePercent", wintypes.BYTE),
        ("SystemStatusFlag", wintypes.BYTE),
        ("BatteryLifeTime", wintypes.DWORD),
        ("BatteryFullLifeTime", wintypes.DWORD),
    ]


class FILETIME(ctypes.Structure):
    _fields_ = [
        ("dwLowDateTime", wintypes.DWORD),
        ("dwHighDateTime", wintypes.DWORD),
    ]

    def to_int(self) -> int:
        return (self.dwHighDateTime << 32) | self.dwLowDateTime


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("dwTime", wintypes.DWORD),
    ]


class XINPUT_GAMEPAD(ctypes.Structure):
    _fields_ = [
        ("wButtons", wintypes.WORD),
        ("bLeftTrigger", wintypes.BYTE),
        ("bRightTrigger", wintypes.BYTE),
        ("sThumbLX", ctypes.c_short),
        ("sThumbLY", ctypes.c_short),
        ("sThumbRX", ctypes.c_short),
        ("sThumbRY", ctypes.c_short),
    ]


class XINPUT_STATE(ctypes.Structure):
    _fields_ = [
        ("dwPacketNumber", wintypes.DWORD),
        ("Gamepad", XINPUT_GAMEPAD),
    ]


class PDH_FMT_COUNTERVALUE_UNION(ctypes.Union):
    _fields_ = [
        ("longValue", ctypes.c_long),
        ("doubleValue", ctypes.c_double),
        ("largeValue", ctypes.c_longlong),
        ("AnsiStringValue", ctypes.c_char_p),
        ("WideStringValue", ctypes.c_wchar_p),
    ]


class PDH_FMT_COUNTERVALUE(ctypes.Structure):
    _fields_ = [
        ("CStatus", wintypes.DWORD),
        ("value", PDH_FMT_COUNTERVALUE_UNION),
    ]


class PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
    _fields_ = [
        ("szName", wintypes.LPWSTR),
        ("FmtValue", PDH_FMT_COUNTERVALUE),
    ]


class PROCESSENTRY32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", wintypes.DWORD),
        ("cntUsage", wintypes.DWORD),
        ("th32ProcessID", wintypes.DWORD),
        ("th32DefaultHeapID", ctypes.c_size_t),
        ("th32ModuleID", wintypes.DWORD),
        ("cntThreads", wintypes.DWORD),
        ("th32ParentProcessID", wintypes.DWORD),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", wintypes.DWORD),
        ("szExeFile", wintypes.WCHAR * MAX_PATH),
    ]


class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
    _fields_ = [
        ("Version", wintypes.ULONG),
        ("ControlMask", wintypes.ULONG),
        ("StateMask", wintypes.ULONG),
    ]


class ICONINFO(ctypes.Structure):
    _fields_ = [
        ("fIcon", wintypes.BOOL),
        ("xHotspot", wintypes.DWORD),
        ("yHotspot", wintypes.DWORD),
        ("hbmMask", wintypes.HBITMAP),
        ("hbmColor", wintypes.HBITMAP),
    ]


class WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT),
        ("style", wintypes.UINT),
        ("lpfnWndProc", WNDPROC),
        ("cbClsExtra", ctypes.c_int),
        ("cbWndExtra", ctypes.c_int),
        ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON),
        ("hCursor", wintypes.HICON),  # Win32 HCURSOR is an alias of HICON/HANDLE (omitted from ctypes.wintypes)
        ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR),
        ("lpszClassName", wintypes.LPCWSTR),
        ("hIconSm", wintypes.HICON),
    ]


class NOTIFYICONDATAW(ctypes.Structure):
    """Full Windows Vista/10/11 NOTIFYICONDATAW structure for Shell_NotifyIconW."""
    _fields_ = [
        ("cbSize", wintypes.DWORD),
        ("hWnd", wintypes.HWND),
        ("uID", wintypes.UINT),
        ("uFlags", wintypes.UINT),
        ("uCallbackMessage", wintypes.UINT),
        ("hIcon", wintypes.HICON),
        ("szTip", wintypes.WCHAR * 128),
        ("dwState", wintypes.DWORD),
        ("dwStateMask", wintypes.DWORD),
        ("szInfo", wintypes.WCHAR * 256),
        ("uTimeoutOrVersion", wintypes.UINT),
        ("szInfoTitle", wintypes.WCHAR * 64),
        ("dwInfoFlags", wintypes.DWORD),
        ("guidItem", GUID),
        ("hBalloonIcon", wintypes.HICON),
    ]


class Win32API:
    """Centralized, 64-bit safe Win32 / PDH / COM / powrprof / XInput bindings."""

    def __init__(self) -> None:
        self.kernel32 = None
        self.user32 = None
        self.gdi32 = None
        self.shell32 = None
        self.winmm = None
        self.powrprof = None
        self.pdh = None
        self.ole32 = None
        self.xinput = None
        self.xinput_dll_name: Optional[str] = None
        self.has_overlay_api = False

        if not IS_WINDOWS:
            return

        # --- kernel32.dll ---
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        self.kernel32.GetModuleHandleW.restype = wintypes.HMODULE

        self.kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        self.kernel32.CreateMutexW.restype = ctypes.c_void_p

        self.kernel32.GetSystemPowerStatus.argtypes = [ctypes.POINTER(SYSTEM_POWER_STATUS)]
        self.kernel32.GetSystemPowerStatus.restype = wintypes.BOOL

        self.kernel32.GetSystemTimes.argtypes = [
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
        ]
        self.kernel32.GetSystemTimes.restype = wintypes.BOOL

        self.kernel32.GetTickCount.argtypes = []
        self.kernel32.GetTickCount.restype = wintypes.DWORD

        self.kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        self.kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p

        self.kernel32.Process32FirstW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
        self.kernel32.Process32FirstW.restype = wintypes.BOOL

        self.kernel32.Process32NextW.argtypes = [ctypes.c_void_p, ctypes.POINTER(PROCESSENTRY32W)]
        self.kernel32.Process32NextW.restype = wintypes.BOOL

        self.kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        self.kernel32.OpenProcess.restype = ctypes.c_void_p

        self.kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
        self.kernel32.CloseHandle.restype = wintypes.BOOL

        self.kernel32.GetProcessTimes.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
            ctypes.POINTER(FILETIME),
        ]
        self.kernel32.GetProcessTimes.restype = wintypes.BOOL

        self.kernel32.SetProcessInformation.argtypes = [
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        self.kernel32.SetProcessInformation.restype = wintypes.BOOL

        # --- user32.dll ---
        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        self.user32.FindWindowW.restype = wintypes.HWND

        self.user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        self.user32.ShowWindow.restype = wintypes.BOOL

        self.user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        self.user32.SetForegroundWindow.restype = wintypes.BOOL

        self.user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        self.user32.RegisterClassExW.restype = wintypes.ATOM

        self.user32.UnregisterClassW.argtypes = [wintypes.LPCWSTR, wintypes.HINSTANCE]
        self.user32.UnregisterClassW.restype = wintypes.BOOL

        self.user32.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            ctypes.c_void_p,
        ]
        self.user32.CreateWindowExW.restype = wintypes.HWND

        self.user32.DestroyWindow.argtypes = [wintypes.HWND]
        self.user32.DestroyWindow.restype = wintypes.BOOL

        self.user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        self.user32.DefWindowProcW.restype = LRESULT

        self.user32.GetMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
        ]
        self.user32.GetMessageW.restype = ctypes.c_int

        self.user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        self.user32.TranslateMessage.restype = wintypes.BOOL

        self.user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        self.user32.DispatchMessageW.restype = LRESULT

        self.user32.PostQuitMessage.argtypes = [ctypes.c_int]
        self.user32.PostQuitMessage.restype = None

        self.user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, WPARAM, LPARAM]
        self.user32.PostMessageW.restype = wintypes.BOOL

        self.user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        self.user32.RegisterWindowMessageW.restype = wintypes.UINT

        self.user32.CreatePopupMenu.argtypes = []
        self.user32.CreatePopupMenu.restype = wintypes.HMENU

        self.user32.AppendMenuW.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_size_t,
            wintypes.LPCWSTR,
        ]
        self.user32.AppendMenuW.restype = wintypes.BOOL

        self.user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
        self.user32.SetMenuDefaultItem.restype = wintypes.BOOL

        self.user32.TrackPopupMenu.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            ctypes.c_void_p,
        ]
        self.user32.TrackPopupMenu.restype = ctypes.c_int

        self.user32.DestroyMenu.argtypes = [wintypes.HMENU]
        self.user32.DestroyMenu.restype = wintypes.BOOL

        self.user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        self.user32.GetCursorPos.restype = wintypes.BOOL

        self.user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
        self.user32.CreateIconIndirect.restype = wintypes.HICON

        self.user32.DestroyIcon.argtypes = [wintypes.HICON]
        self.user32.DestroyIcon.restype = wintypes.BOOL

        self.user32.LoadIconW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
        self.user32.LoadIconW.restype = wintypes.HICON

        self.user32.GetLastInputInfo.argtypes = [ctypes.POINTER(LASTINPUTINFO)]
        self.user32.GetLastInputInfo.restype = wintypes.BOOL

        self.user32.GetForegroundWindow.argtypes = []
        self.user32.GetForegroundWindow.restype = wintypes.HWND

        self.user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND,
            ctypes.POINTER(wintypes.DWORD),
        ]
        self.user32.GetWindowThreadProcessId.restype = wintypes.DWORD

        self.WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        self.user32.EnumChildWindows.argtypes = [wintypes.HWND, self.WNDENUMPROC, wintypes.LPARAM]
        self.user32.EnumChildWindows.restype = wintypes.BOOL

        # --- gdi32.dll ---
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self.gdi32.CreateBitmap.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.c_void_p,
        ]
        self.gdi32.CreateBitmap.restype = wintypes.HBITMAP
        self.gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        self.gdi32.DeleteObject.restype = wintypes.BOOL

        # --- shell32.dll ---
        self.shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        self.shell32.IsUserAnAdmin.argtypes = []
        self.shell32.IsUserAnAdmin.restype = wintypes.BOOL
        self.shell32.Shell_NotifyIconW.argtypes = [
            wintypes.DWORD,
            ctypes.POINTER(NOTIFYICONDATAW),
        ]
        self.shell32.Shell_NotifyIconW.restype = wintypes.BOOL

        # --- winmm.dll ---
        try:
            self.winmm = ctypes.WinDLL("winmm", use_last_error=True)
            self.winmm.timeBeginPeriod.argtypes = [wintypes.UINT]
            self.winmm.timeBeginPeriod.restype = wintypes.UINT
            self.winmm.timeEndPeriod.argtypes = [wintypes.UINT]
            self.winmm.timeEndPeriod.restype = wintypes.UINT
        except OSError:
            self.winmm = None

        # --- powrprof.dll (Windows 10/11 Power Mode Overlays) ---
        try:
            self.powrprof = ctypes.WinDLL("powrprof", use_last_error=True)
            get_ov = getattr(self.powrprof, "PowerGetActualOverlayScheme", None)
            set_ov = getattr(self.powrprof, "PowerSetActiveOverlayScheme", None)
            if get_ov is not None and set_ov is not None:
                get_ov.argtypes = [ctypes.POINTER(GUID)]
                get_ov.restype = wintypes.DWORD
                set_ov.argtypes = [ctypes.POINTER(GUID)]
                set_ov.restype = wintypes.DWORD
                self.has_overlay_api = True
        except OSError:
            self.powrprof = None
            self.has_overlay_api = False

        # --- pdh.dll ---
        try:
            self.pdh = ctypes.WinDLL("pdh", use_last_error=True)
            self.pdh.PdhOpenQueryW.argtypes = [
                wintypes.LPCWSTR,
                ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            self.pdh.PdhOpenQueryW.restype = wintypes.DWORD

            if hasattr(self.pdh, "PdhAddEnglishCounterW"):
                self.pdh.PdhAddEnglishCounterW.argtypes = [
                    ctypes.c_void_p,
                    wintypes.LPCWSTR,
                    ctypes.c_size_t,
                    ctypes.POINTER(ctypes.c_void_p),
                ]
                self.pdh.PdhAddEnglishCounterW.restype = wintypes.DWORD

            self.pdh.PdhAddCounterW.argtypes = [
                ctypes.c_void_p,
                wintypes.LPCWSTR,
                ctypes.c_size_t,
                ctypes.POINTER(ctypes.c_void_p),
            ]
            self.pdh.PdhAddCounterW.restype = wintypes.DWORD

            self.pdh.PdhCollectQueryData.argtypes = [ctypes.c_void_p]
            self.pdh.PdhCollectQueryData.restype = wintypes.DWORD

            self.pdh.PdhGetFormattedCounterArrayW.argtypes = [
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD),
                ctypes.c_void_p,
            ]
            self.pdh.PdhGetFormattedCounterArrayW.restype = wintypes.DWORD

            self.pdh.PdhCloseQuery.argtypes = [ctypes.c_void_p]
            self.pdh.PdhCloseQuery.restype = wintypes.DWORD
        except OSError:
            self.pdh = None

        # --- ole32.dll (COM) ---
        try:
            self.ole32 = ctypes.WinDLL("ole32", use_last_error=True)
            self.ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, wintypes.DWORD]
            self.ole32.CoInitializeEx.restype = ctypes.c_long
            self.ole32.CoUninitialize.argtypes = []
            self.ole32.CoUninitialize.restype = None
            self.ole32.CoCreateInstance.argtypes = [
                ctypes.POINTER(GUID),
                ctypes.c_void_p,
                wintypes.DWORD,
                ctypes.POINTER(GUID),
                ctypes.POINTER(ctypes.c_void_p),
            ]
            self.ole32.CoCreateInstance.restype = ctypes.c_long
        except OSError:
            self.ole32 = None

        # --- XInput (try 1.4 -> 1.3 -> 9.1.0) ---
        for dll_name in ("xinput1_4", "xinput1_3", "xinput9_1_0"):
            try:
                dll = ctypes.WinDLL(dll_name, use_last_error=True)
                dll.XInputGetState.argtypes = [wintypes.DWORD, ctypes.POINTER(XINPUT_STATE)]
                dll.XInputGetState.restype = wintypes.DWORD
                self.xinput = dll
                self.xinput_dll_name = f"{dll_name}.dll"
                break
            except OSError:
                continue

    def is_admin(self) -> bool:
        if not IS_WINDOWS or self.shell32 is None:
            return False
        try:
            return bool(self.shell32.IsUserAnAdmin())
        except Exception:
            return False


API = Win32API()


# =============================================================================
# 2. DATA MODELS, SINGLE-INSTANCE GUARD & PERSISTENT PREFERENCES
# =============================================================================

class PowerState(Enum):
    STOPPED = "STOPPED"
    IDLE_ECO = "IDLE (ECO)"
    ACTIVE_MEDIA = "ACTIVE (MEDIA)"
    ACTIVE_GPU_HEAVY = "ACTIVE (GPU-HEAVY)"
    ACTIVE_CPU_RESPONSIVE = "ACTIVE (CPU-RESPONSIVE)"


@dataclass(frozen=True)
class ConfigSnapshot:
    """Immutable snapshot of GUI settings safely passed to the worker thread."""
    dry_run: bool = True
    battery_saver_bias: bool = False
    perf_per_watt_mode: bool = True
    gpu_power_mgmt: bool = True
    eco_qos_enabled: bool = True
    core_unparking: bool = True
    adaptive_timer: bool = True
    idle_timeout_sec: int = 120
    gpu_heavy_threshold: int = 35


@dataclass
class TelemetrySample:
    """Live metrics emitted by the daemon for GUI rendering."""
    state: PowerState = PowerState.STOPPED
    on_ac: bool = True
    battery_pct: Optional[int] = None
    cpu_pct: float = 0.0
    gpu_3d_pct: float = 0.0
    gpu_vdec_pct: float = 0.0
    idle_sec: float = 0.0
    active_audio_pids: int = 0
    throttled_pids: int = 0
    timer_1ms_active: bool = False
    cpu_burst_active: bool = False
    poll_interval_sec: float = 0.5
    dry_run: bool = True
    overlay_label: str = "N/A"
    nvidia_limit_label: str = "N/A"


@dataclass
class LogMessage:
    timestamp: str
    level: str  # INFO, STATE, HW, ECOQOS, DRYRUN, WARN, ERROR
    text: str


class SingleInstanceGuard:
    """
    Prevents two copies of the daemon from running simultaneously and fighting
    over cached power baselines. If already running, restores the existing window.
    """

    def __init__(self, mutex_name: str) -> None:
        self._mutex_name = mutex_name
        self._handle: Optional[int] = None

    def acquire(self) -> bool:
        if not IS_WINDOWS or API.kernel32 is None:
            return True
        handle = API.kernel32.CreateMutexW(None, False, self._mutex_name)
        if not handle:
            return True
        last_err = ctypes.get_last_error()
        if last_err == ERROR_ALREADY_EXISTS:
            API.kernel32.CloseHandle(handle)
            return False
        self._handle = handle
        return True

    def release(self) -> None:
        if self._handle and IS_WINDOWS and API.kernel32 is not None:
            try:
                API.kernel32.CloseHandle(self._handle)
            except Exception:
                pass
            self._handle = None

    @staticmethod
    def focus_existing_window() -> bool:
        if not IS_WINDOWS or API.user32 is None:
            return False
        # Prefer waking the existing instance via its tray host window (works even when hidden in tray)
        tray_hwnd = API.user32.FindWindowW(None, TRAY_HOST_TITLE)
        if tray_hwnd:
            API.user32.PostMessageW(tray_hwnd, WM_RESTORE_APP, 0, 0)
            return True
        hwnd = API.user32.FindWindowW(None, APP_TITLE)
        if hwnd:
            API.user32.ShowWindow(hwnd, SW_RESTORE)
            API.user32.SetForegroundWindow(hwnd)
            return True
        return False


def get_config_path() -> str:
    try:
        base_dir = os.path.dirname(os.path.abspath(__file__))
    except Exception:
        base_dir = os.getcwd()
    return os.path.join(base_dir, CONFIG_FILENAME)


def load_saved_prefs() -> Dict[str, Any]:
    """Load persisted user tuning preferences (never forces dry_run across elevation modes)."""
    path = get_config_path()
    if not os.path.isfile(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_prefs(prefs: Dict[str, Any]) -> None:
    """Persist user tuning preferences alongside the script."""
    path = get_config_path()
    try:
        with open(path, "w", encoding="utf-8") as f:
            json.dump(prefs, f, indent=2)
    except Exception:
        pass


# =============================================================================
# 3. SUBPROCESS UTILITY
# =============================================================================

def run_hidden(cmd: List[str], timeout: float = 5.0) -> Tuple[int, str, str]:
    """Run a command without spawning a console window on Windows."""
    try:
        kwargs = {
            "capture_output": True,
            "text": True,
            "timeout": timeout,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if IS_WINDOWS:
            kwargs["creationflags"] = CREATE_NO_WINDOW
        res = subprocess.run(cmd, **kwargs)
        return res.returncode, res.stdout or "", res.stderr or ""
    except FileNotFoundError:
        return -1, "", f"Executable not found: {cmd[0]}"
    except subprocess.TimeoutExpired:
        return -2, "", f"Command timed out: {' '.join(cmd)}"
    except Exception as exc:
        return -3, "", str(exc)


# =============================================================================
# 4. UNIVERSAL TELEMETRY PROVIDERS
# =============================================================================

class PowerSourceMonitor:
    """Detects AC vs. Battery state and charge percentage via GetSystemPowerStatus."""

    def read(self) -> Tuple[bool, Optional[int]]:
        if not IS_WINDOWS or API.kernel32 is None:
            return True, None
        status = SYSTEM_POWER_STATUS()
        if not API.kernel32.GetSystemPowerStatus(ctypes.byref(status)):
            return True, None
        on_ac = status.ACLineStatus != 0
        pct = None if status.BatteryLifePercent == 255 else int(status.BatteryLifePercent)
        return on_ac, pct


class CpuUsageMonitor:
    """Computes system-wide CPU utilization via Win32 GetSystemTimes."""

    def __init__(self) -> None:
        self._prev_idle: Optional[int] = None
        self._prev_kernel: Optional[int] = None
        self._prev_user: Optional[int] = None
        self.reset()

    def reset(self) -> None:
        self._prev_idle = None
        self._prev_kernel = None
        self._prev_user = None
        self.read()

    def read(self) -> float:
        if not IS_WINDOWS or API.kernel32 is None:
            return 0.0
        idle_ft, kernel_ft, user_ft = FILETIME(), FILETIME(), FILETIME()
        if not API.kernel32.GetSystemTimes(
            ctypes.byref(idle_ft), ctypes.byref(kernel_ft), ctypes.byref(user_ft)
        ):
            return 0.0

        idle = idle_ft.to_int()
        kernel = kernel_ft.to_int()
        user = user_ft.to_int()

        if self._prev_idle is None:
            self._prev_idle, self._prev_kernel, self._prev_user = idle, kernel, user
            return 0.0

        idle_diff = idle - self._prev_idle
        kernel_diff = kernel - self._prev_kernel
        user_diff = user - self._prev_user
        self._prev_idle, self._prev_kernel, self._prev_user = idle, kernel, user

        total = kernel_diff + user_diff
        if total <= 0:
            return 0.0
        busy = total - idle_diff
        pct = (busy / total) * 100.0
        return max(0.0, min(100.0, pct))


class PdhGpuMonitor:
    """
    Universal read-only WDDM GPU utilization monitor using PDH wildcard counters.
    Sums all GPU instances for engtype_3D and engtype_VideoDecode across NVIDIA,
    AMD, Intel, and Qualcomm Adreno WDDM drivers.
    """

    PATH_3D = r"\GPU Engine(*engtype_3D*)\Utilization Percentage"
    PATH_VDEC = r"\GPU Engine(*engtype_VideoDecode*)\Utilization Percentage"

    def __init__(self) -> None:
        self._query = ctypes.c_void_p(0)
        self._counter_3d = ctypes.c_void_p(0)
        self._counter_vdec = ctypes.c_void_p(0)
        self.available = False
        self._initialized = False

    def open(self) -> bool:
        self.close()
        if not IS_WINDOWS or API.pdh is None:
            return False

        query = ctypes.c_void_p(0)
        if API.pdh.PdhOpenQueryW(None, 0, ctypes.byref(query)) != 0:
            return False

        add_fn = getattr(API.pdh, "PdhAddEnglishCounterW", API.pdh.PdhAddCounterW)
        c3d = ctypes.c_void_p(0)
        cvdec = ctypes.c_void_p(0)

        rc_3d = add_fn(query, self.PATH_3D, 0, ctypes.byref(c3d))
        rc_vdec = add_fn(query, self.PATH_VDEC, 0, ctypes.byref(cvdec))

        if rc_3d != 0 and rc_vdec != 0:
            API.pdh.PdhCloseQuery(query)
            return False

        self._query = query
        self._counter_3d = c3d if rc_3d == 0 else ctypes.c_void_p(0)
        self._counter_vdec = cvdec if rc_vdec == 0 else ctypes.c_void_p(0)

        API.pdh.PdhCollectQueryData(self._query)
        self.available = True
        self._initialized = True
        return True

    def _sum_counter_array(self, counter_handle: ctypes.c_void_p) -> float:
        if not counter_handle or not counter_handle.value or API.pdh is None:
            return 0.0

        buf_size = wintypes.DWORD(0)
        item_count = wintypes.DWORD(0)
        rc = API.pdh.PdhGetFormattedCounterArrayW(
            counter_handle,
            PDH_FMT_DOUBLE,
            ctypes.byref(buf_size),
            ctypes.byref(item_count),
            None,
        )
        if rc != PDH_MORE_DATA or buf_size.value == 0:
            return 0.0

        buf = None
        for _ in range(2):
            alloc_size = max(buf_size.value, ctypes.sizeof(PDH_FMT_COUNTERVALUE_ITEM_W))
            buf = ctypes.create_string_buffer(alloc_size)
            buf_size.value = alloc_size
            item_count.value = 0
            rc = API.pdh.PdhGetFormattedCounterArrayW(
                counter_handle,
                PDH_FMT_DOUBLE,
                ctypes.byref(buf_size),
                ctypes.byref(item_count),
                ctypes.byref(buf),
            )
            if rc == 0:
                break
            if rc != PDH_MORE_DATA or buf_size.value == 0:
                return 0.0
        else:
            return 0.0

        items = ctypes.cast(buf, ctypes.POINTER(PDH_FMT_COUNTERVALUE_ITEM_W))
        total = 0.0
        for i in range(item_count.value):
            item = items[i]
            status = item.FmtValue.CStatus
            if status in (PDH_CSTATUS_VALID_DATA, PDH_CSTATUS_NEW_DATA):
                val = item.FmtValue.value.doubleValue
                if val > 0.0:
                    total += val
        return max(0.0, min(100.0, total))

    def read(self) -> Tuple[float, float]:
        if not self._initialized or not self._query.value or API.pdh is None:
            return 0.0, 0.0

        rc = API.pdh.PdhCollectQueryData(self._query)
        if rc != 0:
            return 0.0, 0.0

        gpu_3d = self._sum_counter_array(self._counter_3d)
        gpu_vdec = self._sum_counter_array(self._counter_vdec)
        return gpu_3d, gpu_vdec

    def close(self) -> None:
        if self._query and self._query.value and API.pdh is not None:
            try:
                API.pdh.PdhCloseQuery(self._query)
            except Exception:
                pass
        self._query = ctypes.c_void_p(0)
        self._counter_3d = ctypes.c_void_p(0)
        self._counter_vdec = ctypes.c_void_p(0)
        self._initialized = False


class IdleMonitor:
    """
    Combines Win32 keyboard/mouse idle time (GetLastInputInfo) with XInput
    gamepad polling across all 4 controller slots (with deadzones/thresholds).
    """

    def __init__(self) -> None:
        self._last_gamepad_ts: float = 0.0

    def reset(self) -> None:
        self._last_gamepad_ts = 0.0

    def _poll_xinput_active(self) -> bool:
        if not IS_WINDOWS or API.xinput is None:
            return False
        state = XINPUT_STATE()
        for slot in range(4):
            if API.xinput.XInputGetState(slot, ctypes.byref(state)) == ERROR_SUCCESS:
                gp = state.Gamepad
                if (
                    gp.wButtons != 0
                    or gp.bLeftTrigger > XINPUT_TRIGGER_THRESHOLD
                    or gp.bRightTrigger > XINPUT_TRIGGER_THRESHOLD
                    or abs(gp.sThumbLX) > XINPUT_STICK_DEADZONE
                    or abs(gp.sThumbLY) > XINPUT_STICK_DEADZONE
                    or abs(gp.sThumbRX) > XINPUT_STICK_DEADZONE
                    or abs(gp.sThumbRY) > XINPUT_STICK_DEADZONE
                ):
                    return True
        return False

    def read_idle_seconds(self) -> float:
        now = time.monotonic()
        if self._poll_xinput_active():
            self._last_gamepad_ts = now

        kb_mouse_idle = 0.0
        if IS_WINDOWS and API.user32 is not None and API.kernel32 is not None:
            lii = LASTINPUTINFO()
            lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
            if API.user32.GetLastInputInfo(ctypes.byref(lii)):
                tick = API.kernel32.GetTickCount()
                elapsed_ms = (tick - lii.dwTime) & 0xFFFFFFFF
                kb_mouse_idle = elapsed_ms / 1000.0

        if self._last_gamepad_ts > 0.0:
            gp_idle = max(0.0, now - self._last_gamepad_ts)
            return min(kb_mouse_idle, gp_idle)
        return kb_mouse_idle


class CoreAudioMonitor:
    """
    Queries Windows Core Audio COM (IAudioSessionManager2) to discover PIDs
    currently outputting audio across all active render endpoints.

    IMPORTANT: Initializes COM once at worker-thread startup and
    uninitializes COM once at worker-thread teardown.
    """

    def __init__(self) -> None:
        self._com_initialized = False
        self._enumerator = ctypes.c_void_p(0)
        self._clsid_enum = GUID.from_str(CLSID_MMDeviceEnumerator)
        self._iid_enum = GUID.from_str(IID_IMMDeviceEnumerator)
        self._iid_asm2 = GUID.from_str(IID_IAudioSessionManager2)
        self._iid_asc2 = GUID.from_str(IID_IAudioSessionControl2)

    @staticmethod
    def _vtable_call(
        obj_ptr: ctypes.c_void_p,
        index: int,
        restype,
        argtypes: List,
        *args,
    ):
        if not obj_ptr or not obj_ptr.value:
            raise ValueError("Null COM object pointer")
        vtbl_ptr = ctypes.cast(
            obj_ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))
        ).contents
        if not vtbl_ptr:
            raise ValueError("Null COM vtable pointer")
        fn_addr = vtbl_ptr[index]
        if not fn_addr:
            raise ValueError(f"Null COM vtable slot {index}")
        fn = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn_addr)
        return fn(obj_ptr, *args)

    @classmethod
    def _release(cls, obj_ptr: ctypes.c_void_p) -> None:
        if obj_ptr and obj_ptr.value:
            try:
                cls._vtable_call(obj_ptr, 2, wintypes.ULONG, [])
            except Exception:
                pass

    def init_thread_com(self) -> bool:
        if not IS_WINDOWS or API.ole32 is None:
            return False

        hr = API.ole32.CoInitializeEx(None, COINIT_MULTITHREADED)
        uhr = hr & 0xFFFFFFFF
        if uhr in (S_OK, S_FALSE):
            self._com_initialized = True
        elif uhr == RPC_E_CHANGED_MODE:
            self._com_initialized = False
        else:
            return False

        enum_ptr = ctypes.c_void_p(0)
        hr = API.ole32.CoCreateInstance(
            ctypes.byref(self._clsid_enum),
            None,
            CLSCTX_ALL,
            ctypes.byref(self._iid_enum),
            ctypes.byref(enum_ptr),
        )
        if hr != 0 or not enum_ptr.value:
            return False

        self._enumerator = enum_ptr
        return True

    def uninit_thread_com(self) -> None:
        if self._enumerator and self._enumerator.value:
            self._release(self._enumerator)
            self._enumerator = ctypes.c_void_p(0)
        if self._com_initialized and API.ole32 is not None:
            try:
                API.ole32.CoUninitialize()
            except Exception:
                pass
            self._com_initialized = False

    def get_active_audio_pids(self) -> Set[int]:
        active_pids: Set[int] = set()
        if not self._enumerator or not self._enumerator.value:
            return active_pids

        collection = ctypes.c_void_p(0)
        try:
            hr = self._vtable_call(
                self._enumerator,
                3,
                ctypes.c_long,
                [wintypes.UINT, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p)],
                E_RENDER,
                DEVICE_STATE_ACTIVE,
                ctypes.byref(collection),
            )
            if hr != 0 or not collection.value:
                return active_pids

            dev_count = wintypes.UINT(0)
            hr = self._vtable_call(
                collection,
                3,
                ctypes.c_long,
                [ctypes.POINTER(wintypes.UINT)],
                ctypes.byref(dev_count),
            )
            if hr != 0:
                return active_pids

            for dev_idx in range(dev_count.value):
                device = ctypes.c_void_p(0)
                asm2 = ctypes.c_void_p(0)
                sess_enum = ctypes.c_void_p(0)
                try:
                    hr = self._vtable_call(
                        collection,
                        4,
                        ctypes.c_long,
                        [wintypes.UINT, ctypes.POINTER(ctypes.c_void_p)],
                        dev_idx,
                        ctypes.byref(device),
                    )
                    if hr != 0 or not device.value:
                        continue

                    hr = self._vtable_call(
                        device,
                        3,
                        ctypes.c_long,
                        [
                            ctypes.POINTER(GUID),
                            wintypes.DWORD,
                            ctypes.c_void_p,
                            ctypes.POINTER(ctypes.c_void_p),
                        ],
                        ctypes.byref(self._iid_asm2),
                        CLSCTX_ALL,
                        None,
                        ctypes.byref(asm2),
                    )
                    if hr != 0 or not asm2.value:
                        continue

                    hr = self._vtable_call(
                        asm2,
                        5,
                        ctypes.c_long,
                        [ctypes.POINTER(ctypes.c_void_p)],
                        ctypes.byref(sess_enum),
                    )
                    if hr != 0 or not sess_enum.value:
                        continue

                    sess_count = ctypes.c_int(0)
                    hr = self._vtable_call(
                        sess_enum,
                        3,
                        ctypes.c_long,
                        [ctypes.POINTER(ctypes.c_int)],
                        ctypes.byref(sess_count),
                    )
                    if hr != 0:
                        continue

                    for s_idx in range(sess_count.value):
                        ctrl = ctypes.c_void_p(0)
                        ctrl2 = ctypes.c_void_p(0)
                        try:
                            hr = self._vtable_call(
                                sess_enum,
                                4,
                                ctypes.c_long,
                                [ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)],
                                s_idx,
                                ctypes.byref(ctrl),
                            )
                            if hr != 0 or not ctrl.value:
                                continue

                            state = ctypes.c_int(0)
                            hr = self._vtable_call(
                                ctrl,
                                3,
                                ctypes.c_long,
                                [ctypes.POINTER(ctypes.c_int)],
                                ctypes.byref(state),
                            )
                            if hr != 0 or state.value != AUDIO_SESSION_STATE_ACTIVE:
                                continue

                            hr = self._vtable_call(
                                ctrl,
                                0,
                                ctypes.c_long,
                                [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)],
                                ctypes.byref(self._iid_asc2),
                                ctypes.byref(ctrl2),
                            )
                            if hr != 0 or not ctrl2.value:
                                continue

                            pid = wintypes.DWORD(0)
                            hr = self._vtable_call(
                                ctrl2,
                                14,
                                ctypes.c_long,
                                [ctypes.POINTER(wintypes.DWORD)],
                                ctypes.byref(pid),
                            )
                            if hr == 0 and pid.value > 0:
                                active_pids.add(int(pid.value))
                        finally:
                            self._release(ctrl2)
                            self._release(ctrl)
                finally:
                    self._release(sess_enum)
                    self._release(asm2)
                    self._release(device)
        except Exception:
            pass
        finally:
            self._release(collection)

        return active_pids


# =============================================================================
# 5. HARDWARE DISCOVERY & LAYERED CONTROL BACKENDS
# =============================================================================

@dataclass
class PowerCfgBaseline:
    name: str
    subgroup: str
    setting: str
    ac_value: int
    dc_value: int


@dataclass
class NvidiaGpuInfo:
    index: int
    name: str
    default_limit: float
    min_limit: float
    max_limit: float
    original_limit: float
    controllable: bool = True


def detect_cpu_name() -> str:
    """Read friendly CPU model name from Windows Registry with platform fallback."""
    if IS_WINDOWS and winreg is not None:
        try:
            with winreg.OpenKey(
                winreg.HKEY_LOCAL_MACHINE,
                r"HARDWARE\DESCRIPTION\System\CentralProcessor\0",
            ) as key:
                name, _ = winreg.QueryValueEx(key, "ProcessorNameString")
                if name:
                    return str(name).strip()
        except OSError:
            pass
    return platform.processor() or platform.machine() or "Unknown CPU"


def detect_display_adapters() -> List[str]:
    """Enumerate installed display adapters from Windows Registry (zero WMIC dependency)."""
    adapters: List[str] = []
    if not IS_WINDOWS or winreg is None:
        return adapters
    base_path = r"SYSTEM\CurrentControlSet\Control\Class\{4d36e968-e325-11ce-bfc1-08002be10318}"
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, base_path) as base_key:
            idx = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(base_key, idx)
                    idx += 1
                    if not sub_name.isdigit():
                        continue
                    with winreg.OpenKey(base_key, sub_name) as sub_key:
                        desc, _ = winreg.QueryValueEx(sub_key, "DriverDesc")
                        if desc and desc not in adapters:
                            adapters.append(str(desc).strip())
                except OSError:
                    break
    except OSError:
        pass
    return adapters


def parse_powercfg_ac_dc(output: str) -> Optional[Tuple[int, int]]:
    """
    Parse Current AC and DC Power Setting Index hex values from `powercfg /qh` or `/q`.
    Supports English labels and falls back to positional hex parsing for localized OSes.
    """
    ac_match = re.search(r"Current AC Power Setting Index:\s*0x([0-9a-fA-F]+)", output, re.IGNORECASE)
    dc_match = re.search(r"Current DC Power Setting Index:\s*0x([0-9a-fA-F]+)", output, re.IGNORECASE)
    if ac_match and dc_match:
        return int(ac_match.group(1), 16), int(dc_match.group(1), 16)

    hex_lines = re.findall(r":\s*0x([0-9a-fA-F]{8})\s*$", output, re.MULTILINE)
    if len(hex_lines) >= 2:
        return int(hex_lines[-2], 16), int(hex_lines[-1], 16)
    return None


class OverlayController:
    """Manages Windows Power Mode Overlays via powrprof.dll."""

    def __init__(self, log_fn) -> None:
        self._log = log_fn
        self.supported = False
        self.original_guid: Optional[str] = None
        self._applied_guid: Optional[str] = None
        self._applied_real = False
        self._warned_error = False

    def probe(self) -> bool:
        if not IS_WINDOWS or not API.has_overlay_api or API.powrprof is None:
            self.supported = False
            return False
        g = GUID()
        rc = API.powrprof.PowerGetActualOverlayScheme(ctypes.byref(g))
        if rc == 0:
            self.original_guid = g.to_str()
            self.supported = True
            return True
        self.supported = False
        return False

    def apply(self, target_guid: str, dry_run: bool) -> str:
        label = OVERLAY_NAMES.get(target_guid, target_guid)
        if not self.supported:
            return "Unsupported"

        if self._applied_guid == target_guid:
            return label

        if dry_run:
            self._applied_guid = target_guid
            self._log("DRYRUN", f"[Overlay] Would set Power Mode Overlay -> {label}")
            return label

        g = GUID.from_str(target_guid)
        rc = API.powrprof.PowerSetActiveOverlayScheme(ctypes.byref(g))
        if rc == 0:
            self._applied_guid = target_guid
            self._applied_real = True
            self._log("HW", f"[Overlay] Power Mode Overlay -> {label}")
        elif not self._warned_error:
            self._warned_error = True
            self._log(
                "WARN",
                f"[Overlay] PowerSetActiveOverlayScheme returned code {rc} "
                "(Windows requires Balanced power plan for overlays).",
            )
        return label

    def invalidate_cache(self) -> None:
        self._applied_guid = None

    def restore(self, dry_run: bool = False) -> None:
        if not self.supported or not self.original_guid:
            return
        if dry_run and not self._applied_real:
            if self._applied_guid is not None:
                orig_lbl = OVERLAY_NAMES.get(self.original_guid, self.original_guid)
                self._log("DRYRUN", f"[Overlay] Would restore original Overlay -> {orig_lbl}")
            self._applied_guid = None
            return
        if self._applied_real:
            g = GUID.from_str(self.original_guid)
            rc = API.powrprof.PowerSetActiveOverlayScheme(ctypes.byref(g))
            orig_lbl = OVERLAY_NAMES.get(self.original_guid, self.original_guid)
            if rc == 0:
                self._log("HW", f"[Overlay] Restored original Power Mode Overlay -> {orig_lbl}")
            else:
                self._log("WARN", f"[Overlay] Restore returned code {rc}")
        self._applied_guid = None
        self._applied_real = False


class PowerCfgController:
    """
    Probes, manages, and cleanly restores supported CPU and iGPU/dGPU `powercfg`
    settings on `SCHEME_CURRENT` (both AC and DC rails).
    Uses `/qh` (with `/q` fallback) so hidden Modern Standby settings like EPP,
    Boost Mode, and Core Parking are properly discovered on Windows 10/11 laptops.
    """

    def __init__(self, log_fn) -> None:
        self._log = log_fn
        self.cpu_baselines: Dict[str, PowerCfgBaseline] = {}
        self.intel_gfx_baseline: Optional[PowerCfgBaseline] = None
        self.amd_gfx_baseline: Optional[PowerCfgBaseline] = None

        self._applied_cpu: Dict[Tuple[str, str], int] = {}
        self._applied_gpu: Dict[Tuple[str, str], int] = {}
        self._real_cpu_modified = False
        self._real_gpu_modified = False

    def _probe_single(self, name: str, subgroup: str, setting: str) -> Optional[PowerCfgBaseline]:
        for flag in ("/qh", "/q"):
            rc, out, _ = run_hidden(["powercfg", flag, "SCHEME_CURRENT", subgroup, setting])
            if rc != 0:
                continue
            parsed = parse_powercfg_ac_dc(out)
            if parsed is not None:
                ac_val, dc_val = parsed
                return PowerCfgBaseline(
                    name=name,
                    subgroup=subgroup,
                    setting=setting,
                    ac_value=ac_val,
                    dc_value=dc_val,
                )
        return None

    def _probe_amd_dynamic_fallback(self) -> Optional[PowerCfgBaseline]:
        """Fallback scan for OEM-specific AMD PowerPlay / Switchable Graphics GUIDs."""
        rc, out, _ = run_hidden(["powercfg", "/qh", "SCHEME_CURRENT"], timeout=8.0)
        if rc != 0:
            rc, out, _ = run_hidden(["powercfg", "/q", "SCHEME_CURRENT"], timeout=8.0)
        if rc != 0:
            return None

        current_sub: Optional[str] = None
        current_sub_is_amd = False
        current_set: Optional[str] = None
        current_set_lines: List[str] = []

        for line in out.splitlines():
            sub_m = re.search(r"Subgroup GUID:\s*([0-9a-fA-F-]{36})\s*\(([^)]*)\)", line)
            if sub_m:
                current_sub = sub_m.group(1).lower()
                sub_name = sub_m.group(2).lower()
                current_sub_is_amd = any(
                    kw in sub_name
                    for kw in ("switchable dynamic graphics", "ati graphics", "amd", "powerplay")
                )
                current_set = None
                current_set_lines = []
                continue

            if not current_sub_is_amd or not current_sub:
                continue

            set_m = re.search(r"Power Setting GUID:\s*([0-9a-fA-F-]{36})\s*\(([^)]*)\)", line)
            if set_m:
                current_set = set_m.group(1).lower()
                current_set_lines = [line]
                continue

            if current_set:
                current_set_lines.append(line)
                parsed = parse_powercfg_ac_dc("\n".join(current_set_lines))
                if parsed is not None:
                    return PowerCfgBaseline(
                        name="AMD Graphics PowerPlay",
                        subgroup=current_sub,
                        setting=current_set,
                        ac_value=parsed[0],
                        dc_value=parsed[1],
                    )
        return None

    def probe(self) -> None:
        self.cpu_baselines.clear()
        self.intel_gfx_baseline = None
        self.amd_gfx_baseline = None
        if not IS_WINDOWS:
            return

        cpu_specs = [
            ("max_state", "Max Processor State", SUB_PROCESSOR, GUID_PROCTHROTTLEMAX),
            ("epp", "Processor EPP", SUB_PROCESSOR, GUID_PERFEPP),
            ("boost", "Boost Mode", SUB_PROCESSOR, GUID_PERFBOOSTMODE),
            ("min_cores", "Core Parking Min Cores", SUB_PROCESSOR, GUID_CPMINCORES),
        ]
        for key, label, sub, guid in cpu_specs:
            bl = self._probe_single(label, sub, guid)
            if bl is not None:
                self.cpu_baselines[key] = bl

        self.intel_gfx_baseline = self._probe_single(
            "Intel Graphics Power Plan", SUB_INTEL_GFX, GUID_INTEL_GFX_PLAN
        )

        self.amd_gfx_baseline = self._probe_single(
            "AMD PowerPlay / Switchable Graphics", SUB_AMD_POWERPLAY, GUID_AMD_POWERPLAY
        )
        if self.amd_gfx_baseline is None:
            self.amd_gfx_baseline = self._probe_amd_dynamic_fallback()

    def apply_cpu(self, targets: Dict[str, int], on_ac: bool, dry_run: bool) -> bool:
        rail = "ac" if on_ac else "dc"
        flag = "/setacvalueindex" if on_ac else "/setdcvalueindex"
        changes: List[str] = []
        needs_activate = False

        for key, val in targets.items():
            bl = self.cpu_baselines.get(key)
            if bl is None:
                continue
            cache_key = (key, rail)
            if self._applied_cpu.get(cache_key) == val:
                continue

            if dry_run:
                self._applied_cpu[cache_key] = val
                changes.append(f"{key}={val}")
            else:
                rc, _, err = run_hidden(
                    ["powercfg", flag, "SCHEME_CURRENT", bl.subgroup, bl.setting, str(val)]
                )
                if rc == 0:
                    self._applied_cpu[cache_key] = val
                    self._real_cpu_modified = True
                    needs_activate = True
                    changes.append(f"{key}={val}")
                else:
                    self._log("WARN", f"[CPU PowerCfg] Failed {bl.name}={val}: {err.strip()}")

        if changes:
            tag = "DRYRUN" if dry_run else "HW"
            prefix = "Would set" if dry_run else "Set"
            self._log(tag, f"[CPU PowerCfg ({rail.upper()})] {prefix}: {', '.join(changes)}")
        return needs_activate

    def apply_igpu(self, active_mode: bool, on_ac: bool, dry_run: bool) -> bool:
        rail = "ac" if on_ac else "dc"
        flag = "/setacvalueindex" if on_ac else "/setdcvalueindex"
        needs_activate = False
        changes: List[str] = []

        if self.intel_gfx_baseline is not None:
            val = (2 if on_ac else 1) if active_mode else 0
            cache_key = ("intel_gfx", rail)
            if self._applied_gpu.get(cache_key) != val:
                if dry_run:
                    self._applied_gpu[cache_key] = val
                    changes.append(f"IntelGfx={val}")
                else:
                    bl = self.intel_gfx_baseline
                    rc, _, err = run_hidden(
                        ["powercfg", flag, "SCHEME_CURRENT", bl.subgroup, bl.setting, str(val)]
                    )
                    if rc == 0:
                        self._applied_gpu[cache_key] = val
                        self._real_gpu_modified = True
                        needs_activate = True
                        changes.append(f"IntelGfx={val}")
                    else:
                        self._log("WARN", f"[Intel GPU] powercfg failed: {err.strip()}")

        if self.amd_gfx_baseline is not None:
            val = 1 if (active_mode and on_ac) else 0
            cache_key = ("amd_gfx", rail)
            if self._applied_gpu.get(cache_key) != val:
                if dry_run:
                    self._applied_gpu[cache_key] = val
                    changes.append(f"AMDGfx={val}")
                else:
                    bl = self.amd_gfx_baseline
                    rc, _, err = run_hidden(
                        ["powercfg", flag, "SCHEME_CURRENT", bl.subgroup, bl.setting, str(val)]
                    )
                    if rc == 0:
                        self._applied_gpu[cache_key] = val
                        self._real_gpu_modified = True
                        needs_activate = True
                        changes.append(f"AMDGfx={val}")
                    else:
                        self._log("WARN", f"[AMD GPU] powercfg failed: {err.strip()}")

        if changes:
            tag = "DRYRUN" if dry_run else "HW"
            prefix = "Would set" if dry_run else "Set"
            self._log(tag, f"[iGPU PowerCfg ({rail.upper()})] {prefix}: {', '.join(changes)}")
        return needs_activate

    def commit_active_scheme(self) -> None:
        run_hidden(["powercfg", "/setactive", "SCHEME_CURRENT"])

    def invalidate_cache(self) -> None:
        self._applied_cpu.clear()
        self._applied_gpu.clear()

    def restore_igpu(self, dry_run: bool = False) -> None:
        if dry_run and not self._real_gpu_modified:
            if self._applied_gpu:
                self._log("DRYRUN", "[iGPU PowerCfg] Would restore Intel/AMD powercfg baselines")
            self._applied_gpu.clear()
            return
        if self._real_gpu_modified:
            for bl in (self.intel_gfx_baseline, self.amd_gfx_baseline):
                if bl is None:
                    continue
                run_hidden(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", bl.subgroup, bl.setting, str(bl.ac_value)])
                run_hidden(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", bl.subgroup, bl.setting, str(bl.dc_value)])
            self.commit_active_scheme()
            self._log("HW", "[iGPU PowerCfg] Restored Intel/AMD powercfg baselines")
        self._applied_gpu.clear()
        self._real_gpu_modified = False

    def restore_all(self, dry_run: bool = False) -> None:
        if dry_run and not self._real_cpu_modified and not self._real_gpu_modified:
            if self._applied_cpu or self._applied_gpu:
                self._log("DRYRUN", "[PowerCfg] Would restore all CPU & iGPU baselines")
            self._applied_cpu.clear()
            self._applied_gpu.clear()
            return

        need_commit = False
        if self._real_cpu_modified:
            for bl in self.cpu_baselines.values():
                run_hidden(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", bl.subgroup, bl.setting, str(bl.ac_value)])
                run_hidden(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", bl.subgroup, bl.setting, str(bl.dc_value)])
            need_commit = True
            self._real_cpu_modified = False

        if self._real_gpu_modified:
            for bl in (self.intel_gfx_baseline, self.amd_gfx_baseline):
                if bl is None:
                    continue
                run_hidden(["powercfg", "/setacvalueindex", "SCHEME_CURRENT", bl.subgroup, bl.setting, str(bl.ac_value)])
                run_hidden(["powercfg", "/setdcvalueindex", "SCHEME_CURRENT", bl.subgroup, bl.setting, str(bl.dc_value)])
            need_commit = True
            self._real_gpu_modified = False

        if need_commit:
            self.commit_active_scheme()
            self._log("HW", "[PowerCfg] Restored all CPU & iGPU AC/DC baselines")

        self._applied_cpu.clear()
        self._applied_gpu.clear()


class NvidiaController:
    """Detects NVIDIA dGPUs via nvidia-smi and manages dynamic TDP clamping (-pl)."""

    def __init__(self, log_fn) -> None:
        self._log = log_fn
        self.smi_path: Optional[str] = None
        self.gpus: List[NvidiaGpuInfo] = []
        self.probe_note: Optional[str] = None
        self._applied_watts: Dict[int, float] = {}
        self._real_modified = False

    def _find_nvidia_smi(self) -> Optional[str]:
        found = shutil.which("nvidia-smi")
        if found:
            return found
        for candidate in (
            r"C:\Windows\System32\nvidia-smi.exe",
            r"C:\Program Files\NVIDIA Corporation\NVSMI\nvidia-smi.exe",
        ):
            if os.path.isfile(candidate):
                return candidate
        try:
            matches = glob.glob(
                r"C:\Windows\System32\DriverStore\FileRepository\nv*\nvidia-smi.exe"
            )
            if matches:
                matches.sort(key=os.path.getmtime, reverse=True)
                return matches[0]
        except OSError:
            pass
        return None

    @staticmethod
    def _parse_float(raw: str) -> Optional[float]:
        raw = raw.strip()
        if not raw or "n/a" in raw.lower() or "not supported" in raw.lower():
            return None
        try:
            return float(raw)
        except ValueError:
            return None

    def probe(self) -> None:
        self.gpus.clear()
        self.probe_note = None
        if not IS_WINDOWS:
            return
        self.smi_path = self._find_nvidia_smi()
        if not self.smi_path:
            self.probe_note = "nvidia-smi.exe not found"
            return

        rc, out, err = run_hidden(
            [
                self.smi_path,
                "--query-gpu=index,name,power.default_limit,power.min_limit,power.max_limit,power.limit",
                "--format=csv,noheader,nounits",
            ],
            timeout=10.0,
        )
        if rc != 0 or not out.strip():
            detail = (err or out).strip().splitlines()[0] if (err or out).strip() else f"rc={rc}"
            self.probe_note = f"nvidia-smi query failed ({detail})"
            return

        for line in out.strip().splitlines():
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 6:
                continue
            try:
                idx = int(parts[0])
            except ValueError:
                continue
            name = parts[1]
            default_lim = self._parse_float(parts[2])
            min_lim = self._parse_float(parts[3])
            max_lim = self._parse_float(parts[4])
            cur_lim = self._parse_float(parts[5])

            if default_lim is None or min_lim is None or max_lim is None:
                self.gpus.append(
                    NvidiaGpuInfo(
                        index=idx,
                        name=name,
                        default_limit=0.0,
                        min_limit=0.0,
                        max_limit=0.0,
                        original_limit=0.0,
                        controllable=False,
                    )
                )
                continue

            orig = cur_lim if cur_lim is not None else default_lim
            controllable = max_lim > min_lim and default_lim > 0.0
            self.gpus.append(
                NvidiaGpuInfo(
                    index=idx,
                    name=name,
                    default_limit=default_lim,
                    min_limit=min_lim,
                    max_limit=max_lim,
                    original_limit=orig,
                    controllable=controllable,
                )
            )

    def apply_profile(
        self,
        mode: str,
        on_ac: bool,
        battery_bias: bool,
        dry_run: bool,
        perf_per_watt: bool = True,
    ) -> str:
        controllable = [g for g in self.gpus if g.controllable]
        if not controllable or not self.smi_path:
            return "N/A" if not self.gpus else "Read-Only"

        labels: List[str] = []
        for gpu in controllable:
            if mode == "idle":
                target = max(gpu.min_limit, round(gpu.default_limit * 0.60, 1))
            elif mode == "media":
                target = gpu.default_limit
            elif mode == "gpu_heavy":
                if on_ac:
                    if perf_per_watt:
                        target = max(gpu.min_limit, round(gpu.default_limit * 0.82, 1))
                    else:
                        target = gpu.max_limit if gpu.max_limit > gpu.default_limit else gpu.default_limit
                else:
                    factor = 0.72 if (battery_bias or perf_per_watt) else 0.90
                    target = max(gpu.min_limit, round(gpu.default_limit * factor, 1))
            else:
                if not on_ac and (battery_bias or perf_per_watt):
                    target = max(gpu.min_limit, round(gpu.default_limit * 0.75, 1))
                else:
                    target = gpu.default_limit

            target = max(gpu.min_limit, min(gpu.max_limit, round(target, 1)))
            labels.append(f"{target:.0f}W")

            if self._applied_watts.get(gpu.index) == target:
                continue

            if dry_run:
                self._applied_watts[gpu.index] = target
                self._log(
                    "DRYRUN",
                    f"[NVIDIA GPU {gpu.index}] Would set TDP limit -> {target:.1f}W "
                    f"(default {gpu.default_limit:.0f}W, range {gpu.min_limit:.0f}-{gpu.max_limit:.0f}W)",
                )
            else:
                rc, out, err = run_hidden(
                    [self.smi_path, "-i", str(gpu.index), "-pl", f"{target:.1f}"]
                )
                if rc == 0:
                    self._applied_watts[gpu.index] = target
                    self._real_modified = True
                    self._log("HW", f"[NVIDIA GPU {gpu.index}] Set TDP limit -> {target:.1f}W")
                else:
                    detail = (err or out).strip().splitlines()[0] if (err or out).strip() else f"rc={rc}"
                    self._log(
                        "WARN",
                        f"[NVIDIA GPU {gpu.index}] Power limit locked/denied ({detail}); "
                        "disabling active -pl control for this session.",
                    )
                    gpu.controllable = False

        return " / ".join(labels) if labels else "Locked"

    def invalidate_cache(self) -> None:
        self._applied_watts.clear()

    def restore(self, dry_run: bool = False) -> None:
        if not self.smi_path or not self.gpus:
            return
        if dry_run and not self._real_modified:
            if self._applied_watts:
                self._log("DRYRUN", "[NVIDIA] Would restore default/original TDP limits")
            self._applied_watts.clear()
            return

        if self._real_modified:
            for gpu in self.gpus:
                if gpu.original_limit <= 0:
                    continue
                rc, _, err = run_hidden(
                    [self.smi_path, "-i", str(gpu.index), "-pl", f"{gpu.original_limit:.1f}"]
                )
                if rc == 0:
                    self._log(
                        "HW",
                        f"[NVIDIA GPU {gpu.index}] Restored TDP limit -> {gpu.original_limit:.1f}W",
                    )
                else:
                    self._log(
                        "WARN",
                        f"[NVIDIA GPU {gpu.index}] Failed restoring TDP: {err.strip()}",
                    )
        self._applied_watts.clear()
        self._real_modified = False


class AdaptiveTimerController:
    """Manages 1ms Windows system timer resolution via winmm.timeBeginPeriod(1)."""

    def __init__(self, log_fn) -> None:
        self._log = log_fn
        self._real_active = False
        self._sim_active = False

    @property
    def is_active(self) -> bool:
        return self._real_active or self._sim_active

    def set_high_res(self, enable: bool, dry_run: bool) -> None:
        if dry_run:
            if self._real_active:
                self._release_real()
            if enable != self._sim_active:
                self._sim_active = enable
                action = "acquire 1ms timer (timeBeginPeriod(1))" if enable else "release 1ms timer (timeEndPeriod(1))"
                self._log("DRYRUN", f"[Timer] Would {action}")
            return

        self._sim_active = False
        if enable and not self._real_active:
            if IS_WINDOWS and API.winmm is not None:
                rc = API.winmm.timeBeginPeriod(1)
                if rc == 0:
                    self._real_active = True
                    self._log("HW", "[Timer] Acquired 1ms timer resolution (timeBeginPeriod(1))")
                else:
                    self._log("WARN", f"[Timer] timeBeginPeriod(1) returned {rc}")
        elif not enable and self._real_active:
            self._release_real()

    def _release_real(self) -> None:
        if self._real_active and IS_WINDOWS and API.winmm is not None:
            API.winmm.timeEndPeriod(1)
            self._real_active = False
            self._log("HW", "[Timer] Released 1ms timer resolution (timeEndPeriod(1))")

    def restore(self, dry_run: bool = False) -> None:
        if self._real_active:
            self._release_real()
        elif self._sim_active:
            self._sim_active = False
            if dry_run:
                self._log("DRYRUN", "[Timer] Would release 1ms timer resolution")


class EcoQoSController:
    """
    Behavior-based Background EcoQoS controller using Win32 PROCESS_POWER_THROTTLING.
    - Throttles ONLY background processes consuming > 2.5% system-wide CPU.
    - Always exempts critical OS processes, the entire foreground process tree
      (parent chain, all descendants, same-exe siblings, and hosted UWP children),
      and any process actively outputting audio.
    - Immediately unthrottles processes that become exempt (restoring OS-default QoS).
    - Immediately restores all throttled processes when EcoQoS is disabled
      (even while IDLE) or when the daemon stops.
    """

    CPU_THRESHOLD_PCT = 2.5

    def __init__(self, log_fn) -> None:
        self._log = log_fn
        self._self_pid = os.getpid()
        self._cpu_count = max(1, os.cpu_count() or 1)
        self._prev_times: Dict[int, Tuple[int, float]] = {}
        self._real_throttled: Dict[int, str] = {}
        self._sim_throttled: Dict[int, str] = {}

    @property
    def active_throttled_count(self) -> int:
        return len(self._real_throttled) + len(self._sim_throttled)

    def _snapshot_processes(self) -> Tuple[Dict[int, Tuple[int, str]], Dict[int, List[int]], Dict[str, Set[int]]]:
        procs: Dict[int, Tuple[int, str]] = {}
        children_map: Dict[int, List[int]] = {}
        exe_map: Dict[str, Set[int]] = {}

        if not IS_WINDOWS or API.kernel32 is None:
            return procs, children_map, exe_map

        snap = API.kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return procs, children_map, exe_map

        try:
            entry = PROCESSENTRY32W()
            entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            ok = API.kernel32.Process32FirstW(snap, ctypes.byref(entry))
            while ok:
                pid = int(entry.th32ProcessID)
                ppid = int(entry.th32ParentProcessID)
                exe = str(entry.szExeFile).lower()
                procs[pid] = (ppid, exe)
                children_map.setdefault(ppid, []).append(pid)
                exe_map.setdefault(exe, set()).add(pid)
                ok = API.kernel32.Process32NextW(snap, ctypes.byref(entry))
        finally:
            API.kernel32.CloseHandle(snap)

        return procs, children_map, exe_map

    def _get_foreground_pids(self) -> Set[int]:
        fg_pids: Set[int] = set()
        if not IS_WINDOWS or API.user32 is None:
            return fg_pids

        hwnd = API.user32.GetForegroundWindow()
        if not hwnd:
            return fg_pids

        main_pid = wintypes.DWORD(0)
        API.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(main_pid))
        if main_pid.value > 0:
            fg_pids.add(int(main_pid.value))

        def _enum_cb(child_hwnd, _lparam):
            cpid = wintypes.DWORD(0)
            API.user32.GetWindowThreadProcessId(child_hwnd, ctypes.byref(cpid))
            if cpid.value > 0:
                fg_pids.add(int(cpid.value))
            return True

        try:
            cb = API.WNDENUMPROC(_enum_cb)
            API.user32.EnumChildWindows(hwnd, cb, 0)
        except Exception:
            pass
        return fg_pids

    def _build_exempt_pids(
        self,
        procs: Dict[int, Tuple[int, str]],
        children_map: Dict[int, List[int]],
        exe_map: Dict[str, Set[int]],
        audio_pids: Set[int],
    ) -> Set[int]:
        exempt: Set[int] = {0, 4, self._self_pid}

        for pid, (_ppid, exe) in procs.items():
            if exe in CRITICAL_EXEMPT_EXES:
                exempt.add(pid)

        for apid in list(audio_pids):
            exempt.add(apid)
            info = procs.get(apid)
            if info:
                _ppid, exe = info
                if exe and exe not in TREE_WALK_STOP_EXES:
                    exempt.update(exe_map.get(exe, set()))
            stack = list(children_map.get(apid, []))
            while stack:
                cid = stack.pop()
                if cid not in exempt:
                    exempt.add(cid)
                    stack.extend(children_map.get(cid, []))

        fg_seeds = self._get_foreground_pids()
        for fpid in fg_seeds:
            if fpid not in procs:
                continue
            exempt.add(fpid)
            ppid, exe = procs[fpid]

            if exe and exe not in TREE_WALK_STOP_EXES:
                exempt.update(exe_map.get(exe, set()))

            curr_parent = ppid
            visited_up = {fpid}
            depth = 0
            while curr_parent in procs and curr_parent not in visited_up and depth < 8:
                visited_up.add(curr_parent)
                p_ppid, p_exe = procs[curr_parent]
                exempt.add(curr_parent)
                if p_exe in TREE_WALK_STOP_EXES:
                    break
                curr_parent = p_ppid
                depth += 1

            stack = list(children_map.get(fpid, []))
            while stack:
                cid = stack.pop()
                if cid not in exempt:
                    exempt.add(cid)
                    stack.extend(children_map.get(cid, []))

        return exempt

    def _read_process_cpu_100ns(self, pid: int) -> Optional[int]:
        if not IS_WINDOWS or API.kernel32 is None:
            return None
        handle = API.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return None
        try:
            c_ft, e_ft, k_ft, u_ft = FILETIME(), FILETIME(), FILETIME(), FILETIME()
            if not API.kernel32.GetProcessTimes(
                handle,
                ctypes.byref(c_ft),
                ctypes.byref(e_ft),
                ctypes.byref(k_ft),
                ctypes.byref(u_ft),
            ):
                return None
            return k_ft.to_int() + u_ft.to_int()
        finally:
            API.kernel32.CloseHandle(handle)

    def _set_process_ecoqos(self, pid: int, throttle: bool) -> bool:
        if not IS_WINDOWS or API.kernel32 is None:
            return False
        handle = API.kernel32.OpenProcess(PROCESS_SET_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            state = PROCESS_POWER_THROTTLING_STATE()
            state.Version = PROCESS_POWER_THROTTLING_CURRENT_VERSION
            if throttle:
                state.ControlMask = PROCESS_POWER_THROTTLING_EXECUTION_SPEED
                state.StateMask = PROCESS_POWER_THROTTLING_EXECUTION_SPEED
            else:
                state.ControlMask = 0
                state.StateMask = 0
            ok = API.kernel32.SetProcessInformation(
                handle,
                PROCESS_POWER_THROTTLING_INFO_CLASS,
                ctypes.byref(state),
                ctypes.sizeof(state),
            )
            return bool(ok)
        finally:
            API.kernel32.CloseHandle(handle)

    def unthrottle_foreground_fast(self, dry_run: bool) -> None:
        active_map = self._sim_throttled if dry_run else self._real_throttled
        if not active_map:
            return

        fg_pids = self._get_foreground_pids()
        for pid in fg_pids:
            if pid in active_map:
                exe = active_map.pop(pid)
                if dry_run:
                    self._log("DRYRUN", f"[EcoQoS] Would unthrottle newly focused {exe} (PID {pid})")
                else:
                    self._set_process_ecoqos(pid, throttle=False)
                    self._log("ECOQOS", f"[EcoQoS] Unthrottled newly focused {exe} (PID {pid})")

    def tick(self, enabled: bool, audio_pids: Set[int], dry_run: bool) -> None:
        if not enabled:
            self.restore_all(dry_run=dry_run)
            return

        if dry_run and self._real_throttled:
            self.restore_all(dry_run=False)
        elif not dry_run and self._sim_throttled:
            self._sim_throttled.clear()

        procs, children_map, exe_map = self._snapshot_processes()
        exempt_pids = self._build_exempt_pids(procs, children_map, exe_map, audio_pids)

        active_map = self._sim_throttled if dry_run else self._real_throttled

        for pid in list(active_map.keys()):
            if pid not in procs:
                del active_map[pid]
                self._prev_times.pop(pid, None)
                continue
            if pid in exempt_pids:
                exe = active_map.pop(pid)
                if dry_run:
                    self._log("DRYRUN", f"[EcoQoS] Would unthrottle newly exempt {exe} (PID {pid})")
                else:
                    self._set_process_ecoqos(pid, throttle=False)
                    self._log("ECOQOS", f"[EcoQoS] Unthrottled exempt process {exe} (PID {pid})")

        now = time.monotonic()
        live_pids = set(procs.keys())
        for stale_pid in list(self._prev_times.keys()):
            if stale_pid not in live_pids:
                del self._prev_times[stale_pid]

        for pid, (_ppid, exe) in procs.items():
            if pid in exempt_pids or pid in active_map:
                continue

            cpu_100ns = self._read_process_cpu_100ns(pid)
            if cpu_100ns is None:
                continue

            prev = self._prev_times.get(pid)
            self._prev_times[pid] = (cpu_100ns, now)
            if prev is None:
                continue

            prev_100ns, prev_ts = prev
            dt = now - prev_ts
            if dt < 0.15:
                continue

            cpu_sec = (cpu_100ns - prev_100ns) / 1e7
            cpu_pct = (cpu_sec / (dt * self._cpu_count)) * 100.0
            if cpu_pct > self.CPU_THRESHOLD_PCT:
                if dry_run:
                    active_map[pid] = exe
                    self._log(
                        "DRYRUN",
                        f"[EcoQoS] Would throttle background {exe} (PID {pid}, {cpu_pct:.1f}% CPU)",
                    )
                else:
                    if self._set_process_ecoqos(pid, throttle=True):
                        active_map[pid] = exe
                        self._log(
                            "ECOQOS",
                            f"[EcoQoS] Throttled background {exe} (PID {pid}, {cpu_pct:.1f}% CPU)",
                        )

    def restore_all(self, dry_run: bool = False) -> None:
        if self._real_throttled:
            count = 0
            total = len(self._real_throttled)
            for pid in list(self._real_throttled.keys()):
                if self._set_process_ecoqos(pid, throttle=False):
                    count += 1
            self._real_throttled.clear()
            self._log("ECOQOS", f"[EcoQoS] Restored {count}/{total} throttled background processes")

        if self._sim_throttled:
            total = len(self._sim_throttled)
            self._sim_throttled.clear()
            if dry_run:
                self._log("DRYRUN", f"[EcoQoS] Would restore {total} simulated throttled processes")


# =============================================================================
# 6. DAEMON CONTROLLER & AC/BATTERY-AWARE STATE MACHINE
# =============================================================================

@dataclass
class HardwareProfile:
    cpu_name: str = "Unknown"
    arch: str = ""
    adapters: List[str] = field(default_factory=list)
    is_admin: bool = False
    overlay_supported: bool = False
    overlay_original: str = "N/A"
    cpu_powercfg_keys: List[str] = field(default_factory=list)
    intel_gfx_supported: bool = False
    amd_gfx_supported: bool = False
    nvidia_gpus: List[NvidiaGpuInfo] = field(default_factory=list)
    pdh_supported: bool = False
    xinput_dll: Optional[str] = None


class DaemonController:
    """
    Coordinates hardware probing, adaptive telemetry & hysteresis state-machine
    polling thread, layered hardware controls, and guaranteed idempotent cleanup.
    """

    POLL_ACTIVE_AC_SEC = 0.5
    POLL_ACTIVE_DC_SEC = 1.5
    POLL_IDLE_AC_SEC = 2.0
    POLL_IDLE_DC_SEC = 3.0

    ECOQOS_INTERVAL_AC_SEC = 2.5
    ECOQOS_INTERVAL_DC_SEC = 3.5

    CPU_BURST_ENTER_PCT = 20.0
    CPU_BURST_EXIT_PCT = 12.0
    CPU_BURST_HOLD_SEC = 3.0

    def __init__(self, ui_queue: queue.Queue) -> None:
        self._ui_queue = ui_queue
        self._config_lock = threading.Lock()
        self._restore_lock = threading.Lock()

        self._is_admin = API.is_admin()
        self._config = ConfigSnapshot(dry_run=not self._is_admin)

        self._stop_event = threading.Event()
        self._worker_thread: Optional[threading.Thread] = None
        self._running = False
        self._prev_dry_run: Optional[bool] = None
        self._prev_gpu_mgmt: Optional[bool] = None

        self.power_mon = PowerSourceMonitor()
        self.cpu_mon = CpuUsageMonitor()
        self.gpu_mon = PdhGpuMonitor()
        self.idle_mon = IdleMonitor()

        self.overlay_ctrl = OverlayController(self._emit_log)
        self.powercfg_ctrl = PowerCfgController(self._emit_log)
        self.nvidia_ctrl = NvidiaController(self._emit_log)
        self.timer_ctrl = AdaptiveTimerController(self._emit_log)
        self.ecoqos_ctrl = EcoQoSController(self._emit_log)

        self.hw_profile = HardwareProfile(is_admin=self._is_admin)
        self._last_state: PowerState = PowerState.STOPPED
        self._last_rail_ac: Optional[bool] = None

        self._pending_state: Optional[PowerState] = None
        self._pending_since: float = 0.0
        self._cpu_burst_active: bool = False
        self._cpu_burst_low_since: Optional[float] = None
        self._last_ecoqos_ts: float = 0.0
        self._cached_audio_pids: Set[int] = set()

    def _emit_log(self, level: str, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self._ui_queue.put(("log", LogMessage(timestamp=ts, level=level, text=text)))

    def _emit_telemetry(self, sample: TelemetrySample) -> None:
        self._ui_queue.put(("telemetry", sample))

    def _emit_lifecycle(self, status: str) -> None:
        self._ui_queue.put(("lifecycle", status))

    def update_config(self, snap: ConfigSnapshot) -> None:
        with self._config_lock:
            self._config = snap

    def get_config(self) -> ConfigSnapshot:
        with self._config_lock:
            return self._config

    def probe_hardware(self) -> HardwareProfile:
        self._emit_log("INFO", "Probing system hardware and caching power baselines...")

        cpu_name = detect_cpu_name()
        arch = platform.machine() or "Unknown"
        adapters = detect_display_adapters()

        overlay_ok = self.overlay_ctrl.probe()
        self.powercfg_ctrl.probe()
        self.nvidia_ctrl.probe()

        pdh_ok = self.gpu_mon.open()
        self.gpu_mon.close()

        orig_ov = (
            OVERLAY_NAMES.get(self.overlay_ctrl.original_guid or "", self.overlay_ctrl.original_guid or "N/A")
            if overlay_ok
            else "Unsupported"
        )

        self.hw_profile = HardwareProfile(
            cpu_name=cpu_name,
            arch=arch,
            adapters=adapters,
            is_admin=self._is_admin,
            overlay_supported=overlay_ok,
            overlay_original=orig_ov,
            cpu_powercfg_keys=list(self.powercfg_ctrl.cpu_baselines.keys()),
            intel_gfx_supported=self.powercfg_ctrl.intel_gfx_baseline is not None,
            amd_gfx_supported=self.powercfg_ctrl.amd_gfx_baseline is not None,
            nvidia_gpus=list(self.nvidia_ctrl.gpus),
            pdh_supported=pdh_ok,
            xinput_dll=API.xinput_dll_name,
        )

        self._emit_log("INFO", f"CPU: {cpu_name} ({arch}) | Admin: {'Yes' if self._is_admin else 'No'}")
        if adapters:
            self._emit_log("INFO", f"Display Adapters: {', '.join(adapters)}")
        self._emit_log(
            "INFO",
            f"Windows Power Mode Overlay: {'Supported (Baseline: ' + orig_ov + ')' if overlay_ok else 'Unavailable'}",
        )
        if self.powercfg_ctrl.cpu_baselines:
            bl_summary = ", ".join(
                f"{k}(AC={v.ac_value},DC={v.dc_value})"
                for k, v in self.powercfg_ctrl.cpu_baselines.items()
            )
            self._emit_log("INFO", f"CPU PowerCfg baselines cached: {bl_summary}")
        else:
            self._emit_log("INFO", "CPU PowerCfg: None exposed (relying on Windows Power Mode Overlay)")

        if self.nvidia_ctrl.gpus:
            for g in self.nvidia_ctrl.gpus:
                if g.controllable:
                    self._emit_log(
                        "INFO",
                        f"NVIDIA GPU {g.index} ({g.name}): TDP {g.original_limit:.0f}W "
                        f"(default {g.default_limit:.0f}W, range {g.min_limit:.0f}-{g.max_limit:.0f}W)",
                    )
                else:
                    self._emit_log("INFO", f"NVIDIA GPU {g.index} ({g.name}): Detected (power limit read-only)")
        elif any("nvidia" in a.lower() for a in adapters):
            note = self.nvidia_ctrl.probe_note or "no GPUs returned"
            self._emit_log("WARN", f"NVIDIA adapter present, but nvidia-smi unavailable: {note}")

        if self.powercfg_ctrl.intel_gfx_baseline:
            bl = self.powercfg_ctrl.intel_gfx_baseline
            self._emit_log("INFO", f"Intel Graphics Power Plan baseline: AC={bl.ac_value}, DC={bl.dc_value}")
        if self.powercfg_ctrl.amd_gfx_baseline:
            bl = self.powercfg_ctrl.amd_gfx_baseline
            self._emit_log("INFO", f"AMD Graphics PowerPlay baseline: AC={bl.ac_value}, DC={bl.dc_value}")
        if not self.nvidia_ctrl.gpus and not self.powercfg_ctrl.intel_gfx_baseline and not self.powercfg_ctrl.amd_gfx_baseline:
            self._emit_log("INFO", "GPU Control: Relying cleanly on Windows Power Mode Overlay (Universal/ARM64).")

        self._emit_log(
            "INFO",
            f"Telemetry: PDH GPU={'Ready' if pdh_ok else 'Unavailable'} | XInput={API.xinput_dll_name or 'Unavailable'}",
        )
        if not self._is_admin:
            self._emit_log(
                "WARN",
                "Not running as Administrator: Dry-Run Mode enabled by default. "
                "Run elevated for full live hardware control.",
            )
        return self.hw_profile

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._stop_event.clear()
        self._worker_thread = threading.Thread(
            target=self._worker_loop, name="PerfDaemonWorker", daemon=True
        )
        self._worker_thread.start()

    def stop_async(self) -> None:
        self._stop_event.set()

    def stop_and_wait(self, timeout: float = 5.0) -> None:
        self._stop_event.set()
        t = self._worker_thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=timeout)
        self.emergency_restore()

    def emergency_restore(self) -> None:
        with self._restore_lock:
            dry = self.get_config().dry_run
            try:
                self.ecoqos_ctrl.restore_all(dry_run=dry)
            except Exception:
                pass
            try:
                self.timer_ctrl.restore(dry_run=dry)
            except Exception:
                pass
            try:
                self.nvidia_ctrl.restore(dry_run=dry)
            except Exception:
                pass
            try:
                self.powercfg_ctrl.restore_all(dry_run=dry)
            except Exception:
                pass
            try:
                self.overlay_ctrl.restore(dry_run=dry)
            except Exception:
                pass

    def _determine_raw_state(
        self,
        idle_sec: float,
        cpu_pct: float,
        gpu_3d_pct: float,
        gpu_vdec_pct: float,
        cfg: ConfigSnapshot,
    ) -> PowerState:
        gpu_thresh = (
            max(5.0, cfg.gpu_heavy_threshold - 5.0)
            if self._last_state == PowerState.ACTIVE_GPU_HEAVY
            else float(cfg.gpu_heavy_threshold)
        )
        vdec_thresh = 7.0 if self._last_state == PowerState.ACTIVE_MEDIA else 10.0

        if (
            idle_sec >= cfg.idle_timeout_sec
            and cpu_pct < 35.0
            and gpu_3d_pct < 15.0
            and gpu_vdec_pct < 10.0
        ):
            return PowerState.IDLE_ECO

        if gpu_vdec_pct >= vdec_thresh and gpu_3d_pct < gpu_thresh:
            return PowerState.ACTIVE_MEDIA

        if gpu_3d_pct >= gpu_thresh:
            return PowerState.ACTIVE_GPU_HEAVY

        return PowerState.ACTIVE_CPU_RESPONSIVE

    def _apply_state_hysteresis(
        self,
        candidate: PowerState,
        idle_sec: float,
        now: float,
    ) -> PowerState:
        current = self._last_state

        if current == PowerState.STOPPED or candidate == current:
            self._pending_state = None
            self._pending_since = 0.0
            return candidate

        if current == PowerState.IDLE_ECO and idle_sec < 2.0:
            self._pending_state = None
            self._pending_since = 0.0
            return candidate

        if current == PowerState.ACTIVE_GPU_HEAVY and candidate != PowerState.ACTIVE_GPU_HEAVY:
            required_dwell = 3.0
        elif candidate == PowerState.ACTIVE_GPU_HEAVY:
            required_dwell = 1.5
        elif candidate == PowerState.IDLE_ECO:
            required_dwell = 1.5
        else:
            required_dwell = 2.0

        if self._pending_state != candidate:
            self._pending_state = candidate
            self._pending_since = now
            return current

        if (now - self._pending_since) >= required_dwell:
            self._pending_state = None
            self._pending_since = 0.0
            return candidate

        return current

    def _update_cpu_burst(self, cpu_pct: float, now: float) -> bool:
        if cpu_pct >= self.CPU_BURST_ENTER_PCT:
            self._cpu_burst_active = True
            self._cpu_burst_low_since = None
        elif self._cpu_burst_active:
            if cpu_pct < self.CPU_BURST_EXIT_PCT:
                if self._cpu_burst_low_since is None:
                    self._cpu_burst_low_since = now
                elif (now - self._cpu_burst_low_since) >= self.CPU_BURST_HOLD_SEC:
                    self._cpu_burst_active = False
                    self._cpu_burst_low_since = None
            else:
                self._cpu_burst_low_since = None
        return self._cpu_burst_active

    def _get_poll_interval(self, state: PowerState, on_ac: bool) -> float:
        if state == PowerState.IDLE_ECO:
            return self.POLL_IDLE_AC_SEC if on_ac else self.POLL_IDLE_DC_SEC
        return self.POLL_ACTIVE_AC_SEC if on_ac else self.POLL_ACTIVE_DC_SEC

    def _apply_state_controls(
        self,
        state: PowerState,
        on_ac: bool,
        cpu_burst: bool,
        cfg: ConfigSnapshot,
    ) -> Tuple[str, str]:
        bias = cfg.battery_saver_bias
        ppw = cfg.perf_per_watt_mode
        dry = cfg.dry_run

        baseline_min_cores = (
            self.powercfg_ctrl.cpu_baselines["min_cores"].ac_value
            if "min_cores" in self.powercfg_ctrl.cpu_baselines and on_ac
            else (
                self.powercfg_ctrl.cpu_baselines["min_cores"].dc_value
                if "min_cores" in self.powercfg_ctrl.cpu_baselines
                else 10
            )
        )
        unpark_val = 100 if (cfg.core_unparking and (on_ac or not bias)) else baseline_min_cores

        if state == PowerState.IDLE_ECO:
            overlay_guid = OVERLAY_BEST_EFFICIENCY
            cpu_targets = {
                "max_state": 50 if (not on_ac or bias) else 65,
                "boost": 0,
                "epp": 90 if (not on_ac or bias) else 80,
                "min_cores": 10,
            }
            igpu_active = False
            nv_mode = "idle"
            want_1ms = False

        elif state == PowerState.ACTIVE_MEDIA:
            overlay_guid = OVERLAY_BEST_EFFICIENCY if (not on_ac or bias) else OVERLAY_BALANCED
            cpu_targets = {
                "max_state": 100,
                "boost": 0,
                "epp": 75 if (not on_ac or bias) else 60,
                "min_cores": 20,
            }
            igpu_active = True
            nv_mode = "media"
            want_1ms = False

        elif state == PowerState.ACTIVE_GPU_HEAVY:
            overlay_guid = OVERLAY_BEST_PERFORMANCE if on_ac else OVERLAY_BALANCED
            if on_ac:
                epp_val = 50 if ppw else 40
                boost_val = 3 if ppw else 4
            else:
                epp_val = 65 if (bias or ppw) else 55
                boost_val = 0 if bias else 3

            cpu_targets = {
                "max_state": 100,
                "boost": boost_val,
                "epp": epp_val,
                "min_cores": unpark_val,
            }
            igpu_active = True
            nv_mode = "gpu_heavy"
            want_1ms = cfg.adaptive_timer and on_ac

        else:  # ACTIVE_CPU_RESPONSIVE (Load-Gated: Light Desktop vs. Active Burst)
            if not cpu_burst:
                overlay_guid = OVERLAY_BALANCED if (on_ac and not bias) else OVERLAY_BEST_EFFICIENCY
                cpu_targets = {
                    "max_state": 100,
                    "boost": 0 if (not on_ac and bias) else 3,
                    "epp": (55 if ppw else 45) if (on_ac and not bias) else 75,
                    "min_cores": min(25, baseline_min_cores) if ppw else baseline_min_cores,
                }
                igpu_active = False if (not on_ac and (bias or ppw)) else True
                nv_mode = "cpu_responsive"
                want_1ms = False
            else:
                if on_ac:
                    overlay_guid = OVERLAY_BALANCED if (bias or ppw) else OVERLAY_BEST_PERFORMANCE
                    boost_val = 3 if (bias or ppw) else 2
                    epp_val = 35 if ppw else (45 if bias else 15)
                else:
                    overlay_guid = OVERLAY_BEST_EFFICIENCY if bias else OVERLAY_BALANCED
                    boost_val = 0 if bias else 3
                    epp_val = 70 if bias else (55 if ppw else 45)

                cpu_targets = {
                    "max_state": 100,
                    "boost": boost_val,
                    "epp": epp_val,
                    "min_cores": unpark_val,
                }
                igpu_active = True
                nv_mode = "cpu_responsive"
                want_1ms = cfg.adaptive_timer and on_ac and (not ppw)

        overlay_label = self.overlay_ctrl.apply(overlay_guid, dry_run=dry)
        need_activate = self.powercfg_ctrl.apply_cpu(cpu_targets, on_ac=on_ac, dry_run=dry)

        if cfg.gpu_power_mgmt:
            if self.powercfg_ctrl.apply_igpu(active_mode=igpu_active, on_ac=on_ac, dry_run=dry):
                need_activate = True
            nv_label = self.nvidia_ctrl.apply_profile(
                mode=nv_mode,
                on_ac=on_ac,
                battery_bias=bias,
                dry_run=dry,
                perf_per_watt=ppw,
            )
        else:
            nv_label = "Disabled"

        if need_activate and not dry:
            self.powercfg_ctrl.commit_active_scheme()

        self.timer_ctrl.set_high_res(want_1ms, dry_run=dry)
        return overlay_label, nv_label

    def _worker_loop(self) -> None:
        audio_mon = CoreAudioMonitor()
        try:
            self._emit_log("INFO", "Starting daemon worker thread (adaptive polling loop)...")
            com_ok = audio_mon.init_thread_com()
            self._emit_log(
                "INFO",
                f"Core Audio COM session monitor: {'Initialized' if com_ok else 'Unavailable'}",
            )

            self.cpu_mon.reset()
            self.idle_mon.reset()
            self.gpu_mon.open()

            self.overlay_ctrl.invalidate_cache()
            self.powercfg_ctrl.invalidate_cache()
            self.nvidia_ctrl.invalidate_cache()
            self._last_state = PowerState.STOPPED
            self._last_rail_ac = None
            self._prev_dry_run = None
            self._prev_gpu_mgmt = None
            self._pending_state = None
            self._pending_since = 0.0
            self._cpu_burst_active = False
            self._cpu_burst_low_since = None
            self._last_ecoqos_ts = 0.0
            self._cached_audio_pids = set()

            self._emit_lifecycle("running")

            while not self._stop_event.is_set():
                now = time.monotonic()
                cfg = self.get_config()

                if self._prev_dry_run is not None and cfg.dry_run != self._prev_dry_run:
                    if cfg.dry_run:
                        self._emit_log(
                            "INFO",
                            "Switched to Dry-Run Mode: restoring active hardware overrides first...",
                        )
                        self.emergency_restore()
                    else:
                        self._emit_log(
                            "INFO",
                            "Switched to LIVE Hardware Control Mode: applying current state...",
                        )
                        self.overlay_ctrl.invalidate_cache()
                        self.powercfg_ctrl.invalidate_cache()
                        self.nvidia_ctrl.invalidate_cache()
                self._prev_dry_run = cfg.dry_run

                if self._prev_gpu_mgmt is True and not cfg.gpu_power_mgmt:
                    self._emit_log("INFO", "GPU Power Management disabled: restoring GPU baselines...")
                    self.powercfg_ctrl.restore_igpu(dry_run=cfg.dry_run)
                    self.nvidia_ctrl.restore(dry_run=cfg.dry_run)
                elif self._prev_gpu_mgmt is False and cfg.gpu_power_mgmt:
                    self.powercfg_ctrl.invalidate_cache()
                    self.nvidia_ctrl.invalidate_cache()
                self._prev_gpu_mgmt = cfg.gpu_power_mgmt

                on_ac, battery_pct = self.power_mon.read()
                cpu_pct = self.cpu_mon.read()
                gpu_3d_pct, gpu_vdec_pct = self.gpu_mon.read()
                idle_sec = self.idle_mon.read_idle_seconds()

                candidate_state = self._determine_raw_state(
                    idle_sec=idle_sec,
                    cpu_pct=cpu_pct,
                    gpu_3d_pct=gpu_3d_pct,
                    gpu_vdec_pct=gpu_vdec_pct,
                    cfg=cfg,
                )
                new_state = self._apply_state_hysteresis(
                    candidate=candidate_state, idle_sec=idle_sec, now=now
                )
                prev_burst = self._cpu_burst_active
                cpu_burst = self._update_cpu_burst(cpu_pct=cpu_pct, now=now)

                if new_state != self._last_state or self._last_rail_ac != on_ac:
                    rail_str = (
                        "AC"
                        if on_ac
                        else f"Battery ({battery_pct}%)" if battery_pct is not None else "Battery"
                    )
                    sub_str = ""
                    if new_state == PowerState.ACTIVE_CPU_RESPONSIVE:
                        sub_str = " • BURST" if cpu_burst else " • LIGHT"
                    self._emit_log(
                        "STATE",
                        f"Transition -> {new_state.value}{sub_str} [{rail_str}] "
                        f"(CPU {cpu_pct:.1f}%, 3D {gpu_3d_pct:.1f}%, VDec {gpu_vdec_pct:.1f}%, Idle {idle_sec:.0f}s)",
                    )
                    self._last_state = new_state
                    self._last_rail_ac = on_ac
                elif new_state == PowerState.ACTIVE_CPU_RESPONSIVE and cpu_burst != prev_burst:
                    mode_lbl = "BURST (>=20% CPU)" if cpu_burst else "LIGHT (<12% CPU)"
                    self._emit_log(
                        "STATE",
                        f"Desktop Load Gate -> {mode_lbl} (CPU {cpu_pct:.1f}%)",
                    )

                overlay_label, nv_label = self._apply_state_controls(
                    state=new_state, on_ac=on_ac, cpu_burst=cpu_burst, cfg=cfg
                )

                eco_interval = (
                    self.ECOQOS_INTERVAL_AC_SEC
                    if (on_ac and new_state != PowerState.IDLE_ECO)
                    else self.ECOQOS_INTERVAL_DC_SEC
                )
                if not cfg.eco_qos_enabled:
                    self.ecoqos_ctrl.tick(enabled=False, audio_pids=set(), dry_run=cfg.dry_run)
                elif (now - self._last_ecoqos_ts) >= eco_interval:
                    self._cached_audio_pids = audio_mon.get_active_audio_pids()
                    self.ecoqos_ctrl.tick(
                        enabled=True,
                        audio_pids=self._cached_audio_pids,
                        dry_run=cfg.dry_run,
                    )
                    self._last_ecoqos_ts = now
                else:
                    self.ecoqos_ctrl.unthrottle_foreground_fast(dry_run=cfg.dry_run)

                poll_sec = self._get_poll_interval(state=new_state, on_ac=on_ac)
                self._emit_telemetry(
                    TelemetrySample(
                        state=new_state,
                        on_ac=on_ac,
                        battery_pct=battery_pct,
                        cpu_pct=cpu_pct,
                        gpu_3d_pct=gpu_3d_pct,
                        gpu_vdec_pct=gpu_vdec_pct,
                        idle_sec=idle_sec,
                        active_audio_pids=len(self._cached_audio_pids),
                        throttled_pids=self.ecoqos_ctrl.active_throttled_count,
                        timer_1ms_active=self.timer_ctrl.is_active,
                        cpu_burst_active=cpu_burst,
                        poll_interval_sec=poll_sec,
                        dry_run=cfg.dry_run,
                        overlay_label=overlay_label,
                        nvidia_limit_label=nv_label,
                    )
                )

                self._stop_event.wait(poll_sec)
        except Exception as exc:
            self._emit_log("ERROR", f"Worker thread error: {exc}")
        finally:
            self._emit_log("INFO", "Stopping daemon and restoring all hardware baselines...")
            self.gpu_mon.close()
            audio_mon.uninit_thread_com()
            self.emergency_restore()
            self._running = False
            on_ac_now, batt_now = self.power_mon.read()
            self._emit_telemetry(
                TelemetrySample(
                    state=PowerState.STOPPED,
                    on_ac=on_ac_now,
                    battery_pct=batt_now,
                    dry_run=self.get_config().dry_run,
                )
            )
            self._emit_log("INFO", "Daemon stopped cleanly. All baselines restored.")
            self._emit_lifecycle("stopped")


# =============================================================================
# 6B. NATIVE ZERO-DEPENDENCY WINDOWS SYSTEM TRAY HOST
# =============================================================================

class Win32SystemTray:
    """
    Native Windows System Tray icon built purely with ctypes (user32/shell32/gdi32).
    Runs its own hidden Win32 window message loop on a background thread so it:
      - Keeps the app accessible next to the clock even when the GUI is hidden
      - Re-registers automatically if Windows Explorer restarts (TaskbarCreated)
      - Catches WM_QUERYENDSESSION / WM_ENDSESSION to restore baselines on shutdown
      - Wakes the hidden Tkinter window when a second instance is launched
    """

    MENU_ID_STATUS = 1000
    MENU_ID_OPEN = 1001
    MENU_ID_TOGGLE = 1002
    MENU_ID_QUIT = 1003

    def __init__(self, ui_queue: queue.Queue, on_shutdown_cb) -> None:
        self._ui_queue = ui_queue
        self._on_shutdown_cb = on_shutdown_cb
        self._lock = threading.Lock()
        self._ready_event = threading.Event()

        self._thread: Optional[threading.Thread] = None
        self._hwnd: int = 0
        self._hinst: int = 0
        self._icon_added = False
        self._is_active = False
        self._msg_taskbar_created = 0

        self._icons: Dict[str, int] = {}
        self._owned_icons: List[int] = []
        self._wnd_proc_cb = None  # Keep strong reference to prevent GC

        # Shared state read by the tray thread under self._lock
        self._mode = "stopped"  # "live", "dry", "stopped"
        self._tooltip = f"{APP_TITLE} - Probing hardware..."
        self._status_line = "Probing hardware..."
        self._is_running = False
        self._can_toggle = False
        self._pending_balloon: Optional[Tuple[str, str]] = None

    @property
    def is_active(self) -> bool:
        return self._is_active

    @staticmethod
    def _create_badge_icon(ring_rgb: Tuple[int, int, int]) -> Optional[int]:
        """Generate a crisp 32x32 BGRA lightning-badge HICON in memory."""
        if not IS_WINDOWS or API.user32 is None or API.gdi32 is None:
            return None

        size = 32
        bg_r, bg_g, bg_b = 15, 23, 42         # Deep slate fill (#0f172a)
        rg_r, rg_g, rg_b = ring_rgb           # Status-colored ring
        bt_r, bt_g, bt_b = 248, 250, 252      # Crisp white bolt (#f8fafc)

        color_buf = bytearray(size * size * 4)
        mask_buf = bytearray(size * 4)  # 32 bits = 4 bytes per row

        cx, cy = 15.5, 15.5
        for y in range(size):
            for x in range(size):
                dx = x - cx
                dy = y - cy
                dist = (dx * dx + dy * dy) ** 0.5
                px_off = (y * size + x) * 4

                if dist > 14.8:
                    # Transparent outside badge; set mask bit = 1
                    mask_buf[y * 4 + (x >> 3)] |= 0x80 >> (x & 7)
                    continue

                # Determine if pixel lies inside the stylized lightning bolt
                in_bolt = False
                if 6 <= y <= 16:
                    t = (y - 6.0) / 10.0
                    if (17.5 - 7.5 * t) <= x <= (19.8 - 2.0 * t):
                        in_bolt = True
                if 15 <= y <= 25:
                    t = (y - 15.0) / 10.0
                    if (14.2 - 2.0 * t) <= x <= (22.0 - 7.5 * t):
                        in_bolt = True

                if dist >= 11.8:
                    r, g, b = rg_r, rg_g, rg_b
                elif in_bolt:
                    r, g, b = bt_r, bt_g, bt_b
                else:
                    r, g, b = bg_r, bg_g, bg_b

                # BGRA byte order
                color_buf[px_off] = b
                color_buf[px_off + 1] = g
                color_buf[px_off + 2] = r
                color_buf[px_off + 3] = 255

        hbm_color = API.gdi32.CreateBitmap(size, size, 1, 32, bytes(color_buf))
        if not hbm_color:
            return None
        hbm_mask = API.gdi32.CreateBitmap(size, size, 1, 1, bytes(mask_buf))
        if not hbm_mask:
            API.gdi32.DeleteObject(hbm_color)
            return None

        try:
            ii = ICONINFO()
            ii.fIcon = True
            ii.xHotspot = 0
            ii.yHotspot = 0
            ii.hbmMask = hbm_mask
            ii.hbmColor = hbm_color
            hicon = API.user32.CreateIconIndirect(ctypes.byref(ii))
            return int(hicon) if hicon else None
        finally:
            API.gdi32.DeleteObject(hbm_color)
            API.gdi32.DeleteObject(hbm_mask)

    def _init_icons(self) -> None:
        fallback = int(API.user32.LoadIconW(None, ctypes.c_void_p(IDI_APPLICATION)) or 0)
        specs = {
            "live": (16, 185, 129),     # Emerald (#10b981)
            "dry": (245, 158, 11),      # Amber (#f59e0b)
            "stopped": (100, 116, 139), # Slate (#64748b)
        }
        for key, rgb in specs.items():
            hicon = self._create_badge_icon(rgb)
            if hicon:
                self._icons[key] = hicon
                self._owned_icons.append(hicon)
            else:
                self._icons[key] = fallback

    def _destroy_icons(self) -> None:
        for hicon in self._owned_icons:
            try:
                API.user32.DestroyIcon(hicon)
            except Exception:
                pass
        self._owned_icons.clear()
        self._icons.clear()

    def start(self) -> bool:
        if not IS_WINDOWS or API.user32 is None or API.shell32 is None:
            return False
        self._ready_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="Win32SystemTrayThread", daemon=True
        )
        self._thread.start()
        self._ready_event.wait(timeout=2.0)
        return self._is_active

    def update_status(
        self,
        tooltip: str,
        mode: str,
        status_line: str,
        is_running: bool,
        can_toggle: bool = True,
    ) -> None:
        changed = False
        with self._lock:
            if (
                tooltip != self._tooltip
                or mode != self._mode
                or status_line != self._status_line
                or is_running != self._is_running
                or can_toggle != self._can_toggle
            ):
                self._tooltip = tooltip
                self._mode = mode
                self._status_line = status_line
                self._is_running = is_running
                self._can_toggle = can_toggle
                changed = True
        if changed and self._hwnd:
            API.user32.PostMessageW(self._hwnd, WM_TRAY_UPDATE, 0, 0)

    def show_balloon(self, title: str, message: str) -> None:
        with self._lock:
            self._pending_balloon = (title, message)
        if self._hwnd:
            API.user32.PostMessageW(self._hwnd, WM_TRAY_UPDATE, 0, 0)

    def stop(self) -> None:
        hwnd = self._hwnd
        if hwnd and IS_WINDOWS and API.user32 is not None:
            try:
                API.user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass
        t = self._thread
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.5)
        self._is_active = False

    def _build_nid(self, include_balloon: bool = True) -> NOTIFYICONDATAW:
        with self._lock:
            mode = self._mode
            tooltip = self._tooltip
            balloon = self._pending_balloon if include_balloon else None
            if include_balloon:
                self._pending_balloon = None

        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = WM_TRAYICON
        nid.hIcon = self._icons.get(mode, self._icons.get("stopped", 0))
        nid.szTip = tooltip[:127]

        if balloon is not None:
            title, body = balloon
            nid.uFlags |= NIF_INFO
            nid.szInfoTitle = title[:63]
            nid.szInfo = body[:255]
            nid.dwInfoFlags = NIIF_INFO | NIIF_NOSOUND
        return nid

    def _add_or_update_icon(self, add: bool) -> bool:
        if not self._hwnd:
            return False
        nid = self._build_nid(include_balloon=not add)
        cmd = NIM_ADD if (add or not self._icon_added) else NIM_MODIFY
        ok = bool(API.shell32.Shell_NotifyIconW(cmd, ctypes.byref(nid)))
        if ok and cmd == NIM_ADD:
            self._icon_added = True
        return ok

    def _remove_icon(self) -> None:
        if self._icon_added and self._hwnd:
            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = self._hwnd
            nid.uID = 1
            try:
                API.shell32.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            except Exception:
                pass
            self._icon_added = False

    def _show_context_menu(self, hwnd: int) -> None:
        with self._lock:
            status_line = self._status_line
            is_running = self._is_running
            can_toggle = self._can_toggle

        hmenu = API.user32.CreatePopupMenu()
        if not hmenu:
            return
        try:
            API.user32.AppendMenuW(
                hmenu, MF_STRING | MF_GRAYED | MF_DISABLED, self.MENU_ID_STATUS, status_line
            )
            API.user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            API.user32.AppendMenuW(hmenu, MF_STRING, self.MENU_ID_OPEN, "Open Dashboard")
            API.user32.SetMenuDefaultItem(hmenu, self.MENU_ID_OPEN, 0)
            if can_toggle:
                toggle_lbl = "Stop Daemon" if is_running else "Start Daemon"
                toggle_flags = MF_STRING
            else:
                toggle_lbl = "Probing Hardware..."
                toggle_flags = MF_STRING | MF_GRAYED | MF_DISABLED
            API.user32.AppendMenuW(hmenu, toggle_flags, self.MENU_ID_TOGGLE, toggle_lbl)
            API.user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            API.user32.AppendMenuW(
                hmenu, MF_STRING, self.MENU_ID_QUIT, "Quit && Restore Baselines"
            )

            pt = wintypes.POINT()
            API.user32.GetCursorPos(ctypes.byref(pt))
            # Per Win32 docs: SetForegroundWindow before & WM_NULL after TrackPopupMenu
            API.user32.SetForegroundWindow(hwnd)
            cmd = API.user32.TrackPopupMenu(
                hmenu,
                TPM_RIGHTBUTTON | TPM_BOTTOMALIGN | TPM_RETURNCMD | TPM_NONOTIFY,
                pt.x,
                pt.y,
                0,
                hwnd,
                None,
            )
            API.user32.PostMessageW(hwnd, WM_NULL, 0, 0)

            if cmd == self.MENU_ID_OPEN:
                self._ui_queue.put(("tray", "open"))
            elif cmd == self.MENU_ID_TOGGLE and can_toggle:
                self._ui_queue.put(("tray", "toggle"))
            elif cmd == self.MENU_ID_QUIT:
                self._ui_queue.put(("tray", "quit"))
        finally:
            API.user32.DestroyMenu(hmenu)

    def _wnd_proc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        try:
            if self._msg_taskbar_created and msg == self._msg_taskbar_created:
                self._icon_added = False
                self._add_or_update_icon(add=True)
                return 0

            if msg == WM_TRAYICON:
                ev = lparam & 0xFFFF
                if ev in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                    self._ui_queue.put(("tray", "open"))
                elif ev == WM_RBUTTONUP:
                    self._show_context_menu(hwnd)
                return 0

            if msg == WM_RESTORE_APP:
                self._ui_queue.put(("tray", "open"))
                return 0

            if msg == WM_TRAY_UPDATE:
                self._add_or_update_icon(add=False)
                return 0

            if msg == WM_QUERYENDSESSION:
                return 1

            if msg == WM_ENDSESSION:
                if wparam != 0:
                    try:
                        self._on_shutdown_cb()
                    except Exception:
                        pass
                    self._ui_queue.put(("tray", "quit"))
                return 0

            if msg == WM_CLOSE:
                self._remove_icon()
                API.user32.DestroyWindow(hwnd)
                return 0

            if msg == WM_DESTROY:
                self._remove_icon()
                API.user32.PostQuitMessage(0)
                return 0
        except Exception:
            pass

        return API.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    def _run_loop(self) -> None:
        try:
            self._hinst = int(API.kernel32.GetModuleHandleW(None) or 0)
            self._msg_taskbar_created = int(
                API.user32.RegisterWindowMessageW("TaskbarCreated") or 0
            )
            self._init_icons()
            self._wnd_proc_cb = WNDPROC(self._wnd_proc)

            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wnd_proc_cb
            wc.hInstance = self._hinst
            wc.lpszClassName = TRAY_HOST_CLASS

            atom = API.user32.RegisterClassExW(ctypes.byref(wc))
            if not atom and ctypes.get_last_error() != ERROR_CLASS_ALREADY_EXISTS:
                return

            hwnd = API.user32.CreateWindowExW(
                0,
                TRAY_HOST_CLASS,
                TRAY_HOST_TITLE,
                0,
                0,
                0,
                0,
                0,
                None,
                None,
                self._hinst,
                None,
            )
            if not hwnd:
                return

            self._hwnd = int(hwnd)
            if not self._add_or_update_icon(add=True):
                API.user32.DestroyWindow(self._hwnd)
                self._hwnd = 0
                return

            self._is_active = True
            self._ready_event.set()

            msg = wintypes.MSG()
            while True:
                res = API.user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if res <= 0:
                    break
                API.user32.TranslateMessage(ctypes.byref(msg))
                API.user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            self._remove_icon()
            self._destroy_icons()
            if self._hinst:
                try:
                    API.user32.UnregisterClassW(TRAY_HOST_CLASS, self._hinst)
                except Exception:
                    pass
            self._hwnd = 0
            self._is_active = False
            self._ready_event.set()


# =============================================================================
# 7. MODERN DPI-AWARE DARK-THEMED TKINTER GUI
# =============================================================================

PALETTE = {
    "bg": "#0f172a",           # Deep Slate background
    "card": "#1e293b",         # Elevated card surface
    "card_alt": "#162033",     # Inset panel surface
    "border": "#334155",       # Crisp subtle border
    "text": "#f8fafc",         # Primary foreground
    "muted": "#94a3b8",        # Secondary label text
    "accent": "#38bdf8",       # Sky blue accent
    "accent_dark": "#0284c7",
    "success": "#10b981",      # Emerald (Idle / Eco / Running)
    "warning": "#f59e0b",      # Amber (GPU-Heavy / Dry-Run)
    "danger": "#ef4444",       # Red (Stop / Error)
    "indigo": "#818cf8",       # Indigo (CPU-Responsive)
    "slate": "#64748b",        # Stopped badge
    "log_bg": "#0b1120",       # Console surface
}

STATE_COLORS = {
    PowerState.STOPPED: PALETTE["slate"],
    PowerState.IDLE_ECO: PALETTE["success"],
    PowerState.ACTIVE_MEDIA: PALETTE["accent"],
    PowerState.ACTIVE_GPU_HEAVY: PALETTE["warning"],
    PowerState.ACTIVE_CPU_RESPONSIVE: PALETTE["indigo"],
}


class PerfDaemonApp:
    """Thread-safe, HiDPI-aware Tkinter desktop interface for the Performance & Efficiency Daemon."""

    def __init__(
        self,
        root: tk.Tk,
        autostart: bool = False,
        start_minimized: bool = False,
        force_dry_run: bool = False,
    ) -> None:
        self.root = root
        self.root.title(APP_TITLE)

        # Scale initial window dimensions cleanly for HiDPI displays (100%-250%)
        dpi_scale = max(1.0, self.root.winfo_fpixels("1i") / 96.0)
        scr_w = self.root.winfo_screenwidth()
        scr_h = self.root.winfo_screenheight()
        win_w = min(int(1060 * dpi_scale), max(820, scr_w - 80))
        win_h = min(int(800 * dpi_scale), max(640, scr_h - 100))
        min_w = min(int(900 * dpi_scale), max(760, scr_w - 100))
        min_h = min(int(680 * dpi_scale), max(560, scr_h - 120))
        self.root.geometry(f"{win_w}x{win_h}")
        self.root.minsize(min_w, min_h)
        self.root.configure(bg=PALETTE["bg"])

        self._dpi_scale = dpi_scale
        self.ui_queue: queue.Queue = queue.Queue()
        self.controller = DaemonController(self.ui_queue)
        self._daemon_state = "stopped"
        self._probe_done = False
        self._closing = False
        self._hidden_to_tray = False
        self._notified_tray_hide = False
        self._autostart_pending = autostart
        self._last_saved_prefs: Optional[Dict[str, Any]] = None

        self.tray = Win32SystemTray(
            ui_queue=self.ui_queue,
            on_shutdown_cb=self.controller.emergency_restore,
        )
        tray_ok = self.tray.start()

        atexit.register(self.controller.emergency_restore)
        atexit.register(self.tray.stop)
        self.root.protocol("WM_DELETE_WINDOW", self._on_window_close_button)

        # Load persisted user preferences (defaults preserve safe Admin/Non-Admin Dry-Run logic)
        saved = load_saved_prefs()
        initial_dry = True if force_dry_run else (not self.controller.hw_profile.is_admin)

        # Tkinter Config Variables (ONLY ever touched on main thread!)
        self.var_dry_run = tk.BooleanVar(value=initial_dry)
        self.var_battery_bias = tk.BooleanVar(value=bool(saved.get("battery_saver_bias", False)))
        self.var_perf_per_watt = tk.BooleanVar(value=bool(saved.get("perf_per_watt_mode", True)))
        self.var_gpu_mgmt = tk.BooleanVar(value=bool(saved.get("gpu_power_mgmt", True)))
        self.var_eco_qos = tk.BooleanVar(value=bool(saved.get("eco_qos_enabled", True)))
        self.var_core_unpark = tk.BooleanVar(value=bool(saved.get("core_unparking", True)))
        self.var_adaptive_timer = tk.BooleanVar(value=bool(saved.get("adaptive_timer", True)))
        self.var_idle_timeout = tk.StringVar(value=str(int(saved.get("idle_timeout_sec", 120))))
        self.var_gpu_threshold = tk.StringVar(value=str(int(saved.get("gpu_heavy_threshold", 35))))

        self._setup_styles()
        self._build_ui()
        self._bind_config_traces()
        self._sync_config_snapshot(persist=False)

        if saved:
            self.controller._emit_log("INFO", f"Loaded saved preferences from {CONFIG_FILENAME}.")
        if tray_ok:
            self.controller._emit_log(
                "INFO",
                "System Tray active: clicking X hides to tray while daemon keeps running.",
            )

        if start_minimized:
            self.root.update_idletasks()
            if tray_ok:
                self._hide_to_tray(show_tip=False)
            else:
                self.root.iconify()

        self._start_hardware_probe()
        self.root.after(120, self._poll_ui_queue)

    def _setup_styles(self) -> None:
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure("TFrame", background=PALETTE["bg"])
        style.configure("Card.TFrame", background=PALETTE["card"])
        style.configure(
            "Title.TLabel",
            background=PALETTE["bg"],
            foreground=PALETTE["text"],
            font=("Segoe UI", 14, "bold"),
        )
        style.configure(
            "SubTitle.TLabel",
            background=PALETTE["bg"],
            foreground=PALETTE["muted"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "CardTitle.TLabel",
            background=PALETTE["card"],
            foreground=PALETTE["accent"],
            font=("Segoe UI", 9, "bold"),
        )
        style.configure(
            "Card.TLabel",
            background=PALETTE["card"],
            foreground=PALETTE["text"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "CardMuted.TLabel",
            background=PALETTE["card"],
            foreground=PALETTE["muted"],
            font=("Segoe UI", 9),
        )
        style.configure(
            "MetricVal.TLabel",
            background=PALETTE["card_alt"],
            foreground=PALETTE["text"],
            font=("Segoe UI", 13, "bold"),
        )
        style.configure(
            "MetricLbl.TLabel",
            background=PALETTE["card_alt"],
            foreground=PALETTE["muted"],
            font=("Segoe UI", 8, "bold"),
        )
        style.configure(
            "Card.TCheckbutton",
            background=PALETTE["card"],
            foreground=PALETTE["text"],
            font=("Segoe UI", 9),
            focuscolor=PALETTE["card"],
        )
        style.map(
            "Card.TCheckbutton",
            background=[("active", PALETTE["card"])],
            foreground=[("active", PALETTE["accent"])],
        )

        for name, color in (
            ("CPU.Horizontal.TProgressbar", PALETTE["indigo"]),
            ("GPU3D.Horizontal.TProgressbar", PALETTE["warning"]),
            ("VDEC.Horizontal.TProgressbar", PALETTE["accent"]),
        ):
            style.configure(
                name,
                troughcolor=PALETTE["bg"],
                background=color,
                bordercolor=PALETTE["border"],
                lightcolor=color,
                darkcolor=color,
                thickness=int(10 * self._dpi_scale),
            )

    def _make_card(self, parent: tk.Widget, title: str) -> tk.Frame:
        outer = tk.Frame(
            parent,
            bg=PALETTE["card"],
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
            padx=12,
            pady=10,
        )
        lbl = ttk.Label(outer, text=title, style="CardTitle.TLabel")
        lbl.pack(anchor="w", pady=(0, 6))
        return outer

    def _build_ui(self) -> None:
        container = tk.Frame(self.root, bg=PALETTE["bg"], padx=14, pady=12)
        container.pack(fill="both", expand=True)

        # --- 1. HEADER BAR ---
        header = tk.Frame(container, bg=PALETTE["bg"])
        header.pack(fill="x", pady=(0, 10))

        badge_col = tk.Frame(header, bg=PALETTE["bg"])
        badge_col.pack(side="right", padx=(10, 0))

        self.btn_quit = tk.Button(
            badge_col,
            text="Quit",
            command=self._on_quit,
            bg=PALETTE["card"],
            fg=PALETTE["muted"],
            activebackground=PALETTE["danger"],
            activeforeground=PALETTE["text"],
            relief="flat",
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=5,
            cursor="hand2",
        )
        self.btn_quit.pack(side="right", padx=(6, 0))

        self.btn_toggle = tk.Button(
            badge_col,
            text="Probing...",
            command=self._on_toggle_daemon,
            state="disabled",
            bg=PALETTE["accent_dark"],
            fg=PALETTE["text"],
            activebackground=PALETTE["accent"],
            activeforeground="#0b1120",
            disabledforeground="#cbd5e1",
            relief="flat",
            font=("Segoe UI", 9, "bold"),
            padx=14,
            pady=6,
            cursor="hand2",
        )
        self.btn_toggle.pack(side="right")

        self.lbl_power_badge = tk.Label(
            badge_col,
            text=" AC POWER ",
            bg=PALETTE["card"],
            fg=PALETTE["text"],
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=4,
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
        )
        self.lbl_power_badge.pack(side="right", padx=(0, 8))

        self.lbl_admin_badge = tk.Label(
            badge_col,
            text=" ADMIN " if self.controller.hw_profile.is_admin else " STANDARD USER ",
            bg=PALETTE["success"] if self.controller.hw_profile.is_admin else PALETTE["warning"],
            fg="#0b1120",
            font=("Segoe UI", 8, "bold"),
            padx=8,
            pady=4,
        )
        self.lbl_admin_badge.pack(side="right", padx=(0, 8))

        title_col = tk.Frame(header, bg=PALETTE["bg"])
        title_col.pack(side="left", fill="x", expand=True)
        ttk.Label(title_col, text="Performance & Efficiency Daemon", style="Title.TLabel").pack(anchor="w")
        ttk.Label(
            title_col,
            text="Universal Windows Laptop Power Orchestrator (Intel • AMD • NVIDIA • ARM64)",
            style="SubTitle.TLabel",
        ).pack(anchor="w")

        # --- 2. TOP ROW: HARDWARE & LIVE TELEMETRY ---
        top_grid = tk.Frame(container, bg=PALETTE["bg"])
        top_grid.pack(fill="x", pady=(0, 10))
        top_grid.columnconfigure(0, weight=5, uniform="top_cards")
        top_grid.columnconfigure(1, weight=6, uniform="top_cards")

        hw_card = self._make_card(top_grid, "DETECTED HARDWARE & BACKENDS")
        hw_card.grid(row=0, column=0, sticky="nsew", padx=(0, 6))

        init_wrap = int(380 * self._dpi_scale)
        self.lbl_hw_cpu = ttk.Label(hw_card, text="CPU: Probing...", style="Card.TLabel", wraplength=init_wrap)
        self.lbl_hw_cpu.pack(anchor="w", pady=1, fill="x")

        self.lbl_hw_gpu = ttk.Label(hw_card, text="GPUs: Probing...", style="Card.TLabel", wraplength=init_wrap)
        self.lbl_hw_gpu.pack(anchor="w", pady=1, fill="x")

        self.lbl_hw_backends = ttk.Label(
            hw_card, text="Backends: Probing...", style="CardMuted.TLabel", wraplength=init_wrap
        )
        self.lbl_hw_backends.pack(anchor="w", pady=(3, 1), fill="x")

        self.lbl_hw_os = ttk.Label(
            hw_card, text="OS Layer: Probing...", style="CardMuted.TLabel", wraplength=init_wrap
        )
        self.lbl_hw_os.pack(anchor="w", pady=1, fill="x")

        def _update_hw_wrap(event):
            w = max(200, event.width - 28)
            for lbl in (self.lbl_hw_cpu, self.lbl_hw_gpu, self.lbl_hw_backends, self.lbl_hw_os):
                lbl.configure(wraplength=w)

        hw_card.bind("<Configure>", _update_hw_wrap)

        tel_card = self._make_card(top_grid, "LIVE STATE & TELEMETRY")
        tel_card.grid(row=0, column=1, sticky="nsew", padx=(6, 0))

        state_row = tk.Frame(tel_card, bg=PALETTE["card"])
        state_row.pack(fill="x", pady=(0, 4))

        self.lbl_state_pill = tk.Label(
            state_row,
            text="  STOPPED  ",
            bg=PALETTE["slate"],
            fg="#0b1120",
            font=("Segoe UI", 9, "bold"),
            padx=10,
            pady=4,
        )
        self.lbl_state_pill.pack(side="left")

        self.lbl_dry_pill = tk.Label(
            state_row,
            text=" DRY-RUN " if self.var_dry_run.get() else " LIVE ",
            bg=PALETTE["warning"] if self.var_dry_run.get() else PALETTE["success"],
            fg="#0b1120",
            font=("Segoe UI", 8, "bold"),
            padx=7,
            pady=4,
        )
        self.lbl_dry_pill.pack(side="left", padx=(8, 0))

        self.lbl_meta = ttk.Label(
            tel_card,
            text="Idle: 0s  |  Audio: 0  |  EcoQoS: 0  |  1ms: OFF  |  Poll: 0.5s",
            style="CardMuted.TLabel",
        )
        self.lbl_meta.pack(anchor="w", pady=(0, 6))

        meters = tk.Frame(tel_card, bg=PALETTE["card"])
        meters.pack(fill="x", pady=(0, 6))
        for i in range(3):
            meters.columnconfigure(i, weight=1, uniform="meters")

        self.lbl_cpu_val, self.bar_cpu = self._build_meter(
            meters, 0, "CPU UTILIZATION", "CPU.Horizontal.TProgressbar"
        )
        self.lbl_3d_val, self.bar_3d = self._build_meter(
            meters, 1, "GPU 3D ENGINE", "GPU3D.Horizontal.TProgressbar"
        )
        self.lbl_vdec_val, self.bar_vdec = self._build_meter(
            meters, 2, "GPU VIDEO DECODE", "VDEC.Horizontal.TProgressbar"
        )

        self.lbl_active_hw = ttk.Label(
            tel_card,
            text="Overlay: N/A   |   NVIDIA TDP: N/A",
            style="CardMuted.TLabel",
        )
        self.lbl_active_hw.pack(anchor="w", pady=(2, 0))

        # --- 3. CONTROLS CARD ---
        ctrl_card = self._make_card(container, "DAEMON CONTROLS & THRESHOLDS (AUTO-SAVED)")
        ctrl_card.pack(fill="x", pady=(0, 10))

        checks_frame = tk.Frame(ctrl_card, bg=PALETTE["card"])
        checks_frame.pack(fill="x", pady=(0, 6))
        for i in range(3):
            checks_frame.columnconfigure(i, weight=1, uniform="checks")

        check_specs = [
            (0, 0, "Dry-Run Mode (Simulate)", self.var_dry_run),
            (0, 1, "Battery-Saver Bias", self.var_battery_bias),
            (0, 2, "GPU Power Mgmt (NV/Intel/AMD)", self.var_gpu_mgmt),
            (1, 0, "Background EcoQoS (>2.5% CPU)", self.var_eco_qos),
            (1, 1, "Core Unparking (Burst / 3D)", self.var_core_unpark),
            (1, 2, "Adaptive 1ms Timer (AC)", self.var_adaptive_timer),
            (2, 0, "Max Perf/Watt Sweet-Spot", self.var_perf_per_watt),
        ]
        for r, c, label, var in check_specs:
            cb = ttk.Checkbutton(checks_frame, text=label, variable=var, style="Card.TCheckbutton")
            cb.grid(row=r, column=c, sticky="w", padx=(0, 8), pady=3)

        self.lbl_ppw_hint = ttk.Label(
            checks_frame,
            text="Targets ~82% GPU TDP, Efficient Boost, Load-Gated Desktop & Adaptive Polling",
            style="CardMuted.TLabel",
        )
        self.lbl_ppw_hint.grid(row=2, column=1, columnspan=2, sticky="w", padx=(0, 8), pady=3)

        thresh_frame = tk.Frame(ctrl_card, bg=PALETTE["card"])
        thresh_frame.pack(fill="x", pady=(4, 0))

        ttk.Label(thresh_frame, text="Idle Timeout (s):", style="Card.TLabel").pack(side="left")
        spin_idle = tk.Spinbox(
            thresh_frame,
            from_=10,
            to=3600,
            increment=10,
            textvariable=self.var_idle_timeout,
            width=7,
            bg=PALETTE["bg"],
            fg=PALETTE["text"],
            insertbackground=PALETTE["text"],
            buttonbackground=PALETTE["border"],
            relief="flat",
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
            font=("Segoe UI", 9),
        )
        spin_idle.pack(side="left", padx=(6, 22))

        ttk.Label(thresh_frame, text="GPU-Heavy 3D Threshold (%):", style="Card.TLabel").pack(side="left")
        spin_gpu = tk.Spinbox(
            thresh_frame,
            from_=10,
            to=95,
            increment=5,
            textvariable=self.var_gpu_threshold,
            width=6,
            bg=PALETTE["bg"],
            fg=PALETTE["text"],
            insertbackground=PALETTE["text"],
            buttonbackground=PALETTE["border"],
            relief="flat",
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
            font=("Segoe UI", 9),
        )
        spin_gpu.pack(side="left", padx=(6, 0))

        # --- 4. SCROLLABLE TIMESTAMPED LOG ---
        log_card = self._make_card(container, "DAEMON ACTIVITY LOG")
        log_card.pack(fill="both", expand=True)

        log_hdr = tk.Frame(log_card, bg=PALETTE["card"])
        log_hdr.place(relx=1.0, y=0, anchor="ne")
        btn_clear = tk.Button(
            log_hdr,
            text="Clear Log",
            command=self._clear_log,
            bg=PALETTE["border"],
            fg=PALETTE["text"],
            activebackground=PALETTE["slate"],
            relief="flat",
            font=("Segoe UI", 8),
            padx=8,
            pady=2,
            cursor="hand2",
        )
        btn_clear.pack()

        self.txt_log = scrolledtext.ScrolledText(
            log_card,
            height=11,
            bg=PALETTE["log_bg"],
            fg=PALETTE["text"],
            insertbackground=PALETTE["text"],
            font=("Consolas", 9),
            relief="flat",
            borderwidth=0,
            state="disabled",
            wrap="word",
        )
        self.txt_log.pack(fill="both", expand=True)

        self.txt_log.tag_config("TIME", foreground="#64748b")
        self.txt_log.tag_config("INFO", foreground="#cbd5e1")
        self.txt_log.tag_config("STATE", foreground="#38bdf8", font=("Consolas", 9, "bold"))
        self.txt_log.tag_config("HW", foreground="#10b981")
        self.txt_log.tag_config("ECOQOS", foreground="#a78bfa")
        self.txt_log.tag_config("DRYRUN", foreground="#fbbf24")
        self.txt_log.tag_config("WARN", foreground="#fb923c")
        self.txt_log.tag_config("ERROR", foreground="#f87171", font=("Consolas", 9, "bold"))

    def _build_meter(
        self, parent: tk.Frame, col: int, title: str, bar_style: str
    ) -> Tuple[ttk.Label, ttk.Progressbar]:
        box = tk.Frame(
            parent,
            bg=PALETTE["card_alt"],
            highlightbackground=PALETTE["border"],
            highlightthickness=1,
            padx=8,
            pady=6,
        )
        pad = (0, 6) if col < 2 else (0, 0)
        box.grid(row=0, column=col, sticky="nsew", padx=pad)

        ttk.Label(box, text=title, style="MetricLbl.TLabel").pack(anchor="w")
        val_lbl = ttk.Label(box, text="0.0%", style="MetricVal.TLabel")
        val_lbl.pack(anchor="w", pady=(1, 4))
        bar = ttk.Progressbar(box, style=bar_style, maximum=100.0, value=0.0, mode="determinate")
        bar.pack(fill="x")
        return val_lbl, bar

    def _bind_config_traces(self) -> None:
        for var in (
            self.var_dry_run,
            self.var_battery_bias,
            self.var_perf_per_watt,
            self.var_gpu_mgmt,
            self.var_eco_qos,
            self.var_core_unpark,
            self.var_adaptive_timer,
            self.var_idle_timeout,
            self.var_gpu_threshold,
        ):
            var.trace_add("write", lambda *_args: self._sync_config_snapshot(persist=True))

    def _sync_config_snapshot(self, persist: bool = True) -> None:
        try:
            idle_val = max(5, min(7200, int(self.var_idle_timeout.get().strip())))
        except ValueError:
            idle_val = 120
        try:
            gpu_val = max(5, min(95, int(self.var_gpu_threshold.get().strip())))
        except ValueError:
            gpu_val = 35

        snap = ConfigSnapshot(
            dry_run=bool(self.var_dry_run.get()),
            battery_saver_bias=bool(self.var_battery_bias.get()),
            perf_per_watt_mode=bool(self.var_perf_per_watt.get()),
            gpu_power_mgmt=bool(self.var_gpu_mgmt.get()),
            eco_qos_enabled=bool(self.var_eco_qos.get()),
            core_unparking=bool(self.var_core_unpark.get()),
            adaptive_timer=bool(self.var_adaptive_timer.get()),
            idle_timeout_sec=idle_val,
            gpu_heavy_threshold=gpu_val,
        )
        self.controller.update_config(snap)

        if snap.dry_run:
            self.lbl_dry_pill.configure(text=" DRY-RUN ", bg=PALETTE["warning"])
        else:
            self.lbl_dry_pill.configure(text=" LIVE ", bg=PALETTE["success"])

        prefs_to_save = {
            "battery_saver_bias": snap.battery_saver_bias,
            "perf_per_watt_mode": snap.perf_per_watt_mode,
            "gpu_power_mgmt": snap.gpu_power_mgmt,
            "eco_qos_enabled": snap.eco_qos_enabled,
            "core_unparking": snap.core_unparking,
            "adaptive_timer": snap.adaptive_timer,
            "idle_timeout_sec": snap.idle_timeout_sec,
            "gpu_heavy_threshold": snap.gpu_heavy_threshold,
        }
        if persist and prefs_to_save != self._last_saved_prefs:
            self._last_saved_prefs = prefs_to_save
            save_prefs(prefs_to_save)
        elif not persist:
            self._last_saved_prefs = prefs_to_save

    def _start_hardware_probe(self) -> None:
        def _probe_worker():
            prof = self.controller.probe_hardware()
            self.ui_queue.put(("hw_profile", prof))

        threading.Thread(target=_probe_worker, daemon=True).start()

    def _apply_hw_profile_to_ui(self, prof: HardwareProfile) -> None:
        self._probe_done = True
        self.lbl_hw_cpu.configure(text=f"CPU: {prof.cpu_name} ({prof.arch})")
        gpu_text = ", ".join(prof.adapters) if prof.adapters else "Generic / WDDM Display Adapter"
        self.lbl_hw_gpu.configure(text=f"GPUs: {gpu_text}")

        backends = []
        if prof.nvidia_gpus:
            for g in prof.nvidia_gpus:
                if g.controllable:
                    backends.append(f"NVIDIA {g.min_limit:.0f}-{g.max_limit:.0f}W")
                else:
                    backends.append("NVIDIA (Read-Only)")
        if prof.intel_gfx_supported:
            backends.append("Intel Graphics")
        if prof.amd_gfx_supported:
            backends.append("AMD PowerPlay")
        if not backends:
            backends.append("OS Overlay Only (ARM64/Universal)")
        self.lbl_hw_backends.configure(text=f"GPU Backends: {' • '.join(backends)}")

        os_parts = [
            f"Overlay: {'OK' if prof.overlay_supported else 'N/A'}",
            f"CPU PowerCfg: {len(prof.cpu_powercfg_keys)}/4",
            f"PDH: {'OK' if prof.pdh_supported else 'N/A'}",
            f"XInput: {prof.xinput_dll or 'N/A'}",
        ]
        self.lbl_hw_os.configure(text=f"OS Telemetry/Control: {' • '.join(os_parts)}")

        on_ac, batt = self.controller.power_mon.read()
        self._update_power_badge(on_ac, batt)

        if self._daemon_state == "stopped":
            self.btn_toggle.configure(
                text="Start Daemon",
                state="normal",
                bg=PALETTE["success"],
                fg="#0b1120",
            )
            if self.tray.is_active:
                self.tray.update_status(
                    tooltip=f"{APP_TITLE} - STOPPED",
                    mode="stopped",
                    status_line="Status: STOPPED",
                    is_running=False,
                    can_toggle=True,
                )
            if self._autostart_pending:
                self._autostart_pending = False
                self.controller._emit_log("INFO", "Auto-start enabled: starting daemon automatically...")
                self._on_toggle_daemon()

    def _update_power_badge(self, on_ac: bool, batt_pct: Optional[int]) -> None:
        if on_ac:
            txt = f" AC ({batt_pct}%) " if batt_pct is not None else " AC POWER "
            self.lbl_power_badge.configure(text=txt, fg=PALETTE["success"])
        else:
            txt = f" BATTERY {batt_pct}% " if batt_pct is not None else " ON BATTERY "
            color = PALETTE["danger"] if (batt_pct is not None and batt_pct <= 20) else PALETTE["warning"]
            self.lbl_power_badge.configure(text=txt, fg=color)

    def _on_toggle_daemon(self) -> None:
        if not self._probe_done:
            return
        if self._daemon_state == "stopped":
            self._daemon_state = "starting"
            self.btn_toggle.configure(
                text="Starting...",
                state="disabled",
                bg=PALETTE["slate"],
                fg=PALETTE["text"],
            )
            self._sync_config_snapshot(persist=False)
            self.controller.start()
        elif self._daemon_state == "running":
            self._daemon_state = "stopping"
            self.btn_toggle.configure(
                text="Restoring...",
                state="disabled",
                bg=PALETTE["slate"],
                fg=PALETTE["text"],
            )
            self.controller.stop_async()

    def _append_log(self, msg: LogMessage) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.insert("end", f"[{msg.timestamp}] ", "TIME")
        self.txt_log.insert("end", f"[{msg.level:<6}] ", msg.level)
        self.txt_log.insert("end", f"{msg.text}\n", msg.level)

        line_count = int(self.txt_log.index("end-1c").split(".")[0])
        if line_count > 1000:
            self.txt_log.delete("1.0", f"{line_count - 1000}.0")

        self.txt_log.see("end")
        self.txt_log.configure(state="disabled")

    def _clear_log(self) -> None:
        self.txt_log.configure(state="normal")
        self.txt_log.delete("1.0", "end")
        self.txt_log.configure(state="disabled")

    def _apply_telemetry_to_ui(self, sample: TelemetrySample) -> None:
        self._update_power_badge(sample.on_ac, sample.battery_pct)

        pill_color = STATE_COLORS.get(sample.state, PALETTE["slate"])
        state_text = sample.state.value
        if sample.state == PowerState.ACTIVE_CPU_RESPONSIVE:
            state_text += " • BURST" if sample.cpu_burst_active else " • LIGHT"
        self.lbl_state_pill.configure(text=f"  {state_text}  ", bg=pill_color)

        self.lbl_cpu_val.configure(text=f"{sample.cpu_pct:.1f}%")
        self.bar_cpu["value"] = sample.cpu_pct

        self.lbl_3d_val.configure(text=f"{sample.gpu_3d_pct:.1f}%")
        self.bar_3d["value"] = sample.gpu_3d_pct

        self.lbl_vdec_val.configure(text=f"{sample.gpu_vdec_pct:.1f}%")
        self.bar_vdec["value"] = sample.gpu_vdec_pct

        timer_str = "ON" if sample.timer_1ms_active else "OFF"
        self.lbl_meta.configure(
            text=(
                f"Idle: {sample.idle_sec:.0f}s  |  Audio: {sample.active_audio_pids}  |  "
                f"EcoQoS: {sample.throttled_pids}  |  1ms: {timer_str}  |  "
                f"Poll: {sample.poll_interval_sec:.1f}s"
            )
        )
        self.lbl_active_hw.configure(
            text=f"Overlay: {sample.overlay_label}   |   NVIDIA TDP: {sample.nvidia_limit_label}"
        )

        # Keep System Tray icon color, tooltip, and context-menu status line in sync
        if self.tray.is_active:
            if sample.state == PowerState.STOPPED:
                tray_mode = "stopped"
                run_flag = False
                tag = "STOPPED"
            else:
                tray_mode = "dry" if sample.dry_run else "live"
                run_flag = True
                tag = "DRY-RUN" if sample.dry_run else "LIVE"
            pwr = "AC" if sample.on_ac else (f"Batt {sample.battery_pct}%" if sample.battery_pct is not None else "Batt")
            tip = (
                f"Efficiency Daemon [{tag}] - {state_text}\n"
                f"{pwr} | CPU {sample.cpu_pct:.0f}% | 3D {sample.gpu_3d_pct:.0f}% | EcoQoS {sample.throttled_pids}"
            )
            menu_status = f"{state_text} [{tag}]"
            self.tray.update_status(
                tooltip=tip,
                mode=tray_mode,
                status_line=menu_status,
                is_running=run_flag,
                can_toggle=self._probe_done,
            )

    def _poll_ui_queue(self) -> None:
        if self._closing:
            return
        try:
            for _ in range(100):
                kind, payload = self.ui_queue.get_nowait()
                if kind == "log":
                    self._append_log(payload)
                elif kind == "telemetry":
                    self._apply_telemetry_to_ui(payload)
                elif kind == "hw_profile":
                    self._apply_hw_profile_to_ui(payload)
                elif kind == "tray":
                    if payload == "open":
                        self.show_window()
                    elif payload == "toggle":
                        if self._probe_done and self._daemon_state in ("stopped", "running"):
                            self._on_toggle_daemon()
                    elif payload == "quit":
                        self._on_quit()
                        return
                elif kind == "lifecycle":
                    if payload == "running":
                        self._daemon_state = "running"
                        self.btn_toggle.configure(
                            text="Stop Daemon",
                            state="normal",
                            bg=PALETTE["danger"],
                            fg=PALETTE["text"],
                        )
                    elif payload == "stopped":
                        self._daemon_state = "stopped"
                        self.btn_toggle.configure(
                            text="Start Daemon",
                            state="normal",
                            bg=PALETTE["success"],
                            fg="#0b1120",
                        )
                        if self.tray.is_active:
                            self.tray.update_status(
                                tooltip=f"{APP_TITLE} - STOPPED",
                                mode="stopped",
                                status_line="Status: STOPPED",
                                is_running=False,
                                can_toggle=self._probe_done,
                            )
        except queue.Empty:
            pass

        self.root.after(120, self._poll_ui_queue)

    def _hide_to_tray(self, show_tip: bool = True) -> None:
        if not self.tray.is_active:
            self.root.iconify()
            return
        self._hidden_to_tray = True
        self.root.withdraw()
        if show_tip and not self._notified_tray_hide:
            self._notified_tray_hide = True
            self.tray.show_balloon(
                APP_TITLE,
                "Running passively in the system tray. Click the icon to reopen, or right-click to Quit & Restore.",
            )

    def show_window(self) -> None:
        if self._closing:
            return
        self._hidden_to_tray = False
        self.root.deiconify()
        try:
            self.root.state("normal")
        except tk.TclError:
            pass
        # Brief topmost pulse guarantees Windows brings the dashboard above maximized apps
        try:
            self.root.attributes("-topmost", True)
            self.root.update_idletasks()
            self.root.attributes("-topmost", False)
        except tk.TclError:
            pass
        self.root.lift()
        self.root.focus_force()

    def _on_window_close_button(self) -> None:
        """Clicking X hides the dashboard to the System Tray so the daemon keeps running."""
        if self.tray.is_active:
            self._hide_to_tray(show_tip=True)
        else:
            self._on_quit()

    def _on_quit(self) -> None:
        if self._closing:
            return
        self._closing = True
        try:
            self.btn_toggle.configure(text="Restoring & Exiting...", state="disabled")
            self.btn_quit.configure(state="disabled")
            self.root.update_idletasks()
        except tk.TclError:
            pass
        self.controller.stop_and_wait(timeout=5.0)
        self.tray.stop()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


# =============================================================================
# 8. ENTRY POINT
# =============================================================================

def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=APP_TITLE)
    parser.add_argument(
        "--autostart",
        action="store_true",
        help="Automatically start the daemon right after hardware probing finishes.",
    )
    parser.add_argument(
        "--minimized",
        action="store_true",
        help="Launch hidden directly in the Windows System Tray for passive background use.",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Force Dry-Run Mode on startup even when running as Administrator.",
    )
    return parser.parse_args(argv)


def main() -> None:
    if not IS_WINDOWS:
        root = tk.Tk()
        root.withdraw()
        messagebox.showerror(
            "Unsupported Platform",
            "Windows Performance & Efficiency Daemon requires Microsoft Windows (Win32/PDH/COM).",
        )
        root.destroy()
        sys.exit(1)

    args = parse_args(sys.argv[1:])

    guard = SingleInstanceGuard(SINGLE_INSTANCE_MUTEX_NAME)
    if not guard.acquire():
        if not guard.focus_existing_window():
            root = tk.Tk()
            root.withdraw()
            messagebox.showinfo(APP_TITLE, "Performance & Efficiency Daemon is already running.")
            root.destroy()
        sys.exit(0)
    atexit.register(guard.release)

    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

    root = tk.Tk()
    PerfDaemonApp(
        root,
        autostart=args.autostart,
        start_minimized=args.minimized,
        force_dry_run=args.dry_run,
    )
    root.mainloop()


if __name__ == "__main__":
    main()