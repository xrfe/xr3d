"""Authenticated SLM layer preparation using an optional PySLM worker."""
import asyncio
from pathlib import Path
import sys
import tempfile
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.background import BackgroundTask

from backend.config import settings
from backend.routes.fem import ROOT, fem_slot, run_stage, save_model_upload
from backend.routes.layer_previews import preview_response, runtime_configured
from backend.security import require_token
from backend.services.fem import solver_executable, warpage_dependencies_available
from backend.services.slm_stress import SlmStressOptions

router = APIRouter(prefix="/slm", tags=["SLM preparation"], dependencies=[Depends(require_token)])


class PreviewOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    layerThicknessMm: float = Field(ge=0.01, le=1)
    hatchSpacingMm: float = Field(ge=0.01, le=5)
    strategy: Literal["parallel", "stripe", "island"] = "parallel"
    hatchAngleDeg: float = Field(default=0, ge=0, lt=180)
    layerRotationDeg: float = Field(default=0, ge=0, lt=180)


@router.get("")
async def slm_status():
    return {"configured": await runtime_configured("check"), "inputFormat": "STL", "outputFormat": "XR3D SLM preview ZIP",
            "strategies": ["parallel", "stripe", "island"], "machineExport": False,
            "residualStressConfigured": warpage_dependencies_available() and solver_executable() is not None}


@router.post("/preview", response_class=FileResponse)
async def slm_preview(model: UploadFile = File(...), config: str = Form(...)):
    return await preview_response(model, config, PreviewOptions, "SLM", "preview")


@router.post("/residual-stress", response_class=FileResponse)
async def residual_stress(model: UploadFile = File(...), config: str = Form(...)):
    try:
        try:
            options = SlmStressOptions.model_validate_json(config)
        except ValidationError as error:
            issue = error.errors()[0]
            if issue["type"] == "value_error":
                raise HTTPException(422, issue["msg"].removeprefix("Value error, ")) from error
            field = ".".join(map(str, issue["loc"]))
            raise HTTPException(422, f"Invalid SLM material or build setting: {field}.") from error
        if Path(model.filename or "").suffix.lower() != ".stl":
            raise HTTPException(422, "Supply an STL in millimetres with the build direction along +Z.")
        executable = solver_executable()
        if not executable or not warpage_dependencies_available():
            raise HTTPException(503, "Run Install XR3D Server to enable the SLM residual stress estimate.")
        if fem_slot.locked():
            raise HTTPException(429, "Another FEM job is running. Try again when it finishes.")
        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="slm-stress-", dir=settings.DATA_DIR)
        downloaded = False
        try:
            async with fem_slot:
                folder = Path(temporary.name).resolve()
                await save_model_upload(model, folder / "model.stl")
                (folder / "request.json").write_text(options.model_dump_json(), encoding="utf-8")
                command = (sys.executable, "-m", "backend.workers.slm_stress")
                try:
                    with (folder / "worker.log").open("wb") as log:
                        async with asyncio.timeout(180):
                            await run_stage((*command, "prepare", str(folder)), ROOT, log, "Could not prepare the SLM mesh.")
                            await run_stage((executable, "-i", "analysis"), folder, log, "The FEA solver could not complete the SLM residual stress estimate.")
                            await run_stage((*command, "convert", str(folder)), ROOT, log, "Could not read the SLM stress results.")
                except TimeoutError as error:
                    raise HTTPException(504, "The SLM estimate timed out. Increase element size or use fewer layer groups.") from error
                except HTTPException as error:
                    invalid = folder / "invalid-model.txt"
                    if invalid.is_file():
                        raise HTTPException(422, invalid.read_text(encoding="utf-8")) from error
                    raise
                result = folder / "slm-stress.zip"
                if result.stat().st_size > settings.MAX_MODEL_BYTES:
                    raise HTTPException(413, "The SLM result exceeds the download limit.")
                response = FileResponse(result, media_type="application/zip", filename=result.name,
                                        background=BackgroundTask(temporary.cleanup))
                downloaded = True
                return response
        finally:
            if not downloaded:
                temporary.cleanup()
    finally:
        await model.close()
