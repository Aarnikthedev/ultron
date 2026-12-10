"""
Ultron server - multi-user edition
==================================
Anyone can sign up for an account. Each account only ever sees and
controls the computers it personally paired (via a device key file -
see agent.py). There is no way for one account to reach another
account's devices.

Run locally:
    pip install -r requirements.txt
    python server.py
Then open dashboard.html in a browser and point it at this server's address.

Deploy (see README.md) to get a public URL so others can sign up.
"""

import os
import secrets
import sqlite3
import time
import json
from contextlib import contextmanager
from typing import Optional

from fastapi import FastAPI, WebSocket, WebSocketDisconnect, HTTPException, Depends, Header
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from passlib.hash import bcrypt
from jose import jwt

DB_PATH = os.environ.get("ULTRON_DB", "ultron.db")
JWT_SECRET = os.environ.get("ULTRON_JWT_SECRET", secrets.token_hex(32))
SESSION_HOURS = 24
PUBLIC_WS_URL = os.environ.get("ULTRON_WS_URL", "ws://localhost:8000/agent")

app = FastAPI(title="Ultron Server")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])

connections: dict = {}        # device_key -> live websocket
pending_results: dict = {}    # request_id -> result payload


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------
@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with db() as c:
        c.execute("""CREATE TABLE IF NOT EXISTS users(
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            username TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            created_at REAL NOT NULL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS devices(
            device_key TEXT PRIMARY KEY,
            user_id INTEGER NOT NULL,
            nickname TEXT NOT NULL,
            name TEXT, os TEXT,
            status TEXT DEFAULT 'awaiting first connection',
            last_seen REAL,
            FOREIGN KEY(user_id) REFERENCES users(id))""")


init_db()


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------
class SignupBody(BaseModel):
    username: str
    password: str


class LoginBody(BaseModel):
    username: str
    password: str


def make_token(user_id: int, username: str) -> str:
    return jwt.encode(
        {"sub": str(user_id), "username": username, "exp": time.time() + SESSION_HOURS * 3600},
        JWT_SECRET, algorithm="HS256",
    )


def require_user(authorization: str = Header(default="")) -> int:
    if not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing session token")
    try:
        payload = jwt.decode(authorization.removeprefix("Bearer "), JWT_SECRET, algorithms=["HS256"])
    except Exception:
        raise HTTPException(401, "Invalid or expired session - please sign in again")
    return int(payload["sub"])

@app.get("/")
def serve_html():
    # Replace 'index.html' with the path to your HTML file
    return FileResponse("dashboard.html")

@app.post("/signup")
def signup(body: SignupBody):
    if len(body.username) < 3 or len(body.password) < 8:
        raise HTTPException(400, "Username needs 3+ characters and password needs 8+ characters")
    with db() as c:
        existing = c.execute("SELECT id FROM users WHERE username=?", (body.username,)).fetchone()
        if existing:
            raise HTTPException(409, "That username is taken")
        cur = c.execute(
            "INSERT INTO users(username, password_hash, created_at) VALUES (?,?,?)",
            (body.username, bcrypt.hash(body.password), time.time()),
        )
        user_id = cur.lastrowid
    return {"token": make_token(user_id, body.username)}


@app.post("/login")
def login(body: LoginBody):
    with db() as c:
        row = c.execute("SELECT * FROM users WHERE username=?", (body.username,)).fetchone()
    if not row or not bcrypt.verify(body.password, row["password_hash"]):
        raise HTTPException(401, "Wrong username or password")
    return {"token": make_token(row["id"], row["username"])}


# ---------------------------------------------------------------------------
# Devices (scoped per user)
# ---------------------------------------------------------------------------
@app.post("/devices/new-key")
def new_device_key(nickname: str, user_id: int = Depends(require_user)):
    device_key = secrets.token_urlsafe(32)
    with db() as c:
        c.execute(
            "INSERT INTO devices(device_key, user_id, nickname) VALUES (?,?,?)",
            (device_key, user_id, nickname),
        )
    key_file = json.dumps({"device_key": device_key, "server": PUBLIC_WS_URL})
    return {"device_key": device_key, "key_file": key_file}


@app.get("/devices")
def list_devices(user_id: int = Depends(require_user)):
    with db() as c:
        rows = c.execute("SELECT * FROM devices WHERE user_id=?", (user_id,)).fetchall()
    return [dict(r) for r in rows]


@app.delete("/devices/{device_key}")
def unpair(device_key: str, user_id: int = Depends(require_user)):
    with db() as c:
        row = c.execute("SELECT * FROM devices WHERE device_key=? AND user_id=?", (device_key, user_id)).fetchone()
        if not row:
            raise HTTPException(404, "Device not found")
        c.execute("DELETE FROM devices WHERE device_key=?", (device_key,))
    connections.pop(device_key, None)
    return {"ok": True}


# ---------------------------------------------------------------------------
# Agent connection - the computer connects OUT, no inbound ports needed
# ---------------------------------------------------------------------------
@app.websocket("/agent")
async def agent_socket(ws: WebSocket, device_key: str):
    with db() as c:
        row = c.execute("SELECT * FROM devices WHERE device_key=?", (device_key,)).fetchone()
    if not row:
        await ws.close(code=4003)  # unknown or unpaired key
        return

    await ws.accept()
    connections[device_key] = ws
    with db() as c:
        c.execute("UPDATE devices SET status='online', last_seen=? WHERE device_key=?", (time.time(), device_key))

    try:
        hello = await ws.receive_json()
        with db() as c:
            c.execute("UPDATE devices SET name=?, os=? WHERE device_key=?",
                      (hello.get("name"), hello.get("os"), device_key))

        while True:
            msg = await ws.receive_json()
            if "request_id" in msg:
                pending_results[msg["request_id"]] = msg["result"]
    except WebSocketDisconnect:
        with db() as c:
            c.execute("UPDATE devices SET status='offline' WHERE device_key=?", (device_key,))
        connections.pop(device_key, None)


# ---------------------------------------------------------------------------
# Dashboard -> device commands
# ---------------------------------------------------------------------------
class CommandBody(BaseModel):
    device_key: str
    action: str   # "shutdown" | "restart" | "lock" | "screenshot" | "processes" | "list_files"
    args: Optional[dict] = None


@app.post("/command")
async def send_command(body: CommandBody, user_id: int = Depends(require_user)):
    with db() as c:
        row = c.execute("SELECT * FROM devices WHERE device_key=? AND user_id=?",
                         (body.device_key, user_id)).fetchone()
    if not row:
        raise HTTPException(404, "You don't have a device with that key")

    ws = connections.get(body.device_key)
    if not ws:
        raise HTTPException(409, "That computer is not currently connected")

    request_id = secrets.token_hex(8)
    await ws.send_json({"request_id": request_id, "action": body.action, "args": body.args or {}})

    for _ in range(100):
        if request_id in pending_results:
            return pending_results.pop(request_id)
        time.sleep(0.1)
    raise HTTPException(504, "Device did not respond in time")


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
