"""Run the resin Android instrumentation tests against loopback printer fixtures."""
import hashlib
import json
import os
from pathlib import Path
import socket
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Thread
import time
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]


def serve(driver_port, server_port, folder):
    sys.path.insert(0, str(ROOT))
    os.environ["XR3D_PREFORM_PORT"] = str(driver_port)
    import uvicorn
    from fastapi import FastAPI, Request, WebSocket
    from fastapi.responses import Response
    from backend.config import settings
    from backend.main import app

    settings.API_TOKEN = "resin-fixture"
    settings.DATA_DIR = Path(folder).resolve()
    saturn = FastAPI()
    vendor = FastAPI()
    chunks = []
    board = "FixtureSaturn"
    scene = "3fa85f64-5717-4562-b3fc-2c963f66afa6"

    def discover():
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as listener:
            listener.bind(("127.0.0.1", 3000))
            while True:
                data, address = listener.recvfrom(512)
                if data == b"M99999":
                    payload = {"Id": "XR3DFixture", "Data": {"MachineName": "ELEGOO Saturn 4 Ultra",
                               "ProtocolVersion": "V3.0.0", "MainboardID": board}}
                    listener.sendto(json.dumps(payload).encode(), address)

    @saturn.get("/health")
    def saturn_health():
        return {"ready": True}

    @saturn.websocket("/websocket")
    async def saturn_status(websocket: WebSocket):
        await websocket.accept()
        command = await websocket.receive_json()
        assert command["Data"]["Cmd"] == 0 and command["Topic"] == f"sdcp/request/{board}"
        await websocket.send_json({"Topic": f"sdcp/status/{board}", "Status": {
            "CurrentStatus": [1], "PrintInfo": {"Status": 3, "CurrentLayer": 4, "TotalLayer": 10,
            "CurrentTicks": 1200, "TotalTicks": 4000, "Filename": "saturn.goo"}}})
        await websocket.close()

    @saturn.post("/uploadFile/upload")
    async def saturn_upload(request: Request):
        form = await request.form()
        part = await form["File"].read()
        print("Saturn transfer", form["Offset"], form["TotalSize"], flush=True)
        assert form["File"].filename == "saturn.goo" and form["Check"] == "1"
        assert int(form["Offset"]) == sum(map(len, chunks))
        chunks.append(part)
        if len(chunks) == 2:
            assert hashlib.md5(b"".join(chunks)).hexdigest() == form["S-File-MD5"]
        return {"success": True}

    def unauthorized():
        return Response(status_code=401, headers={"WWW-Authenticate":
            'Digest realm="Prusa", nonce="fixture-nonce", algorithm=MD5, qop="auth"'})

    def authorized(request):
        import re
        header = request.headers.get("Authorization", "")
        fields = {key: quoted or unquoted for key, quoted, unquoted in re.findall(
            r'(\w+)=(?:"([^"]*)"|([^, ]+))', header
        )}
        if not fields:
            return False
        md5 = lambda value: hashlib.md5(value.encode()).hexdigest()
        ha1 = md5("maker:Prusa:fixture-password")
        ha2 = md5(f"{request.method}:{request.url.path}")
        assert fields["response"] == md5(f'{ha1}:fixture-nonce:{fields["nc"]}:{fields["cnonce"]}:auth:{ha2}')
        return True

    @vendor.get("/api/version")
    def prusa_version(request: Request):
        return {"text": "PrusaLink", "capabilities": {"upload-by-put": True}} if authorized(request) else unauthorized()

    @vendor.put("/api/v1/files/local/{filename}")
    async def prusa_upload(filename: str, request: Request):
        assert authorized(request) and filename == "prusa.sl1s"
        assert "print-after-upload" not in request.headers and request.headers["overwrite"] == "?0"
        assert (await request.body()).startswith(b"PK")
        return Response(status_code=201)

    @vendor.get("/api/v1/status")
    def prusa_status(request: Request):
        return {"printer": {"state": "PRINTING"}, "job": {"id": 1, "progress": 42}} if authorized(request) else unauthorized()

    @vendor.get("/api/v1/job")
    def prusa_job(request: Request):
        return {"file": {"name": "prusa.sl1s"}} if authorized(request) else unauthorized()

    @vendor.get("/v1/device/list/")
    def preform_devices():
        return {"devices": [{"id": "FixtureFormFour", "product_name": "Form 4", "status": "Printing",
                              "is_connected": True, "connection_type": "WIFI",
                              "estimated_print_time_remaining_ms": 344_000}]}

    @vendor.post("/v1/scene/open/")
    async def preform_open(request: Request):
        payload = await request.json()
        assert Path(payload["file"]).read_text() == "saved Form 4 project"
        return {"scenes": [{"scene_id": scene, "scene_settings": {"machine_type": "FORM-4-0"}}]}

    @vendor.post("/v1/scene/print/")
    async def preform_print(request: Request):
        payload = await request.json()
        assert payload["print_now"] is False and payload["printer"] == "FixtureFormFour"
        return {"job_id": "9c858901-8a57-4791-81fe-4c455b099bc9"}

    @vendor.delete("/v1/scene/delete/")
    async def preform_delete(request: Request):
        assert (await request.json())["scene_id"] == scene
        return Response(status_code=200)

    def run(application, port):
        uvicorn.run(application, host="127.0.0.1", port=port, lifespan="off")

    Thread(target=discover, daemon=True).start()
    Thread(target=run, args=(saturn, 3030), daemon=True).start()
    Thread(target=run, args=(vendor, driver_port), daemon=True).start()
    run(app, server_port)


if len(sys.argv) == 4:
    serve(int(sys.argv[1]), int(sys.argv[2]), sys.argv[3])
    raise SystemExit(0)


def get_port():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        return listener.getsockname()[1]


os.chdir(ROOT)
sdk = os.getenv("ANDROID_HOME") or os.getenv("ANDROID_SDK_ROOT")
default_sdk = Path(sdk) if sdk else Path.home() / "AppData/Local/Android/Sdk"
adb_name = "adb.exe" if os.name == "nt" else "adb"
adb_executable = shutil.which(adb_name) or str(default_sdk / "platform-tools" / adb_name)
adb = [adb_executable, "-s", "emulator-5554"]
for apk in ("app/build/outputs/apk/pro/debug/app-pro-debug.apk",
            "app/build/outputs/apk/androidTest/pro/debug/app-pro-debug-androidTest.apk"):
    subprocess.run(adb + ["install", "-r", apk], check=True)
driver_port, server_port = get_port(), get_port()
with TemporaryDirectory(dir="build", prefix="resin-test-") as folder:
    with subprocess.Popen([sys.executable, "-u", __file__, str(driver_port), str(server_port), folder],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as server:
        try:
            for _ in range(50):
                try:
                    with urlopen(f"http://127.0.0.1:{server_port}/health", timeout=1):
                        with urlopen("http://127.0.0.1:3030/health", timeout=1):
                            break
                except OSError:
                    if server.poll() is not None:
                        raise
                    time.sleep(.2)
            else:
                raise RuntimeError("Test servers did not start")
            output = subprocess.check_output(
                adb + ["shell", "am", "instrument", "-w", "-r", "-e", "class",
                       "com.feaxr.xr3d.ResinPrinterFlowTest", "-e", "resinPrusaPort", str(driver_port),
                       "-e", "resinServerPort", str(server_port),
                       "com.feaxr.xr3d.pro.test/androidx.test.runner.AndroidJUnitRunner"],
                text=True, timeout=160,
            )
            print(output)
            assert "OK (2 tests)" in output
        finally:
            server.terminate()
            server.wait(timeout=10)
            print(server.stdout.read()[-4000:])
