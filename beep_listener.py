#!/usr/bin/env python3
"""Ring this Mac whenever the beep-counter goes above 0.

With -w/--wifi-mode it doesn't talk to the server at all: it rings once each
time the Wi-Fi disconnects (for any reason), then re-arms when it reconnects.

While running it keeps the Mac awake (even on battery with the lid closed) and
turns on Low Power Mode. Both settings are put back when it exits, including
after kill -9, by a small root watchdog started at launch.

Usage: .venv/bin/python beep_listener.py [-n/--not-loud] [-w/--wifi-mode] [--url URL] [--key KEY]
"""

import argparse
import asyncio
import json
import os
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Callable

import websockets
from dotenv import dotenv_values

DEFAULT_URL = "https://8063.proxy.tanjim.org"
RINGTONES = "/System/Library/PrivateFrameworks/ToneLibrary.framework/Versions/A/Resources/Ringtones"
DEFAULT_SOUND = f"{RINGTONES}/Alarm.m4r"
FALLBACK_SOUND = "/System/Library/Sounds/Sosumi.aiff"
RING_SECONDS = 10
GAP_SECONDS = 3
WIFI_POLL_SECONDS = 1
WIFI_DEBOUNCE_SECONDS = 3  # ignore blips shorter than this (e.g. roaming between access points)


class Fatal(Exception):
    pass


def log(msg: str) -> None:
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# ---------------------------------------------------------------- power


def _pmset_value(text: str, key: str) -> str:
    m = re.search(rf"^\s*{key}\s+(\d+)", text, re.MULTILINE | re.IGNORECASE)
    return m.group(1) if m else "0"


def keep_awake_on_low_power() -> subprocess.Popen:
    """Disable sleep + enable Low Power Mode; returns the caffeinate process."""
    custom = subprocess.run(["pmset", "-g", "custom"], capture_output=True, text=True).stdout
    battery, _, ac = custom.partition("AC Power:")
    orig_lpm_batt = _pmset_value(battery, "lowpowermode")
    orig_lpm_ac = _pmset_value(ac, "lowpowermode")
    orig_sleep_disabled = _pmset_value(
        subprocess.run(["pmset", "-g"], capture_output=True, text=True).stdout, "SleepDisabled"
    )
    restore = (
        f"pmset -b lowpowermode {orig_lpm_batt}; pmset -c lowpowermode {orig_lpm_ac}; "
        f"pmset -a disablesleep {orig_sleep_disabled}"
    )
    # One sudo call (asks for your password): apply the settings, then leave a root
    # watchdog in the background that restores them once this process is gone,
    # however it dies. It ignores ^C/TERM/HUP so it outlives us.
    script = (
        "pmset -a lowpowermode 1 && pmset -a disablesleep 1 || exit 1; "
        f"( trap '' INT TERM HUP; while kill -0 {os.getpid()} 2>/dev/null; do sleep 1; done; {restore} ) "
        "</dev/null >/dev/null 2>&1 &"
    )
    log("Need sudo to change power settings (Low Power Mode, disable sleep).")
    if subprocess.run(["sudo", "sh", "-c", script]).returncode != 0:
        raise Fatal("could not change power settings")
    log("Low Power Mode on, sleep disabled (lid closed is fine).")
    # Also hold a normal no-sleep assertion; -w makes it exit when we do, even on kill -9.
    return subprocess.Popen(["caffeinate", "-imsu", "-w", str(os.getpid())])


# ---------------------------------------------------------------- server


def check_key(base_url: str, key: str) -> None:
    """Fail fast on a bad key; over the proxy a WS auth failure only shows up as 'Backend error'."""
    req = urllib.request.Request(f"{base_url}/read", headers={"X-API-Key": key})
    try:
        urllib.request.urlopen(req, timeout=15).close()
    except urllib.error.HTTPError as e:
        if e.code in (401, 403):
            raise Fatal("server rejected the API key") from e
        log(f"Key check got HTTP {e.code}; continuing anyway")
    except OSError as e:
        log(f"Server not reachable yet ({e}); will keep retrying")


def clear_counter(base_url: str, key: str) -> int:
    req = urllib.request.Request(f"{base_url}/clear", method="POST", headers={"X-API-Key": key})
    with urllib.request.urlopen(req, timeout=15) as resp:
        return int(json.load(resp)["state"])


async def listen(ws_url: str, key: str, pending: asyncio.Event) -> None:
    delay = 1
    while True:
        try:
            async with websockets.connect(
                ws_url, additional_headers={"X-API-Key": key}, ping_interval=20, ping_timeout=20
            ) as ws:
                log(f"Connected to {ws_url}")
                async for raw in ws:
                    delay = 1  # only reset once the backend actually talks (a proxy may accept then drop us)
                    msg = json.loads(raw)
                    if msg.get("state", 0) > 0:
                        pending.set()
            log("Connection closed")
        except websockets.exceptions.InvalidStatus as e:
            if e.response.status_code in (401, 403):
                raise Fatal("server rejected the API key") from e
            log(f"Connection failed: {e}")
        except (OSError, websockets.exceptions.WebSocketException, json.JSONDecodeError) as e:
            log(f"Connection lost: {e!r}")
        log(f"Reconnecting in {delay}s")
        await asyncio.sleep(delay)
        delay = min(delay * 2, 30)


# ---------------------------------------------------------------- ringing


async def play_for(sound: str, seconds: float) -> None:
    """Play sound for exactly `seconds`, looping it if it is shorter."""
    loop = asyncio.get_running_loop()
    end = loop.time() + seconds
    while (left := end - loop.time()) > 0.05:
        proc = await asyncio.create_subprocess_exec("afplay", "-t", f"{left:.2f}", sound)
        try:
            await proc.wait()
        finally:
            if proc.returncode is None:
                proc.kill()


class Ringer:
    def __init__(self, sound: str, loud: bool) -> None:
        self.sound = sound
        self.loud = loud
        self.last_ring_end = float("-inf")

    async def ring(self, count: int) -> None:
        loop = asyncio.get_running_loop()
        if self.loud:
            subprocess.run(["osascript", "-e", "set volume output volume 100 without output muted"])
        for i in range(count):
            # Keep the 3s gap even between batches (e.g. a /store that arrived mid-ring).
            await asyncio.sleep(max(0.0, self.last_ring_end + GAP_SECONDS - loop.time()))
            log(f"Ring {i + 1}/{count}")
            await play_for(self.sound, RING_SECONDS)
            self.last_ring_end = loop.time()


async def server_ringer(base_url: str, key: str, ringer: Ringer, pending: asyncio.Event) -> None:
    while True:
        await pending.wait()
        pending.clear()
        try:
            # /clear returns the old value atomically, so no store is lost or double-counted.
            count = await asyncio.to_thread(clear_counter, base_url, key)
        except Exception as e:
            log(f"Could not clear the counter ({e!r}); retrying in 5s")
            await asyncio.sleep(5)
            pending.set()
            continue
        if count <= 0:
            continue
        log(f"Counter was {count}: ringing {count} time(s)")
        await ringer.ring(count)


# ---------------------------------------------------------------- wifi


def wifi_interface() -> str:
    out = subprocess.run(["networksetup", "-listallhardwareports"], capture_output=True, text=True).stdout
    m = re.search(r"Hardware Port: Wi-Fi\s*\nDevice: (\S+)", out)
    if not m:
        raise Fatal("no Wi-Fi interface found")
    return m.group(1)


def wifi_connected(iface: str) -> bool:
    """Connected = link up and an IPv4 address assigned (no sudo needed)."""
    query = f"show State:/Network/Interface/{iface}/Link\nshow State:/Network/Interface/{iface}/IPv4\n"
    out = subprocess.run(["scutil"], input=query, capture_output=True, text=True).stdout
    return "Active : TRUE" in out and "Addresses" in out


async def wifi_watch(is_connected: Callable[[], bool], ringer: Ringer) -> None:
    """Ring once per disconnect; re-arm only after Wi-Fi comes back."""
    loop = asyncio.get_running_loop()
    armed = await asyncio.to_thread(is_connected)
    log("Wi-Fi connected; will ring once if it disconnects." if armed else "Wi-Fi not connected; waiting for it to connect.")
    down_since: float | None = None
    while True:
        await asyncio.sleep(WIFI_POLL_SECONDS)
        if await asyncio.to_thread(is_connected):
            down_since = None
            if not armed:
                armed = True
                log("Wi-Fi connected; armed again.")
            continue
        if not armed:
            continue
        if down_since is None:
            down_since = loop.time()
        elif loop.time() - down_since >= WIFI_DEBOUNCE_SECONDS:
            armed = False
            log("Wi-Fi disconnected: ringing")
            await ringer.ring(1)


# ---------------------------------------------------------------- main


def load_key(cli_key: str | None) -> str:
    if cli_key:
        return cli_key
    if env := os.getenv("BEEP_API_KEY"):
        return env
    keys = dotenv_values(Path(__file__).with_name(".env")).get("API_KEYS") or ""
    key = next((k.strip() for k in keys.split(",") if k.strip()), None)
    if not key:
        raise Fatal("no API key: pass --key, set BEEP_API_KEY, or put API_KEYS in .env")
    return key


async def run(args: argparse.Namespace) -> None:
    sound = args.sound or (DEFAULT_SOUND if os.path.exists(DEFAULT_SOUND) else FALLBACK_SOUND)
    ringer = Ringer(sound, args.loud)
    if args.wifi_mode:
        iface = wifi_interface()
        job = lambda _: wifi_watch(lambda: wifi_connected(iface), ringer)  # noqa: E731
        what = f"Watching Wi-Fi ({iface})"
    else:
        key = load_key(args.key)
        base_url = args.url.rstrip("/")
        ws_url = re.sub(r"^http", "ws", base_url) + "/ws"
        await asyncio.to_thread(check_key, base_url, key)
        job = lambda pending: asyncio.gather(  # noqa: E731
            listen(ws_url, key, pending), server_ringer(base_url, key, ringer, pending)
        )
        what = "Listening"

    loop = asyncio.get_running_loop()
    main_task = asyncio.current_task()
    assert main_task is not None
    for sig in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        loop.add_signal_handler(sig, main_task.cancel)

    caffeinate = None if args.no_power else keep_awake_on_low_power()
    log(f"{what} (sound: {Path(sound).name}, {'not loud' if not args.loud else 'volume 100%'}). ^C to stop.")
    try:
        await job(asyncio.Event())
    except asyncio.CancelledError:
        log("Stopping")
    finally:
        if caffeinate:
            caffeinate.terminate()


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-n", "--not-loud", dest="loud", action="store_false", help="don't set the volume to 100%%")
    p.add_argument(
        "-w", "--wifi-mode", action="store_true",
        help="don't use the server; ring once whenever the Wi-Fi disconnects",
    )
    p.add_argument("--url", default=DEFAULT_URL, help=f"server base URL (default {DEFAULT_URL})")
    p.add_argument("--key", help="API key (default: BEEP_API_KEY or the first key in .env)")
    p.add_argument("--sound", help=f"sound file to play (default {Path(DEFAULT_SOUND).name})")
    p.add_argument("--no-power", action="store_true", help="leave sleep/Low Power Mode alone (no sudo)")
    args = p.parse_args()
    try:
        asyncio.run(run(args))
    except Fatal as e:
        sys.exit(f"error: {e}")
    if not args.no_power:
        log("Exited; the watchdog restores the power settings within a second.")


if __name__ == "__main__":
    main()
