"""
Ultron agent
============
Runs on a computer you own. Reads ultron_key.json (placed next to this
script, downloaded from your dashboard), connects OUT to your server,
and carries out commands sent from the dashboard.

Install:
    pip install websockets psutil pillow --break-system-packages
    (Windows screenshots need: pip install pillow)
    (macOS/Linux screenshots use the OS's own screenshot tool instead of Pillow.ImageGrab)

Run:
    python agent.py
"""

import asyncio
import json
import os
import platform
import socket
import subprocess
import sys
import base64
import io

import websockets
import psutil

KEY_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "ultron_key.json")


def load_key():
    if not os.path.exists(KEY_FILE):
        print(f"Missing {KEY_FILE}. Download it from your Ultron dashboard "
              f"('Generate device key') and place it next to this script.")
        sys.exit(1)
    with open(KEY_FILE) as f:
        return json.load(f)


def take_screenshot() -> str:
    """Returns a base64 PNG string."""
    system = platform.system()
    if system == "Windows":
        from PIL import ImageGrab
        img = ImageGrab.grab()
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode()
    elif system == "Darwin":
        path = "/tmp/ultron_shot.png"
        subprocess.run(["screencapture", "-x", path], check=True)
        with open(path, "rb") as f:
            data = f.read()
        os.remove(path)
        return base64.b64encode(data).decode()
    else:  # Linux
        path = "/tmp/ultron_shot.png"
        subprocess.run(["import", "-window", "root", path], check=True)  # ImageMagick
        with open(path, "rb") as f:
            data = f.read()
        os.remove(path)
        return base64.b64encode(data).decode()


def list_processes():
    out = []
    for p in psutil.process_iter(["pid", "name", "cpu_percent", "memory_info"]):
        info = p.info
        out.append({
            "pid": info["pid"],
            "name": info["name"],
            "cpu": info["cpu_percent"],
            "mem_mb": round((info["memory_info"].rss if info["memory_info"] else 0) / 1e6, 1),
        })
    return out


def list_files(path: str):
    path = path or os.path.expanduser("~")
    entries = []
    for name in os.listdir(path):
        full = os.path.join(path, name)
        entries.append({
            "name": name,
            "is_dir": os.path.isdir(full),
            "size": os.path.getsize(full) if os.path.isfile(full) else None,
        })
    return {"path": path, "entries": entries}


def run_action(action: str, args: dict):
    system = platform.system()

    if action == "shutdown":
        if system == "Windows":
            subprocess.run(["shutdown", "/s", "/t", "0"])
        else:
            subprocess.run(["shutdown", "-h", "now"])
        return {"ok": True}

    if action == "restart":
        if system == "Windows":
            subprocess.run(["shutdown", "/r", "/t", "0"])
        else:
            subprocess.run(["shutdown", "-r", "now"])
        return {"ok": True}

    if action == "lock":
        if system == "Windows":
            subprocess.run(["rundll32.exe", "user32.dll,LockWorkStation"])
        elif system == "Darwin":
            subprocess.run(["pmset", "displaysleepnow"])
        else:
            subprocess.run(["loginctl", "lock-session"])
        return {"ok": True}

    if action == "screenshot":
        return {"ok": True, "image_base64": take_screenshot()}

    if action == "processes":
        return {"ok": True, "processes": list_processes()}

    if action == "list_files":
        return {"ok": True, **list_files(args.get("path"))}

    return {"ok": False, "error": f"Unknown action: {action}"}


async def main():
    key_data = load_key()
    device_key = key_data["device_key"]
    server = key_data["server"]  # e.g. ws://your-server:8000/agent
    uri = f"{server}?device_key={device_key}"

    while True:
        try:
            async with websockets.connect(uri) as ws:
                await ws.send(json.dumps({
                    "name": socket.gethostname(),
                    "os": f"{platform.system()} {platform.release()}",
                }))
                print("Connected to Ultron server. Waiting for commands...")

                async for raw in ws:
                    msg = json.loads(raw)
                    result = run_action(msg["action"], msg.get("args", {}))
                    await ws.send(json.dumps({
                        "request_id": msg["request_id"],
                        "result": result,
                    }))
        except Exception as e:
            print(f"Disconnected ({e}). Retrying in 5s...")
            await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
