"""Comandi locali alle telecamere Tapo (niente cloud) tramite pytapo."""

import logging
import threading
import time

log = logging.getLogger("tapo")

# Le Tapo si bloccano dopo troppi login sbagliati: dopo un errore si aspetta.
AUTH_BACKOFF = 300
ERROR_BACKOFF = 15


class TapoError(Exception):
    pass


def _friendly(exc: Exception) -> tuple[str, int]:
    text = str(exc)
    if "Suspension" in text or "BLOCKED" in text:
        return "Telecamera bloccata per troppi tentativi di accesso: riprova più tardi.", 1800
    if "Invalid auth" in text or "-40211" in text:
        return (
            "Accesso ai comandi rifiutato: aggiungi (o correggi) la password dell'account "
            "TP-Link nelle impostazioni della telecamera.",
            AUTH_BACKOFF,
        )
    if "MOTOR_LOCKED_ROTOR" in text or "-64304" in text:
        return "Fine corsa raggiunto.", 0
    return "La telecamera non risponde ai comandi.", ERROR_BACKOFF


def _on(value) -> bool:
    return value["enabled"] == "on"


READERS = {
    "privacy": lambda c: _on(c.getPrivacyMode()),
    "led": lambda c: _on(c.getLED()),
    "motion": lambda c: _on(c.getMotionDetection()),
    "autotrack": lambda c: _on(c.getAutoTrackTarget()),
    "alarm": lambda c: _on(c.getAlarm()),
    "night": lambda c: c.getDayNightMode(),
    "presets": lambda c: c.getPresets(),
}

SWITCHES = {
    "privacy": lambda c, v: c.setPrivacyMode(v),
    "led": lambda c, v: c.setLEDEnabled(v),
    "motion": lambda c, v: c.setMotionDetection(v),
    "autotrack": lambda c, v: c.setAutoTrackTarget(v),
    "alarm": lambda c, v: c.setAlarm(v),
}

MOVES = {"left": (-1, 0), "right": (1, 0), "up": (0, 1), "down": (0, -1)}

ACTIONS = {
    "siren_on": lambda c: c.startManualAlarm(),
    "siren_off": lambda c: c.stopManualAlarm(),
    "reboot": lambda c: c.reboot(),
    "calibrate": lambda c: c.calibrateMotor(),
}


def _connect(cam: dict):
    from pytapo import Tapo

    cloud = cam.get("cloud_password") or ""
    if cloud:
        return Tapo(cam["host"], "admin", cloud, cloudPassword=cloud, printWarnInformation=False)
    return Tapo(cam["host"], cam["user"], cam["password"], printWarnInformation=False)


class TapoClient:
    """Una sessione per telecamera, usata da un thread alla volta."""

    def __init__(self, cam: dict, connect=_connect):
        self.cam = cam
        self._connect = connect
        self._client = None
        self._lock = threading.Lock()
        self._blocked_until = 0.0
        self._blocked_reason = ""

    def _run(self, fn):
        with self._lock:
            if self._client is None and time.monotonic() < self._blocked_until:
                raise TapoError(self._blocked_reason)
            try:
                if self._client is None:
                    self._client = self._connect(self.cam)
                return fn(self._client)
            except Exception as exc:
                message, backoff = _friendly(exc)
                # Solo il tipo: il testo di pytapo potrebbe contenere dati di accesso.
                log.warning("%s: %s (%s)", self.cam["id"], message, type(exc).__name__)
                if backoff:
                    self._client = None
                    self._blocked_until = time.monotonic() + backoff
                    self._blocked_reason = message
                raise TapoError(message) from None

    def state(self) -> dict:
        def read_all(client) -> dict:
            result, last_error = {}, None
            for key, reader in READERS.items():
                try:
                    result[key] = reader(client)
                except Exception as exc:  # funzione assente su questo modello/firmware
                    result[key], last_error = None, exc
            if last_error and all(v is None for v in result.values()):
                raise last_error
            return result

        return self._run(read_all)

    def switch(self, key: str, value: bool) -> None:
        self._run(lambda c: SWITCHES[key](c, value))

    def night(self, mode: str) -> None:
        self._run(lambda c: c.setDayNightMode(mode))

    def move(self, direction: str, degrees: int) -> None:
        x, y = MOVES[direction]
        self._run(lambda c: c.moveMotor(x * degrees, y * degrees))

    def action(self, name: str) -> None:
        self._run(ACTIONS[name])

    def preset(self, op: str, value: str) -> None:
        method = {"go": "setPreset", "save": "savePreset", "delete": "deletePreset"}[op]
        self._run(lambda c: getattr(c, method)(value))
