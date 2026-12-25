"""Telecamere e impostazioni su disco, e generazione della config di Frigate."""

import json
import os
import platform
import re
import threading
import unicodedata
from pathlib import Path
from urllib.parse import quote

import yaml

# faces: None = decide faces_support()
DEFAULT_SETTINGS = {"event_days": 14, "continuous_days": 0, "faces": None}
RESERVED_IDS = {"birdseye"}


def write_private(path: Path, text: str) -> None:
    """Scrittura atomica, leggibile solo dal proprietario (contiene password)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def faces_support(machine: str | None = None, cpuinfo: str | None = None) -> str:
    """Riconoscimento volti su questo processore: "yes", "experimental" o "no".

    Su Intel/AMD senza AVX2 Frigate va in crash. La guida di Frigate non garantisce
    i processori ARM (Raspberry): lì si attiva solo a mano.
    """
    machine = (machine or platform.machine()).lower()
    if machine in ("aarch64", "arm64"):
        return "experimental"
    if cpuinfo is None:
        try:
            cpuinfo = Path("/proc/cpuinfo").read_text()
        except OSError:
            cpuinfo = ""
    return "yes" if "avx2" in cpuinfo.split() else "no"


def faces_enabled(settings: dict) -> bool:
    support = faces_support()
    if settings["faces"] is None:
        return support == "yes"
    return settings["faces"] and support != "no"


def slugify(name: str) -> str:
    ascii_name = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", ascii_name.lower()).strip("_") or "telecamera"


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.lock = threading.RLock()
        self.data = {"cameras": [], "settings": dict(DEFAULT_SETTINGS)}
        if path.exists():
            loaded = json.loads(path.read_text())
            self.data["cameras"] = loaded["cameras"]
            self.data["settings"].update(loaded["settings"])

    def _save(self) -> None:
        write_private(self.path, json.dumps(self.data, indent=2, ensure_ascii=False))

    @property
    def cameras(self) -> list[dict]:
        return self.data["cameras"]

    @property
    def settings(self) -> dict:
        return self.data["settings"]

    def get(self, cam_id: str) -> dict | None:
        return next((c for c in self.cameras if c["id"] == cam_id), None)

    def add(self, cam: dict) -> dict:
        with self.lock:
            base = slugify(cam["name"])
            taken = {c["id"] for c in self.cameras} | RESERVED_IDS
            # Gli stream secondari si chiamano "<id>_sub": evita collisioni.
            taken |= {f"{i}_sub" for i in taken}
            cam_id, n = base, 2
            while cam_id in taken or f"{cam_id}_sub" in taken:
                cam_id, n = f"{base}_{n}", n + 1
            cam = {"id": cam_id, **cam}
            self.cameras.append(cam)
            self._save()
            return cam

    def update(self, cam_id: str, changes: dict) -> None:
        with self.lock:
            self.get(cam_id).update(changes)
            self._save()

    def remove(self, cam_id: str) -> None:
        with self.lock:
            self.data["cameras"] = [c for c in self.cameras if c["id"] != cam_id]
            self._save()

    def set_settings(self, changes: dict) -> None:
        with self.lock:
            self.settings.update(changes)
            self._save()


def _streams(cam: dict) -> dict:
    base = f"rtsp://{quote(cam['user'], safe='')}:{quote(cam['password'], safe='')}@{cam['host']}:554"
    cid = cam["id"]
    # La Tapo manda audio G.711: la versione AAC serve ai browser.
    return {
        cid: [f"{base}/stream1", f"ffmpeg:{cid}#audio=aac"],
        f"{cid}_sub": [f"{base}/stream2"],
    }


def _camera(cam: dict) -> dict:
    local = "rtsp://127.0.0.1:8554/"
    return {
        "friendly_name": cam["name"],
        "ffmpeg": {
            "output_args": {"record": "preset-record-generic-audio-aac"},
            "inputs": [
                {
                    "path": local + cam["id"],
                    "input_args": "preset-rtsp-restream",
                    "roles": ["record"],
                },
                {
                    "path": f"{local}{cam['id']}_sub",
                    "input_args": "preset-rtsp-restream",
                    "roles": ["detect"],
                },
            ],
        },
    }


def build_config(existing: dict | None, cameras: list[dict], settings: dict) -> dict:
    """Aggiorna solo le parti gestite: zone, maschere ecc. fatte in Frigate restano."""
    cfg = dict(existing or {})
    if not cfg:
        cfg = {
            "mqtt": {"enabled": False},
            "detectors": {"ov": {"type": "openvino", "device": "CPU"}},
            "model": {
                "width": 300,
                "height": 300,
                "input_tensor": "nhwc",
                "input_pixel_format": "bgr",
                "path": "/openvino-model/ssdlite_mobilenet_v2.xml",
                "labelmap_path": "/openvino-model/coco_91cl_bkgr.txt",
            },
            "detect": {"enabled": True, "width": 640, "height": 360, "fps": 5},
            "objects": {"track": ["person", "car", "dog", "cat"]},
            "version": "0.18-0",
        }

    record = dict(cfg.get("record") or {})
    record["enabled"] = True
    record["continuous"] = {"days": settings["continuous_days"]}
    for kind in ("alerts", "detections"):
        section = dict(record.get(kind) or {})
        section["retain"] = {**(section.get("retain") or {}), "days": settings["event_days"]}
        record[kind] = section
    cfg["record"] = record
    snapshots = dict(cfg.get("snapshots") or {})
    snapshots["enabled"] = True
    snapshots["retain"] = {**(snapshots.get("retain") or {}), "default": settings["event_days"]}
    cfg["snapshots"] = snapshots

    cfg["face_recognition"] = {
        **(cfg.get("face_recognition") or {}),
        "enabled": faces_enabled(settings),
    }

    streams: dict = {}
    for cam in cameras:
        streams.update(_streams(cam))
    cfg["go2rtc"] = {**(cfg.get("go2rtc") or {}), "streams": streams}

    old = cfg.get("cameras") or {}
    cfg["cameras"] = {c["id"]: {**(old.get(c["id"]) or {}), **_camera(c)} for c in cameras}
    return cfg


def write_frigate_config(path: Path, cameras: list[dict], settings: dict) -> None:
    existing = yaml.safe_load(path.read_text()) if path.exists() else None
    cfg = build_config(existing, cameras, settings)
    write_private(path, yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True))
