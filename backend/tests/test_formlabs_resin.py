import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.config import settings
from backend.main import app
from backend.routes import formlabs_resin

SERIAL = "TestForm4"
SCENE = "3fa85f64-5717-4562-b3fc-2c963f66afa6"
JOB = "9c858901-8a57-4791-81fe-4c455b099bc9"
URL = f"/api/v1/resin/formlabs/{SERIAL}"


@pytest.fixture
def fixture(monkeypatch, tmp_path):
    requests = []
    device = {"id": SERIAL, "product_name": "Form 4", "is_connected": True,
              "connection_type": "WIFI", "status": "Printing", "estimated_print_time_remaining_ms": 123_500}
    scene = {"scene_id": SCENE, "scene_settings": {"machine_type": "FORM-4-0"}}

    def preform(request):
        data = json.loads(request.content) if request.content else None
        requests.append((request.method, request.url.path, data))
        match request.url.path:
            case "/v1/device/list/":
                return httpx.Response(200, json={"devices": [device]})
            case "/v1/scene/open/":
                path = Path(data["file"])
                assert path.is_relative_to(tmp_path) and path.read_bytes() == b"saved form project"
                return httpx.Response(200, json={"scenes": [scene]})
            case "/v1/scene/print/":
                assert data["printer"] == SERIAL and data["scene_id"] == SCENE and data["print_now"] is False
                return httpx.Response(200, json={"job_id": JOB})
            case "/v1/scene/delete/":
                assert request.method == "DELETE" and data["scene_id"] == SCENE
                return httpx.Response(200)
        raise AssertionError(request.url)

    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "API_TOKEN", "test-token")
    monkeypatch.setattr(formlabs_resin, "preform_client", lambda: httpx.AsyncClient(
        base_url="http://127.0.0.1:44388", transport=httpx.MockTransport(preform)))
    return TestClient(app, headers={"Authorization": "Bearer test-token"}), requests, device, scene, tmp_path


def test_status_and_queue_use_local_preform_and_leave_the_job_stopped(fixture):
    client, requests, _, _, folder = fixture
    assert TestClient(app).get(f"{URL}/status").status_code == 401
    assert client.get(f"{URL}/status").json() == {
        "connectionState": "PRINTING", "label": "Printing", "timeRemainingSeconds": 123,
    }
    response = client.post(f"{URL}/queue", files={"model": ("part.form", b"saved form project")})
    assert response.status_code == 200 and response.json() == {"jobId": JOB}
    assert [path for _, path, _ in requests][-3:] == ["/v1/scene/open/", "/v1/scene/print/", "/v1/scene/delete/"]
    assert not list(folder.iterdir())


def test_wrong_printer_and_wrong_project_cannot_queue(fixture):
    client, requests, device, scene, folder = fixture
    device["connection_type"] = "REMOTE"
    assert client.post(f"{URL}/queue", files={"model": ("part.form", b"saved form project")}).status_code == 404
    device["connection_type"] = "WIFI"
    scene["scene_settings"]["machine_type"] = "FS30-1-0"
    assert client.post(f"{URL}/queue", files={"model": ("part.form", b"saved form project")}).status_code == 422
    assert client.post(f"{URL}/queue", files={"model": ("preview.zip", b"saved form project")}).status_code == 422
    assert "/v1/scene/print/" not in [path for _, path, _ in requests]
    assert requests[-1][1] == "/v1/scene/delete/"
    assert not list(folder.iterdir())
