import os
import secrets
import sqlite3
import time
import xml.etree.ElementTree as ET
from urllib.parse import urlencode

import httpx
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse, JSONResponse
from starlette.middleware.sessions import SessionMiddleware

APP_BASE_URL = os.getenv("APP_BASE_URL", "").rstrip("/")
CLIENT_ID = os.getenv("YAHOO_CLIENT_ID", "")
CLIENT_SECRET = os.getenv("YAHOO_CLIENT_SECRET", "")
DB_PATH = os.getenv("DATABASE_PATH", "/var/data/fantasy_gm.sqlite3")

AUTH_URL = "https://api.login.yahoo.com/oauth2/request_auth"
TOKEN_URL = "https://api.login.yahoo.com/oauth2/get_token"
API_BASE = "https://fantasysports.yahooapis.com/fantasy/v2"

app = FastAPI(title="Fantasy GM AI", version="0.1.0")
app.add_middleware(
    SessionMiddleware,
    secret_key=os.getenv("SESSION_SECRET", "development-only-change-me"),
    same_site="lax",
    https_only=True,
)


def db():
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("""
        CREATE TABLE IF NOT EXISTS yahoo_tokens (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            access_token TEXT NOT NULL,
            refresh_token TEXT NOT NULL,
            expires_at REAL NOT NULL,
            token_type TEXT NOT NULL DEFAULT 'Bearer'
        )
    """)
    conn.commit()
    return conn


def save_tokens(token: dict):
    expires_in = int(token.get("expires_in", 3600))
    conn = db()
    conn.execute(
        """INSERT INTO yahoo_tokens (id, access_token, refresh_token, expires_at, token_type)
           VALUES (1, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET
             access_token=excluded.access_token,
             refresh_token=excluded.refresh_token,
             expires_at=excluded.expires_at,
             token_type=excluded.token_type""",
        (
            token["access_token"],
            token.get("refresh_token") or get_refresh_token(),
            time.time() + expires_in - 60,
            token.get("token_type", "Bearer"),
        ),
    )
    conn.commit()
    conn.close()


def get_refresh_token():
    conn = db()
    row = conn.execute("SELECT refresh_token FROM yahoo_tokens WHERE id=1").fetchone()
    conn.close()
    return row["refresh_token"] if row else None


async def access_token():
    conn = db()
    row = conn.execute("SELECT * FROM yahoo_tokens WHERE id=1").fetchone()
    conn.close()
    if not row:
        raise HTTPException(401, "Yahoo account not connected. Visit /auth/yahoo first.")

    if row["expires_at"] > time.time():
        return row["access_token"]

    if not CLIENT_ID or not CLIENT_SECRET:
        raise HTTPException(503, "Yahoo OAuth credentials are not configured.")

    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.post(
            TOKEN_URL,
            data={"grant_type": "refresh_token", "refresh_token": row["refresh_token"]},
            auth=(CLIENT_ID, CLIENT_SECRET),
            headers={"Accept": "application/json"},
        )
    if response.status_code != 200:
        raise HTTPException(401, "Yahoo token refresh failed. Reconnect your Yahoo account.")
    token = response.json()
    save_tokens(token)
    return token["access_token"]


def xml_to_dict(element):
    children = list(element)
    if not children:
        return (element.text or "").strip()
    result = {}
    for child in children:
        value = xml_to_dict(child)
        if child.tag in result:
            if not isinstance(result[child.tag], list):
                result[child.tag] = [result[child.tag]]
            result[child.tag].append(value)
        else:
            result[child.tag] = value
    return result


async def yahoo_get(path: str):
    token = await access_token()
    async with httpx.AsyncClient(timeout=30) as client:
        response = await client.get(
            f"{API_BASE}/{path.lstrip('/')}",
            params={"format": "xml"},
            headers={"Authorization": f"Bearer {token}", "Accept": "application/xml"},
        )
    if response.status_code == 401:
        raise HTTPException(401, "Yahoo rejected the session. Reconnect your Yahoo account.")
    if response.status_code >= 400:
        raise HTTPException(response.status_code, "Yahoo Fantasy API request failed.")
    try:
        root = ET.fromstring(response.text)
        return xml_to_dict(root)
    except ET.ParseError:
        raise HTTPException(502, "Yahoo returned an unreadable response.")


@app.get("/")
async def home():
    return {
        "name": "Fantasy GM AI",
        "status": "backend_online",
        "mode": "read_only",
        "next": "Connect Yahoo at /auth/yahoo",
    }


@app.get("/health")
async def health():
    return {"ok": True, "service": "fantasy-gm-ai"}


@app.get("/auth/yahoo")
async def yahoo_login(request: Request):
    if not CLIENT_ID or not CLIENT_SECRET or not APP_BASE_URL:
        raise HTTPException(503, "Set YAHOO_CLIENT_ID, YAHOO_CLIENT_SECRET and APP_BASE_URL in Render.")
    state = secrets.token_urlsafe(32)
    request.session["oauth_state"] = state
    params = {
        "client_id": CLIENT_ID,
        "redirect_uri": f"{APP_BASE_URL}/auth/yahoo/callback",
        "response_type": "code",
        "language": "en-us",
        "state": state,
    }
    return RedirectResponse(f"{AUTH_URL}?{urlencode(params)}")


@app.get("/auth/yahoo/callback")
async def yahoo_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    expected = request.session.pop("oauth_state", None)
    if error:
        raise HTTPException(400, f"Yahoo authorization was not completed: {error}")
    if not code or not expected or not secrets.compare_digest(state, expected):
        raise HTTPException(400, "Invalid OAuth state or missing authorization code.")
    async with httpx.AsyncClient(timeout=25) as client:
        response = await client.post(
            TOKEN_URL,
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": f"{APP_BASE_URL}/auth/yahoo/callback",
            },
            auth=(CLIENT_ID, CLIENT_SECRET),
            headers={"Accept": "application/json"},
        )
    if response.status_code != 200:
        raise HTTPException(502, "Yahoo token exchange failed. Check the callback URL and app credentials.")
    token = response.json()
    if not token.get("refresh_token"):
        raise HTTPException(502, "Yahoo did not return a refresh token. Please reconnect.")
    save_tokens(token)
    return JSONResponse({
        "connected": True,
        "message": "Yahoo account connected. Fantasy GM AI is using read-only access.",
        "next": "/api/games",
    })


@app.get("/api/status")
async def status():
    conn = db()
    row = conn.execute("SELECT expires_at FROM yahoo_tokens WHERE id=1").fetchone()
    conn.close()
    return {
        "service": "online",
        "yahoo_connected": bool(row),
        "mode": "read_only",
    }


@app.get("/api/games")
async def games():
    return await yahoo_get("users;use_login=1/games")


@app.get("/api/leagues")
async def leagues(game_key: str = "nba"):
    if game_key not in {"nba", "nfl", "mlb", "nhl"}:
        raise HTTPException(400, "game_key must be nba, nfl, mlb, or nhl.")
    return await yahoo_get(f"users;use_login=1/games;game_keys={game_key}/leagues")


@app.get("/api/league/{league_key}")
async def league(league_key: str):
    if not league_key or "/" in league_key or not league_key.endswith(tuple(f".l.{i}" for i in range(10))):
        # Yahoo league keys usually end in .l.<numeric id>; allow numeric IDs below.
        parts = league_key.split(".l.")
        if len(parts) != 2 or not parts[1].isdigit():
            raise HTTPException(400, "Use a Yahoo league key such as nba.l.12345.")
    return await yahoo_get(f"league/{league_key};out=settings,standings,teams")


@app.get("/api/league/{league_key}/scoreboard")
async def scoreboard(league_key: str):
    parts = league_key.split(".l.")
    if len(parts) != 2 or not parts[1].isdigit():
        raise HTTPException(400, "Use a Yahoo league key such as nba.l.12345.")
    return await yahoo_get(f"league/{league_key}/scoreboard")


@app.get("/api/league/{league_key}/teams/{team_key}/roster")
async def roster(league_key: str, team_key: str):
    if "/" in league_key or "/" in team_key:
        raise HTTPException(400, "Invalid Yahoo key.")
    return await yahoo_get(f"team/{team_key}/roster")
