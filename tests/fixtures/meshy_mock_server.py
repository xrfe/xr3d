"""Run XR3D against isolated local Meshy and Tripo HTTP fixtures."""
import argparse
import base64
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace

import httpx
import trimesh
import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parents[3]
REPORT = ROOT / "build/reports/xr3d-meshy-mock"
REPORT.mkdir(parents=True, exist_ok=True)
PORT = 8874
SERVER_TOKEN = "xr3d-mock-server-token"
MESHY_KEY = "xr3d-mock-meshy-key"
TRIPO_KEY = "xr3d-mock-tripo-key"

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--glb", type=Path, help="Optional model to serve instead of the synthetic fixture")
args = parser.parse_args()

os.environ.update(
    XR3D_DATA_DIR=tempfile.mkdtemp(prefix="backend-", dir=REPORT),
    XR3D_API_TOKEN=SERVER_TOKEN,
    MESHY_API_KEY=MESHY_KEY,
    MESHY_MODEL="meshy-7.1",
)
sys.path.insert(0, str(ROOT))
from backend.main import app
from backend.services import meshy

fixture = (
    args.glb.read_bytes() if args.glb
    else trimesh.Scene(trimesh.creation.box(extents=[0.035, 0.025, 0.020])).export(file_type="glb")
)
if not fixture.startswith(b"glTF"):
    parser.error("--glb must point to a binary glTF file")
(REPORT / "fixture.glb").write_bytes(fixture)
photo = Image.new("RGB", (480, 360), "#eee9e1")
draw = ImageDraw.Draw(photo)
draw.polygon([(105, 132), (288, 84), (373, 159), (196, 211)], fill="#e4a049")
draw.polygon([(105, 132), (196, 211), (196, 299), (105, 218)], fill="#b26627")
draw.polygon([(196, 211), (373, 159), (373, 247), (196, 299)], fill="#d4893a")
photo.save(REPORT / "XR3D-Meshy-Mock-Input.jpg")

events = REPORT / "upstream.jsonl"
events.write_text("", encoding="utf-8")
tasks = {}
mock = FastAPI()


def record(**event):
    with events.open("a", encoding="utf-8") as items:
        items.write(json.dumps(event) + "\n")


@mock.post("/openapi/v1/{endpoint}")
async def create(endpoint: str, request: Request):
    assert request.headers.get("authorization") == f"Bearer {MESHY_KEY}"
    body = await request.json()
    assert body["target_formats"] == ["glb"]
    if endpoint == "image-to-3d":
        images = [body["image_url"]]
    else:
        assert endpoint == "multi-image-to-3d"
        images = body["image_urls"]
        assert 2 <= len(images) <= 4
    sizes = []
    for image in images:
        prefix, data = image.split(",", 1)
        assert prefix == "data:image/png;base64"
        with Image.open(io.BytesIO(base64.b64decode(data, validate=True))) as decoded:
            decoded.load()
            sizes.append(decoded.size)
    task = f"mock-task-{len(tasks) + 1:04d}"
    tasks[task] = (endpoint, 0)
    record(method="POST", endpoint=endpoint, task=task, images=sizes, model=body["ai_model"])
    return JSONResponse({"result": task}, status_code=202)


@mock.get("/openapi/v1/{endpoint}/{task}")
async def poll(endpoint: str, task: str, request: Request):
    assert request.headers.get("authorization") == f"Bearer {MESHY_KEY}"
    expected_endpoint, count = tasks[task]
    assert endpoint == expected_endpoint
    tasks[task] = (endpoint, count + 1)
    status, progress = [("PENDING", 0), ("IN_PROGRESS", 42), ("SUCCEEDED", 100)][min(count, 2)]
    record(method="GET", endpoint=endpoint, task=task, status=status, progress=progress)
    result = {"id": task, "status": status, "progress": progress}
    if status == "SUCCEEDED":
        result["model_urls"] = {"glb": f"https://assets.meshy.ai/models/{task}.glb"}
    return result


@mock.get("/models/{task}.glb")
async def asset(task: str, request: Request):
    assert task in tasks
    assert "authorization" not in request.headers and "x-meshy-api-key" not in request.headers
    record(method="GET", task=task, asset="glb", authorized=False, bytes=len(fixture))
    return Response(fixture, media_type="model/gltf-binary")


@mock.get("/v3/account/balance")
async def tripo_balance(request: Request):
    assert request.headers.get("authorization") == f"Bearer {TRIPO_KEY}"
    return {"code": 0, "data": {"balance": 50}}


@mock.post("/v3/files")
async def tripo_upload(request: Request):
    assert request.headers.get("authorization") == f"Bearer {TRIPO_KEY}"
    async with request.form() as form:
        upload = form["file"]
        assert upload.content_type == "image/png"
        with Image.open(io.BytesIO(await upload.read())) as image:
            image.load()
            assert image.size == (64, 96)
    record(provider="tripo", method="POST", endpoint="files")
    return {"code": 0, "data": {"file_token": "file_fixture123"}}


@mock.post("/v3/generation/image-to-model")
async def tripo_submit(request: Request):
    assert request.headers.get("authorization") == f"Bearer {TRIPO_KEY}"
    payload = await request.json()
    assert payload["input"] == "file_fixture123" and payload["model"] == "v3.1-20260211"
    task = f"tripo-fixture-{len(tasks) + 1:04d}"
    tasks[task] = ("tripo", 0)
    record(provider="tripo", method="POST", endpoint="image-to-model", task=task)
    return {"code": 0, "data": {"task_id": task}}


@mock.get("/v3/tasks/{task}")
async def tripo_status(task: str, request: Request):
    assert request.headers.get("authorization") == f"Bearer {TRIPO_KEY}"
    mode, count = tasks[task]
    assert mode == "tripo"
    tasks[task] = (mode, count + 1)
    result = {"status": "queued", "progress": 0} if count == 0 else {
        "status": "success", "progress": 100,
        "output": {"model_url": f"https://cdn.tripo3d.ai/models/{task}.glb"},
    }
    record(provider="tripo", method="GET", task=task, status=result["status"])
    return {"code": 0, "data": result}


app.mount("/test-upstream", mock)


class FixtureTransport(httpx.AsyncBaseTransport):
    def __init__(self):
        self.transport = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request):
        assert request.url.host in {"api.meshy.ai", "assets.meshy.ai"}
        local_url = f"http://127.0.0.1:{PORT}/test-upstream{request.url.raw_path.decode()}"
        headers = request.headers.copy()
        headers.pop("host")
        local = httpx.Request(request.method, local_url, headers=headers, content=await request.aread(),
                              extensions=request.extensions)
        return await self.transport.handle_async_request(local)

    async def aclose(self):
        await self.transport.aclose()


meshy.httpx = SimpleNamespace(AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=FixtureTransport(), **kwargs))
uvicorn.run(app, host="127.0.0.1", port=PORT)
