"""Queue a saved Form 4 project through the local PreForm API."""
import asyncio
import os
from pathlib import Path
import tempfile
from typing import Annotated
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, File, HTTPException, Path as PathParam, UploadFile

from backend.config import settings
from backend.security import require_token

router = APIRouter(prefix="/resin/formlabs", tags=["Form 4 jobs"], dependencies=[Depends(require_token)])
queue_slot = asyncio.Lock()
SerialName = Annotated[str, PathParam(pattern=r"^[A-Za-z0-9_-]{2,80}$")]


def preform_client():
    port = os.getenv("XR3D_PREFORM_PORT", "").strip()
    if not port.isdecimal() or not 1 <= int(port) <= 65535:
        raise HTTPException(503, "Set XR3D_PREFORM_PORT to the local PreForm Server port.")
    return httpx.AsyncClient(base_url=f"http://127.0.0.1:{int(port)}", trust_env=False,
                             timeout=httpx.Timeout(115.0, connect=3.0), follow_redirects=False)


async def preform(client, method, path, payload=None):
    try:
        reply = await client.request(method, path, json=payload)
    except httpx.TimeoutException as error:
        raise HTTPException(504, "PreForm timed out. Check the printer queue before retrying.") from error
    except httpx.RequestError as error:
        raise HTTPException(503, "Start the local PreForm API on the XR3D Server computer.") from error
    if reply.is_error:
        if reply.status_code in {400, 409}:
            raise HTTPException(422, "PreForm rejected the project. Open it in PreForm and check the build and printer.")
        raise HTTPException(502, f"PreForm request failed (HTTP {reply.status_code}).")
    if not reply.content:
        return {}
    try:
        value = reply.json()
        if isinstance(value, dict):
            return value
    except ValueError:
        pass
    raise HTTPException(502, "PreForm returned an invalid response.")


async def local_form4(client, serial):
    listing = await preform(client, "GET", "/v1/device/list/")
    devices = listing.get("devices")
    if not isinstance(devices, list):
        raise HTTPException(502, "PreForm did not return a device list.")
    for device in devices:
        if (isinstance(device, dict) and device.get("id") == serial and device.get("product_name") == "Form 4"
                and device.get("is_connected") is True and device.get("connection_type") in {"WIFI", "ETHERNET", "USB"}):
            return device
    raise HTTPException(404, "This Form 4 is not connected to the local PreForm API.")


@router.get("/{serial}/status")
async def form4_status(serial: SerialName):
    async with preform_client() as client:
        device = await local_form4(client, serial)
    stage = str(device.get("status", "")).strip()
    normalized = stage.lower()
    seconds_ms = device.get("estimated_print_time_remaining_ms", 0)
    seconds = max(0, seconds_ms // 1000) if isinstance(seconds_ms, int) else 0
    state = ("PAUSED" if normalized.startswith("paus") else "PRINTING"
             if normalized == "printing" or seconds > 0 else "CONNECTED")
    return {"connectionState": state, "label": stage[:100] or "Form 4",
            "timeRemainingSeconds": seconds}


@router.post("/{serial}/queue")
async def queue_form4(serial: SerialName, model: UploadFile = File(...)):
    try:
        filename = model.filename or ""
        if Path(filename).suffix.lower() != ".form":
            raise HTTPException(422, "Choose a single-build Form 4 project saved by PreForm (.form).")
        if queue_slot.locked():
            raise HTTPException(429, "Another PreForm upload is in progress.")
        async with queue_slot, preform_client() as client:
            await local_form4(client, serial)
            settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(dir=settings.DATA_DIR, prefix="form4-") as folder:
                path = Path(folder).resolve() / "job.form"
                total = 0
                with path.open("wb") as output:
                    while block := await model.read(1024 * 1024):
                        total += len(block)
                        if total > settings.MAX_MODEL_BYTES:
                            raise HTTPException(413, "Form 4 project exceeds the upload limit.")
                        output.write(block)
                if not total:
                    raise HTTPException(422, "The Form 4 project is empty.")
                opened = await preform(client, "POST", "/v1/scene/open/", {"file": str(path)})
                scenes = opened.get("scenes")
                if not isinstance(scenes, list):
                    raise HTTPException(502, "PreForm did not return the opened build.")
                scene_ids = []
                try:
                    for scene in scenes:
                        scene_ids.append(str(UUID(scene["scene_id"])))
                    if len(scenes) != 1 or scenes[0]["scene_settings"]["machine_type"] != "FORM-4-0":
                        raise HTTPException(422, "Choose a project with one build prepared for Form 4.")
                    job = await preform(client, "POST", "/v1/scene/print/", {
                        "scene_id": scene_ids[0], "printer": serial, "job_name": Path(filename).stem[:64],
                        "print_now": False,
                    })
                    return {"jobId": str(UUID(job["job_id"]))}
                except (KeyError, TypeError, ValueError) as error:
                    raise HTTPException(502, "PreForm returned an invalid job response. Check the printer queue.") from error
                finally:
                    for scene_id in scene_ids:
                        try:
                            await preform(client, "DELETE", "/v1/scene/delete/", {"scene_id": scene_id})
                        except HTTPException:
                            pass
    finally:
        await model.close()
