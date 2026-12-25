import asyncio
import hashlib
import importlib
import re

import pytest
import yaml
from fastapi.testclient import TestClient

from app import discovery, tapo
from app.store import Store, build_config

PW = "password-di-prova"
HDR = {"X-C210": "1"}
CAM = {"name": "Città à 1", "host": "192.168.1.50", "user": "casa", "password": "p@ss/{x}"}


@pytest.fixture
def main(tmp_path, monkeypatch):
    monkeypatch.setenv("DASHBOARD_PASSWORD", PW)
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    monkeypatch.setenv("FRIGATE_CONFIG", str(tmp_path / "f" / "config.yml"))
    monkeypatch.setenv("FRIGATE_URL", "http://127.0.0.1:9")
    monkeypatch.setenv("GO2RTC_URL", "http://127.0.0.1:9")
    import app.main

    return importlib.reload(app.main)


@pytest.fixture
def client(main):
    with TestClient(main.app) as c:
        yield c


def login(client):
    assert client.post("/api/login", json={"password": PW}, headers=HDR).status_code == 200


def test_tutto_richiede_accesso(main, client):
    for route in main.app.routes:
        path = getattr(route, "path", "")
        if path in main.PUBLIC or path == "/static" or not getattr(route, "methods", None):
            continue
        url = re.sub(r"{\w+}", "x", path)
        for method in route.methods - {"HEAD"}:
            assert client.request(method, url, headers=HDR).status_code == 401, (method, path)


def test_websocket_richiede_accesso(client):
    with pytest.raises(Exception):
        with client.websocket_connect("/live/api/ws?src=x"):
            pass


def test_csrf_e_blocco_tentativi(client):
    assert client.post("/api/login", json={"password": PW}).status_code == 403
    codes = [
        client.post("/api/login", json={"password": "no"}, headers=HDR).status_code
        for _ in range(6)
    ]
    assert codes == [401] * 5 + [429]


def test_token_falsi(main):
    good = main.auth.login(PW)
    assert main.auth.valid(good)
    for bad in (None, "", "x", "9999999999.abc", "9999999999.é", "²." + good, good[:-1]):
        assert not main.auth.valid(bad)


def test_ciclo_telecamera(main, client, monkeypatch):
    async def ok(*_):
        return None

    monkeypatch.setattr(discovery, "check_rtsp", ok)
    login(client)
    r = client.post("/api/cameras", json=CAM, headers=HDR)
    assert r.status_code == 200
    assert r.json()["restarted"] is False  # Frigate finto, spento
    assert CAM["password"] not in r.text
    cam_id = r.json()["camera"]["id"]
    assert cam_id == "citta_a_1"
    assert client.post("/api/cameras", json=CAM, headers=HDR).status_code == 409

    cfg = yaml.safe_load(main.FRIGATE_CONFIG.read_text())
    assert cfg["go2rtc"]["streams"][cam_id][0] == (
        "rtsp://casa:p%40ss%2F%7Bx%7D@192.168.1.50:554/stream1"
    )
    assert main.FRIGATE_CONFIG.stat().st_mode & 0o077 == 0

    client.patch(f"/api/cameras/{cam_id}", json={"name": "Nuovo", "password": ""}, headers=HDR)
    assert main.store.get(cam_id)["name"] == "Nuovo"
    assert main.store.get(cam_id)["password"] == CAM["password"]
    assert client.delete(f"/api/cameras/{cam_id}", headers=HDR).status_code == 200
    assert yaml.safe_load(main.FRIGATE_CONFIG.read_text())["cameras"] == {}


@pytest.mark.parametrize("host", ["8.8.8.8", "127.0.0.1", "esempio.it", "169.254.1.1", "::1"])
def test_solo_ip_di_casa(client, host):
    login(client)
    assert client.post("/api/cameras", json={**CAM, "host": host}, headers=HDR).status_code == 422


def test_modifiche_fatte_in_frigate_restano():
    cams = [{"id": "a", **CAM}]
    settings = {"event_days": 14, "continuous_days": 0}
    cfg = build_config(None, cams, settings)
    cfg["cameras"]["a"]["zones"] = {"giardino": {"coordinates": "0,0,1,0,1,1"}}
    cfg["notifications"] = {"enabled": True}
    again = build_config(cfg, cams, {"event_days": 3, "continuous_days": 1})
    assert "giardino" in again["cameras"]["a"]["zones"]
    assert again["notifications"] == {"enabled": True}
    assert again["record"]["alerts"]["retain"]["days"] == 3


def test_id_unici(tmp_path):
    s = Store(tmp_path / "c.json")
    ids = [s.add({"name": n})["id"] for n in ("Casa", "casa", "Casa sub", "Birdseye", "???")]
    streams = ids + [f"{i}_sub" for i in ids]
    assert len(set(streams)) == len(streams)
    assert "birdseye" not in ids
    assert [c["id"] for c in Store(tmp_path / "c.json").cameras] == ids


def test_tapo_non_insiste_dopo_login_errato():
    attempts = []

    def connect(cam):
        attempts.append(1)
        raise Exception("Invalid authentication data")

    c = tapo.TapoClient({"id": "a"}, connect)
    for _ in range(3):
        with pytest.raises(tapo.TapoError, match="TP-Link"):
            c.move("left", 10)
    assert len(attempts) == 1


def test_tapo_movimento_e_stato_parziale():
    class Fake:
        moves = []

        def moveMotor(self, x, y):
            self.moves.append((x, y))
            if y < 0:
                raise Exception("Error: -64304 MOTOR_LOCKED_ROTOR")

        def getPrivacyMode(self):
            return {"enabled": "on"}

    connections = []
    c = tapo.TapoClient({"id": "a"}, lambda cam: connections.append(1) or Fake())
    c.move("left", 15)
    with pytest.raises(tapo.TapoError, match="Fine corsa"):
        c.move("down", 15)
    c.move("up", 5)
    assert Fake.moves == [(-15, 0), (0, -15), (0, 5)]
    assert len(connections) == 1
    state = c.state()
    assert state["privacy"] is True and state["led"] is None


def test_verifica_rtsp():
    async def handle(reader, writer):
        try:
            while True:
                req = (await reader.readuntil(b"\r\n\r\n")).decode()
                uri = req.split()[1]
                md5 = lambda s: hashlib.md5(s.encode()).hexdigest()
                want = md5(f"{md5('u:Tapo:giusta')}:n1:{md5('DESCRIBE:' + uri)}")
                if want in req:
                    writer.write(b"RTSP/1.0 200 OK\r\nContent-Length: 3\r\n\r\nv=0")
                else:
                    writer.write(
                        b'RTSP/1.0 401 Unauthorized\r\n'
                        b'WWW-Authenticate: Digest realm="Tapo", nonce="n1"\r\n\r\n'
                    )
        except asyncio.IncompleteReadError:
            writer.close()

    async def run():
        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        good = await discovery.check_rtsp("127.0.0.1", "u", "giusta", port)
        bad = await discovery.check_rtsp("127.0.0.1", "u", "sbagliata", port)
        server.close()
        return good, bad, await discovery.check_rtsp("127.0.0.1", "u", "x", 9)

    good, bad, offline = asyncio.run(run())
    assert good is None
    assert "non corretti" in bad
    assert "non risponde" in offline
