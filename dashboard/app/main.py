import asyncio
import ipaddress
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal
from urllib.parse import quote

import httpx
import websockets
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator
from starlette.concurrency import run_in_threadpool

from . import discovery
from .auth import COOKIE, MAX_AGE, Auth
from .store import Store, faces_enabled, faces_support, write_frigate_config
from .tapo import ACTIONS, SWITCHES, TapoClient, TapoError

logging.basicConfig(level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("dashboard")

DATA = Path(os.environ.get("DATA_DIR", "/data"))
FRIGATE_CONFIG = Path(os.environ.get("FRIGATE_CONFIG", "/frigate/config.yml"))
FRIGATE = os.environ.get("FRIGATE_URL", "http://frigate:5000")
GO2RTC = os.environ.get("GO2RTC_URL", "http://frigate:1984")
LAN_SUBNET = os.environ.get("LAN_SUBNET", "192.168.1.0/24")
STATIC = Path(__file__).parent / "static"
CLIPS = DATA / "clips"
MAX_CACHED_CLIPS = 20
SYNC_SECONDS = 20
# Frigate salva a pezzi di 10 s: prima di allora il clip sarebbe tronco.
CLIP_SETTLE_SECONDS = 15

EVENT_ID = re.compile(r"^[0-9.]+-[A-Za-z0-9]+$")
PUBLIC = {"/", "/healthz", "/api/login", "/manifest.webmanifest"}

password = os.environ.get("DASHBOARD_PASSWORD", "")
if len(password) < 8:
    raise SystemExit("DASHBOARD_PASSWORD mancante o più corta di 8 caratteri")

auth = Auth(password, DATA / "secret")
store = Store(DATA / "cameras.json")
clients: dict[str, TapoClient] = {}
clip_lock = asyncio.Lock()
config_lock = asyncio.Lock()
sync_lock = asyncio.Lock()


@asynccontextmanager
async def lifespan(app: FastAPI):
    write_frigate_config(FRIGATE_CONFIG, store.cameras, store.settings)
    CLIPS.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(timeout=15, trust_env=False) as client:
        app.state.http = client
        task = asyncio.create_task(sync_loop())
        yield
        task.cancel()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    if path not in PUBLIC and not path.startswith("/static/"):
        if not auth.valid(request.cookies.get(COOKIE)):
            return JSONResponse({"detail": "Accesso richiesto"}, 401)
    # Un sito esterno non può aggiungere questa intestazione: blocca il CSRF.
    if request.method not in ("GET", "HEAD") and request.headers.get("x-c210") != "1":
        return JSONResponse({"detail": "Richiesta non valida"}, 403)
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    if path.startswith("/static/") or path == "/":
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.exception_handler(TapoError)
async def tapo_error(_: Request, exc: TapoError):
    return JSONResponse({"detail": str(exc)}, 502)


@app.exception_handler(httpx.HTTPError)
async def upstream_error(_: Request, exc: httpx.HTTPError):
    return JSONResponse({"detail": "Frigate non risponde: potrebbe essere in riavvio."}, 503)


# --- Accesso -----------------------------------------------------------------


class Login(BaseModel):
    password: str = Field(max_length=200)


@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.post("/api/login")
async def login(body: Login, request: Request, response: Response):
    if auth.locked():
        raise HTTPException(429, "Troppi tentativi: aspetta un minuto.")
    token = auth.login(body.password)
    if token is None:
        raise HTTPException(401, "Password errata")
    https = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    response.set_cookie(
        COOKIE, token, max_age=MAX_AGE, httponly=True, samesite="strict", secure=https
    )
    return {"ok": True}


@app.post("/api/logout")
async def logout(response: Response):
    response.delete_cookie(COOKIE)
    return {"ok": True}


# --- Telecamere --------------------------------------------------------------


def valid_host(value: str) -> str:
    ip = ipaddress.ip_address(value.strip())
    if ip.version != 4 or not ip.is_private or ip.is_loopback or ip.is_link_local:
        raise ValueError("Serve un indirizzo IP della rete di casa")
    return str(ip)


def no_control_chars(value: str | None) -> str | None:
    if value and not value.isprintable():
        raise ValueError("Caratteri non ammessi")
    return value


class CameraIn(BaseModel):
    name: str = Field(min_length=1, max_length=40)
    host: str
    user: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=64)
    cloud_password: str = Field("", max_length=128)

    _host = field_validator("host")(valid_host)
    _text = field_validator("name", "user", "password", "cloud_password")(no_control_chars)


class CameraEdit(BaseModel):
    """I campi lasciati vuoti non cambiano."""

    name: str | None = Field(None, max_length=40)
    host: str | None = None
    user: str | None = Field(None, max_length=64)
    password: str | None = Field(None, max_length=64)
    cloud_password: str | None = Field(None, max_length=128)

    @field_validator("host")
    @classmethod
    def _host(cls, value):
        return valid_host(value) if value else None

    _text = field_validator("name", "user", "password", "cloud_password")(no_control_chars)


def camera(cam_id: str) -> dict:
    cam = store.get(cam_id)
    if cam is None:
        raise HTTPException(404, "Telecamera non trovata")
    return cam


def tapo(cam_id: str) -> TapoClient:
    cam = camera(cam_id)
    if cam_id not in clients:
        clients[cam_id] = TapoClient(dict(cam))
    return clients[cam_id]


def public(cam: dict) -> dict:
    return {
        "id": cam["id"],
        "name": cam["name"],
        "host": cam["host"],
        "user": cam["user"],
        "has_cloud_password": bool(cam.get("cloud_password")),
        "active": cam.get("active", True),
        "capture": cam.get("capture", "both"),
    }


async def apply_config() -> bool:
    """Scrive la config e riavvia Frigate. False se Frigate non ha risposto."""
    async with config_lock:
        await run_in_threadpool(
            write_frigate_config, FRIGATE_CONFIG, store.cameras, store.settings
        )
        try:
            r = await app.state.http.post(f"{FRIGATE}/api/restart")
            return r.is_success
        except httpx.HTTPError:
            log.warning("Riavvio di Frigate non riuscito")
            return False


# --- Attivazione e cattura ---------------------------------------------------


def wanted_features(cam: dict) -> dict[str, bool]:
    active, capture = cam.get("active", True), cam.get("capture", "both")
    return {
        "detect": active,
        "recordings": active and capture in ("video", "both"),
        "snapshots": active and capture in ("photo", "both"),
    }


async def sync_frigate() -> bool:
    """Porta Frigate allo stato scelto, senza riavviarlo. False se non risponde."""
    async with sync_lock:
        try:
            r = await app.state.http.get(f"{FRIGATE}/api/config", timeout=5)
            r.raise_for_status()
            current = r.json()["cameras"]
            complete = True
            for cam in list(store.cameras):
                if cam["id"] not in current:  # Frigate si sta ancora riavviando
                    complete = False
                    continue
                now = current[cam["id"]]
                sections = {"detect": "detect", "recordings": "record", "snapshots": "snapshots"}
                for feature, value in wanted_features(cam).items():
                    if now[sections[feature]]["enabled"] == value:
                        continue
                    r = await app.state.http.put(
                        f"{FRIGATE}/api/camera/{cam['id']}/set/{feature}",
                        json={"value": "ON" if value else "OFF"},
                    )
                    r.raise_for_status()
            return complete
        except (httpx.HTTPError, ValueError, KeyError):
            return False


async def sync_loop():
    """Recupera i cambi fatti mentre Frigate era spento o in riavvio."""
    while True:
        try:
            await sync_frigate()
        except Exception:
            log.exception("Sincronizzazione con Frigate non riuscita")
        await asyncio.sleep(SYNC_SECONDS)


async def set_active(cams: list[dict], value: bool) -> dict:
    """Attiva: scopre l'obiettivo e salva. Disattiva: non salva e lo oscura."""
    for cam in cams:
        store.update(cam["id"], {"active": value})
    synced = await sync_frigate()

    async def lens(cam: dict) -> str | None:
        try:
            await run_in_threadpool(tapo(cam["id"]).switch, "privacy", not value)
        except TapoError:
            return cam["name"]
        return None

    results = await asyncio.gather(*(lens(c) for c in cams))
    return {"synced": synced, "lens_failed": [name for name in results if name]}


@app.get("/api/cameras")
async def list_cameras():
    return [public(c) for c in store.cameras]


@app.get("/api/discover")
async def discover():
    try:
        found = await discovery.scan(LAN_SUBNET)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    known = {c["host"] for c in store.cameras}
    return {"subnet": LAN_SUBNET, "found": [ip for ip in found if ip not in known]}


@app.post("/api/cameras")
async def add_camera(body: CameraIn):
    if any(c["host"] == body.host for c in store.cameras):
        raise HTTPException(409, "Questa telecamera è già presente")
    if problem := await discovery.check_rtsp(body.host, body.user, body.password):
        raise HTTPException(400, problem)
    cam = store.add(body.model_dump())
    return {"camera": public(cam), "restarted": await apply_config()}


@app.patch("/api/cameras/{cam_id}")
async def edit_camera(cam_id: str, body: CameraEdit):
    cam = camera(cam_id)
    changes = {k: v for k, v in body.model_dump().items() if v}
    merged = {**cam, **changes}
    if any(c["host"] == merged["host"] and c["id"] != cam_id for c in store.cameras):
        raise HTTPException(409, "Un'altra telecamera usa già questo IP")
    if {"host", "user", "password"} & changes.keys():
        if problem := await discovery.check_rtsp(
            merged["host"], merged["user"], merged["password"]
        ):
            raise HTTPException(400, problem)
    store.update(cam_id, changes)
    clients.pop(cam_id, None)
    restarted = await apply_config() if changes.keys() - {"cloud_password"} else True
    return {"camera": public(camera(cam_id)), "restarted": restarted}


@app.delete("/api/cameras/{cam_id}")
async def delete_camera(cam_id: str):
    camera(cam_id)
    store.remove(cam_id)
    clients.pop(cam_id, None)
    return {"restarted": await apply_config()}


# --- Comandi -----------------------------------------------------------------


class Switch(BaseModel):
    value: bool


class Night(BaseModel):
    mode: Literal["auto", "on", "off"]


class Move(BaseModel):
    direction: Literal["left", "right", "up", "down"]
    degrees: int = Field(10, ge=1, le=90)


class Preset(BaseModel):
    op: Literal["go", "save", "delete"]
    value: str = Field(min_length=1, max_length=32)


@app.get("/api/cameras/{cam_id}/state")
async def state(cam_id: str):
    return await run_in_threadpool(tapo(cam_id).state)


@app.post("/api/cameras/{cam_id}/switch/{key}")
async def switch(cam_id: str, key: str, body: Switch):
    if key not in SWITCHES:
        raise HTTPException(404)
    await run_in_threadpool(tapo(cam_id).switch, key, body.value)
    if key == "privacy" and body.value:
        # Con l'obiettivo coperto non può salvare nulla: risulta disattivata.
        store.update(cam_id, {"active": False})
        await sync_frigate()
    return {"ok": True}


@app.post("/api/cameras/{cam_id}/night")
async def night(cam_id: str, body: Night):
    await run_in_threadpool(tapo(cam_id).night, body.mode)
    return {"ok": True}


@app.post("/api/cameras/{cam_id}/move")
async def move(cam_id: str, body: Move):
    await run_in_threadpool(tapo(cam_id).move, body.direction, body.degrees)
    return {"ok": True}


@app.post("/api/cameras/{cam_id}/preset")
async def preset(cam_id: str, body: Preset):
    await run_in_threadpool(tapo(cam_id).preset, body.op, body.value)
    return {"ok": True}


@app.post("/api/cameras/{cam_id}/action/{name}")
async def action(cam_id: str, name: str):
    if name not in ACTIONS:
        raise HTTPException(404)
    await run_in_threadpool(tapo(cam_id).action, name)
    return {"ok": True}


class Capture(BaseModel):
    mode: Literal["photo", "video", "both"]


@app.post("/api/active")
async def active_all(body: Switch):
    return await set_active(list(store.cameras), body.value)


@app.post("/api/cameras/{cam_id}/active")
async def active_one(cam_id: str, body: Switch):
    return await set_active([camera(cam_id)], body.value)


@app.post("/api/cameras/{cam_id}/capture")
async def capture(cam_id: str, body: Capture):
    camera(cam_id)
    store.update(cam_id, {"capture": body.mode})
    return {"synced": await sync_frigate()}


@app.post("/api/cameras/{cam_id}/record")
async def record_now(cam_id: str):
    """Salva subito 30 secondi di video tra gli eventi."""
    if not wanted_features(camera(cam_id))["recordings"]:
        raise HTTPException(409, "Attiva la telecamera e scegli Video oppure Foto e video.")
    r = await app.state.http.post(
        f"{FRIGATE}/api/events/{cam_id}/manuale/create", json={"duration": 30}
    )
    r.raise_for_status()
    return {"ok": True}


# --- Immagini, eventi e sistema (da Frigate) ---------------------------------


async def frigate_image(path: str, params: dict | None = None) -> Response:
    r = await app.state.http.get(f"{FRIGATE}{path}", params=params)
    if not r.is_success:
        raise HTTPException(404, "Immagine non disponibile")
    return Response(
        r.content,
        media_type=r.headers.get("content-type", "image/jpeg"),
        headers={"Cache-Control": "no-store"},
    )


@app.get("/api/cameras/{cam_id}/latest.jpg")
async def latest(cam_id: str):
    camera(cam_id)
    return await frigate_image(f"/api/{cam_id}/latest.jpg", {"height": 360})


@app.get("/api/cameras/{cam_id}/snapshot.jpg")
async def snapshot(cam_id: str):
    camera(cam_id)
    r = await app.state.http.get(f"{GO2RTC}/api/frame.jpeg", params={"src": cam_id})
    if not r.is_success:
        raise HTTPException(503, "Foto non disponibile")
    return Response(
        r.content,
        media_type="image/jpeg",
        headers={"Content-Disposition": f'attachment; filename="{cam_id}.jpg"'},
    )


def event_id(value: str) -> str:
    if not EVENT_ID.match(value):
        raise HTTPException(404)
    return value


@app.get("/api/events")
async def events(camera: str = "", before: float | None = None, limit: int = 24):
    params: dict = {"limit": max(1, min(limit, 100)), "include_thumbnails": 0}
    if camera:
        if store.get(camera) is None:
            raise HTTPException(404, "Telecamera non trovata")
        params["cameras"] = camera
    if before:
        params["before"] = before
    r = await app.state.http.get(f"{FRIGATE}/api/events", params=params)
    r.raise_for_status()
    keys = ("id", "camera", "label", "start_time", "end_time", "has_clip", "has_snapshot", "sub_label")
    return [{k: e.get(k) for k in keys} for e in r.json()]


@app.get("/api/events/{eid}/thumbnail.jpg")
async def thumbnail(eid: str):
    return await frigate_image(f"/api/events/{event_id(eid)}/thumbnail.jpg")


@app.get("/api/events/{eid}/photo.jpg")
async def photo(eid: str):
    return await frigate_image(f"/api/events/{event_id(eid)}/snapshot.jpg", {"bbox": 0})


def prune_clips() -> None:
    old = sorted(CLIPS.glob("*.mp4"), key=lambda p: p.stat().st_mtime, reverse=True)
    for path in old[MAX_CACHED_CLIPS:]:
        path.unlink(missing_ok=True)


@app.get("/api/events/{eid}/clip.mp4")
async def clip(eid: str, download: bool = False):
    """Scarica il clip per intero: Safari su iPhone richiede le richieste Range."""
    path = CLIPS / f"{event_id(eid)}.mp4"
    async with clip_lock:
        if not path.exists():
            info = await app.state.http.get(f"{FRIGATE}/api/events/{eid}")
            if not info.is_success:
                raise HTTPException(404, "Evento non trovato")
            end = info.json().get("end_time")
            if end is None or end + CLIP_SETTLE_SECONDS > time.time():
                raise HTTPException(409, "Evento ancora in corso: riprova tra poco.")
            tmp = path.with_suffix(".part")
            url = f"{FRIGATE}/api/events/{eid}/clip.mp4"
            async with app.state.http.stream("GET", url, timeout=120) as r:
                if not r.is_success:
                    raise HTTPException(404, "Clip non disponibile")
                with tmp.open("wb") as f:
                    async for chunk in r.aiter_bytes():
                        f.write(chunk)
            if tmp.stat().st_size == 0:
                tmp.unlink()
                raise HTTPException(404, "Clip non disponibile")
            tmp.replace(path)
            prune_clips()
    return FileResponse(
        path,
        media_type="video/mp4",
        filename=f"{eid}.mp4",
        content_disposition_type="attachment" if download else "inline",
    )


class SettingsIn(BaseModel):
    event_days: int = Field(ge=1, le=365)
    continuous_days: int = Field(ge=0, le=90)
    faces: bool


@app.get("/api/system")
async def system():
    result = {
        "settings": {**store.settings, "faces": faces_enabled(store.settings)},
        "faces_support": faces_support(),
        "online": False,
    }
    try:
        r = await app.state.http.get(f"{FRIGATE}/api/stats", timeout=5)
        r.raise_for_status()
        stats = r.json()
    except (httpx.HTTPError, ValueError):
        return result
    service = stats.get("service", {})
    disk = service.get("storage", {}).get("/media/frigate/recordings", {})
    cpu = stats.get("cpu_usages", {}).get("frigate.full_system", {})
    result.update(
        online=True,
        version=service.get("version"),
        disk_used=disk.get("used"),
        disk_total=disk.get("total"),
        cpu=cpu.get("cpu"),
        memory=cpu.get("mem"),
        fps={k: v.get("camera_fps", 0) for k, v in stats.get("cameras", {}).items()},
    )
    return result


@app.put("/api/settings")
async def save_settings(body: SettingsIn):
    if body.faces and faces_support() == "no":
        raise HTTPException(400, "Questo processore non supporta il riconoscimento dei volti (manca AVX2).")
    store.set_settings(body.model_dump())
    return {"restarted": await apply_config()}


# --- Volti -------------------------------------------------------------------

FACE_NAME = re.compile(r"^[^\W_][\w' -]{0,29}$")
MAX_PHOTO = 15 * 1024 * 1024


def face_url(name: str, action: str) -> str:
    if not FACE_NAME.match(name) or name.strip().lower() == "train":
        raise HTTPException(400, "Nome non valido: usa solo lettere, numeri e spazi.")
    return f"{FRIGATE}/api/faces/{quote(name.strip(), safe='')}/{action}"


async def known_faces() -> dict[str, list[str]]:
    r = await app.state.http.get(f"{FRIGATE}/api/faces")
    r.raise_for_status()
    # "train" contiene i volti visti ma non ancora assegnati.
    return {name: files for name, files in r.json().items() if name != "train"}


@app.get("/api/faces")
async def list_faces():
    faces = await known_faces()
    return [{"name": n, "photos": len(f)} for n, f in sorted(faces.items())]


@app.post("/api/faces/{name}")
async def add_face(name: str, request: Request):
    """Riceve una foto (JPEG, PNG o WebP) come corpo della richiesta."""
    url = face_url(name, "register")
    photo = bytearray()
    async for chunk in request.stream():
        photo += chunk
        if len(photo) > MAX_PHOTO:
            raise HTTPException(413, "Foto troppo grande (massimo 15 MB).")
    if not (photo.startswith((b"\xff\xd8", b"\x89PNG")) or photo[8:12] == b"WEBP"):
        raise HTTPException(400, "Formato non supportato: usa una foto JPEG o PNG.")
    r = await app.state.http.post(url, files={"file": ("foto", bytes(photo))}, timeout=60)
    if not r.is_success:
        if "No face" in r.text:
            raise HTTPException(400, "Nessun volto trovato: usa una foto nitida e frontale.")
        if "not enabled" in r.text:
            raise HTTPException(409, "Attiva prima il riconoscimento dei volti.")
        raise HTTPException(502, "Frigate non ha accettato la foto. Riprova tra un minuto.")
    return {"ok": True}


@app.delete("/api/faces/{name}")
async def delete_face(name: str):
    url = face_url(name, "delete")
    files = (await known_faces()).get(name)
    if files is None:
        raise HTTPException(404, "Persona non trovata")
    r = await app.state.http.post(url, json={"ids": files})
    r.raise_for_status()
    return {"ok": True}


@app.post("/api/restart")
async def restart():
    return {"restarted": await apply_config()}


# --- Video in diretta (da go2rtc) --------------------------------------------


@app.get("/live/video-rtc.js")
async def player_js():
    r = await app.state.http.get(f"{GO2RTC}/video-rtc.js")
    r.raise_for_status()
    return Response(r.content, media_type="text/javascript")


@app.get("/live/api/hls/{name}")
async def hls(name: str, request: Request):
    if name not in {"playlist.m3u8", "init.mp4", "segment.m4s", "segment.ts"}:
        raise HTTPException(404)
    params = {k: request.query_params[k] for k in ("id", "n") if k in request.query_params}
    r = await app.state.http.get(f"{GO2RTC}/api/hls/{name}", params=params)
    return Response(r.content, r.status_code, media_type=r.headers.get("content-type"))


@app.websocket("/live/api/ws")
async def live(ws: WebSocket, src: str):
    if not auth.valid(ws.cookies.get(COOKIE)) or store.get(src.removesuffix("_sub")) is None:
        await ws.close(4401)
        return
    await ws.accept()
    url = f"{GO2RTC.replace('http', 'ws', 1)}/api/ws?src={src}"
    try:
        async with websockets.connect(url, max_size=None, proxy=None) as upstream:

            async def to_browser():
                async for message in upstream:
                    if isinstance(message, bytes):
                        await ws.send_bytes(message)
                    else:
                        await ws.send_text(message)

            async def to_go2rtc():
                while True:
                    message = await ws.receive()
                    if message["type"] == "websocket.disconnect":
                        return
                    if message.get("text") is not None:
                        await upstream.send(message["text"])

            tasks = [asyncio.create_task(to_browser()), asyncio.create_task(to_go2rtc())]
            _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
    except (OSError, websockets.WebSocketException, WebSocketDisconnect):
        pass
    try:
        await ws.close()
    except (RuntimeError, WebSocketDisconnect):
        pass  # già chiuso dal browser


# --- Pagina ------------------------------------------------------------------


@app.get("/")
async def index():
    return FileResponse(STATIC / "index.html")


@app.get("/manifest.webmanifest")
async def manifest():
    return FileResponse(STATIC / "manifest.webmanifest", media_type="application/manifest+json")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
