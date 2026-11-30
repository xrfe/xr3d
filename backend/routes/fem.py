"""Authenticated Strecs3D-style static FE analysis."""
import asyncio
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import ValidationError
from starlette.background import BackgroundTask

from backend.config import settings
from backend.security import require_token
from backend.services.fem import (
    FEM_TIMEOUT_SECONDS, MAX_FEM_MODEL_BYTES, SUPPORTED_MODELS, FemOptions, fem_dependencies_available, solver_executable,
    WarpageOptions, surface_preparation_available, warpage_dependencies_available,
)
from backend.services.thermal import ThermalOptions

router = APIRouter(prefix="/fem", tags=["XR3D FEA"], dependencies=[Depends(require_token)])
fem_slot = asyncio.Lock()
ROOT = Path(__file__).resolve().parents[2]
MAX_ADAPTIVE_PASSES = 3
ENERGY_ERROR_TARGET = 0.075
WORK_CHANGE_TARGET = 0.02


@router.get("")
async def fem_status():
    return {"configured": fem_dependencies_available() and solver_executable() is not None,
            "surfacePreparationConfigured": surface_preparation_available(),
            "analysis": "linear-static-solid", "inputFormats": ["STEP", "STL"], "outputFormat": "VTU",
            "meshModes": ["uniform", "automatic", "adaptive"],
            "materialModels": ["isotropic", "transversely-isotropic"],
            "quickWarpageConfigured": warpage_dependencies_available() and solver_executable() is not None,
            "thermalPreviewConfigured": warpage_dependencies_available() and solver_executable() is not None,
            "plannedAnalyses": ["residual-stress", "thermo-mechanical-coupling"]}


async def run_stage(args, cwd, log, failure, *, extra_env=()):
    allowed = ("PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "LD_LIBRARY_PATH", *extra_env)
    env = {key: os.environ[key] for key in allowed if key in os.environ}
    env["OMP_NUM_THREADS"] = "1"
    try:
        process = await asyncio.create_subprocess_exec(*args, cwd=cwd, env=env, stdout=log, stderr=log)
    except OSError as error:
        raise HTTPException(502, failure) from error
    try:
        if await process.wait() != 0:
            raise HTTPException(502, failure)
    finally:
        if process.returncode is None:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            await process.wait()


async def solve_pass(directory, source, executable, mobile, log, previous=None):
    worker = (sys.executable, "-m", "backend.workers.fem")
    prepare = "prepare-mobile" if mobile else "prepare"
    convert = "convert-mobile" if mobile else "convert"
    previous_arg = (str(previous),) if previous is not None else ()
    try:
        await run_stage((*worker, prepare, str(directory), str(source), *previous_arg), ROOT, log, "Could not prepare the FEM mesh")
        await run_stage((executable, "-i", "analysis"), directory, log, "The FEA solver could not solve the model")
        await run_stage((*worker, convert, str(directory), str(source)), ROOT, log, "The FEA solver did not produce valid results")
    except HTTPException as error:
        invalid = directory / "invalid-model.txt"
        if invalid.is_file():
            raise HTTPException(422, invalid.read_text(encoding="utf-8")) from error
        raise
    return json.loads((directory / "summary.json").read_text(encoding="utf-8"))


async def solve_model(folder, source, options, executable, mobile):
    deadline = asyncio.get_running_loop().time() + FEM_TIMEOUT_SECONDS
    request = options.model_dump_json()
    (folder / "request.json").write_text(request, encoding="utf-8")
    best = folder
    with (folder / "worker.log").open("wb") as log:
        async with asyncio.timeout_at(deadline):
            summary = await solve_pass(folder, source, executable, mobile, log)
        history = [summary]
        status = "single-pass"
        if options.meshMode == "adaptive":
            status = "pass-limit"
            for iteration in range(1, MAX_ADAPTIVE_PASSES):
                if "energyError" not in summary:
                    status = "estimate-unavailable"
                    break
                if asyncio.get_running_loop().time() >= deadline - 5:
                    status = "time-limit"
                    break
                candidate = folder / f"pass-{iteration + 1}"
                candidate.mkdir()
                (candidate / "request.json").write_text(request, encoding="utf-8")
                try:
                    async with asyncio.timeout_at(deadline - 2):
                        refined = await solve_pass(candidate, source, executable, mobile, log, previous=best)
                except TimeoutError:
                    status = "time-limit"
                    break
                except HTTPException as error:
                    status = "refinement-stopped"
                    reason = str(error.detail)
                    log.write((reason + "\n").encode("utf-8"))
                    summary = {**summary, "stopReason": reason}
                    break
                if "energyError" not in refined:
                    status = "estimate-unavailable"
                    break
                work_change = abs(refined["complianceNmm"] / summary["complianceNmm"] - 1)
                refined["workChange"] = work_change
                best, summary = candidate, refined
                history.append(summary)
                if summary["energyError"] <= ENERGY_ERROR_TARGET and work_change <= WORK_CHANGE_TARGET:
                    status = "converged"
                    break
    return best, summary, status, history


async def save_model_upload(model, source, label="FEM model"):
    total = 0
    with source.open("wb") as output:
        while chunk := await model.read(65_536):
            total += len(chunk)
            if total > MAX_FEM_MODEL_BYTES:
                raise HTTPException(413, f"{label} exceeds the 24 MB limit")
            output.write(chunk)
    if not total:
        raise HTTPException(422, f"The {label.lower()} is empty")


@router.post("/warpage", response_class=FileResponse)
async def estimate_warpage(toolpath: UploadFile = File(...), config: str = Form(...)):
    try:
        try:
            options = WarpageOptions.model_validate_json(config)
        except ValidationError as error:
            raise HTTPException(422, "Specify valid shrinkage percentages, first-layer height, and nozzle diameter.") from error
        if Path(toolpath.filename or "").suffix.lower() not in {".gcode", ".gco"}:
            raise HTTPException(422, "Provide the G-code from an XR3D FDM slice.")
        executable = solver_executable()
        if not executable or not warpage_dependencies_available():
            raise HTTPException(503, "Run Install XR3D Server to enable FDM warpage estimation.")
        if fem_slot.locked():
            raise HTTPException(429, "Another FEM job is running. Try again when it finishes.")
        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        temporary = tempfile.TemporaryDirectory(prefix="warpage-", dir=settings.DATA_DIR)
        downloaded = False
        try:
            async with fem_slot:
                folder = Path(temporary.name).resolve()
                await save_model_upload(toolpath, folder / "toolpath.gcode", "Toolpath")
                (folder / "request.json").write_text(options.model_dump_json(), encoding="utf-8")
                worker = (sys.executable, "-m", "backend.workers.warpage")
                try:
                    with (folder / "worker.log").open("wb") as log:
                        async with asyncio.timeout(60):
                            await run_stage((*worker, "prepare", str(folder)), ROOT, log, "Could not prepare the warpage mesh.")
                            await run_stage((executable, "-i", "analysis"), folder, log, "The FEA solver could not complete the FDM warpage estimate.")
                            await run_stage((*worker, "convert", str(folder)), ROOT, log, "Could not read the warpage result.")
                except TimeoutError as error:
                    raise HTTPException(504, "The quick warpage estimate timed out. Try a smaller model.") from error
                except HTTPException as error:
                    invalid = folder / "invalid-model.txt"
                    if invalid.is_file():
                        raise HTTPException(422, invalid.read_text(encoding="utf-8")) from error
                    raise
                response = FileResponse(folder / "warpage.bin", media_type="application/octet-stream",
                                        filename="xr3d-warpage.bin", background=BackgroundTask(temporary.cleanup))
                downloaded = True
                return response
        finally:
            if not downloaded:
                temporary.cleanup()
    finally:
        await toolpath.close()


@router.post("/thermal", response_class=FileResponse)
async def estimate_thermal(toolpath: UploadFile = File(...), config: str = Form(...)):
    temporary = None
    downloaded = False
    try:
        if len(config) > 65536:
            raise HTTPException(422, "Thermal input exceeds the supported history size.")
        try:
            options = ThermalOptions.model_validate_json(config)
        except ValidationError as error:
            raise HTTPException(422, "Provide valid print layers, elapsed time, and measured temperatures.") from error
        if Path(toolpath.filename or "").suffix.lower() != ".gcode":
            raise HTTPException(422, "Provide the matching XR3D FDM toolpath.")
        executable = solver_executable()
        if not executable or not warpage_dependencies_available():
            raise HTTPException(503, "Run Install XR3D Server to enable thermal estimates.")
        if fem_slot.locked():
            raise HTTPException(429, "Another FEM job is running. Try again when it finishes.")

        async with fem_slot:
            settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
            temporary = tempfile.TemporaryDirectory(prefix="thermal-", dir=settings.DATA_DIR)
            folder = Path(temporary.name).resolve()
            await save_model_upload(toolpath, folder / "toolpath.gcode", "Toolpath")
            (folder / "request.json").write_text(options.model_dump_json(), encoding="utf-8")
            worker = (sys.executable, "-m", "backend.workers.thermal")
            try:
                with (folder / "worker.log").open("wb") as log:
                    async with asyncio.timeout(65):
                        await run_stage((*worker, "prepare", str(folder)), ROOT, log, "Could not prepare the thermal mesh.")
                        for mode in ("now", "stop", "finish"):
                            await run_stage((executable, "-i", "analysis"), folder / mode, log,
                                            "The XR3D thermal stress analysis could not solve this part.")
                        await run_stage((*worker, "convert", str(folder)), ROOT, log, "Could not read thermal results.")
            except TimeoutError as error:
                raise HTTPException(504, "Thermal preview exceeded its time limit. Try a smaller part.") from error
            except HTTPException as error:
                invalid = folder / "invalid-model.txt"
                if invalid.is_file():
                    raise HTTPException(422, invalid.read_text(encoding="utf-8")) from error
                raise
            result = folder / "thermal.zip"
            if result.stat().st_size > 4 * 1024 * 1024:
                raise HTTPException(413, "The thermal preview is too large.")
            response = FileResponse(result, media_type="application/zip", filename="xr3d-thermal.zip",
                                    background=BackgroundTask(temporary.cleanup))
            downloaded = True
            return response
    finally:
        await toolpath.close()
        if temporary and not downloaded:
            temporary.cleanup()


@router.post("/prepare-surface", response_class=FileResponse)
async def prepare_surface(model: UploadFile = File(...), voxel_size_mm: float | None = Form(None, gt=0, le=25),
                          exterior_as_solid: bool = Form(False)):
    suffix = Path(model.filename or "").suffix.lower()
    if suffix not in {".stl", ".glb"}:
        raise HTTPException(422, "Provide an STL or self-contained GLB for FEM preparation")
    if not surface_preparation_available():
        raise HTTPException(503, "Run Install XR3D Server to enable FEM surface preparation")
    if fem_slot.locked():
        raise HTTPException(429, "FEM preparation or analysis is already running. Try again when it finishes.")

    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.TemporaryDirectory(prefix="fem-surface-", dir=settings.DATA_DIR)
    downloaded = False
    try:
        async with fem_slot:
            folder = Path(temporary.name).resolve()
            filename = f"input{suffix}"
            await save_model_upload(model, folder / filename)
            (folder / "prepare.json").write_text(json.dumps({
                "filename": filename, "pitch": voxel_size_mm, "exteriorAsSolid": exterior_as_solid,
            }), encoding="utf-8")
            command = (sys.executable, "-m", "backend.workers.fem_surface", str(folder))
            try:
                with (folder / "worker.log").open("wb") as log:
                    async with asyncio.timeout(60):
                        await run_stage(command, ROOT, log, "Could not prepare the surface. Try Repair Mesh or simplify the model.")
            except TimeoutError as error:
                raise HTTPException(504, "Surface preparation timed out. Reduce model complexity or increase the voxel size.") from error
            except HTTPException as error:
                invalid = folder / "invalid-model.txt"
                if invalid.is_file():
                    raise HTTPException(422, invalid.read_text(encoding="utf-8")) from error
                raise
            report = (folder / "report.json").read_text(encoding="utf-8")
            response = FileResponse(folder / "prepared.stl", media_type="model/stl", filename="xr3d-fem-prepared.stl",
                                    headers={"X-XR3D-FEM-Preparation": report}, background=BackgroundTask(temporary.cleanup))
            downloaded = True
            return response
    finally:
        await model.close()
        if not downloaded:
            temporary.cleanup()


@router.post("/solve", response_class=FileResponse)
async def solve(model: UploadFile = File(...), config: str = Form(...),
                output_format: Literal["vtu", "mobile"] = Form("vtu")):
    try:
        options = FemOptions.model_validate_json(config)
    except ValidationError as error:
        issue = error.errors()[0]
        if issue["type"] == "value_error":
            raise HTTPException(422, issue["msg"].removeprefix("Value error, ")) from error
        raise HTTPException(422, "Invalid FEM settings. Specify mesh size, elastic properties, fixed regions, and loads") from error
    suffix = Path(model.filename or "").suffix.lower()
    if suffix not in SUPPORTED_MODELS:
        raise HTTPException(422, "Select a STEP or closed STL model")
    executable = solver_executable()
    if not executable or not fem_dependencies_available():
        raise HTTPException(503, "Run Install XR3D Server to enable the FEA solver")
    if fem_slot.locked():
        raise HTTPException(429, "A FEM solve is already running; try again when it finishes")
    mobile = output_format == "mobile"

    settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
    temporary = tempfile.TemporaryDirectory(prefix="fem-", dir=settings.DATA_DIR)
    downloaded = False
    try:
        async with fem_slot:
            folder = Path(temporary.name).resolve()
            source = folder / f"solid{suffix}"
            await save_model_upload(model, source)
            try:
                best, summary, status, history = await solve_model(folder, source, options, executable, mobile)
            except TimeoutError as error:
                raise HTTPException(504, "FE analysis exceeded its time limit") from error

            result = best / ("mobile.zip" if mobile else "result.vtu")
            if max(result.stat().st_size, (best / "result.vtu").stat().st_size) > settings.MAX_MODEL_BYTES:
                raise HTTPException(413, "FEM result exceeds the download limit")
            headers = {"X-XR3D-FEM-Nodes": str(summary["nodes"]),
                       "X-XR3D-FEM-Elements": str(summary["elements"]),
                       "X-XR3D-Max-Stress-MPa": str(summary["maxStressMpa"]),
                       "X-XR3D-Max-Displacement-Mm": str(summary["maxDisplacementMm"]),
                       "X-XR3D-FEM-Mesh-Method": summary["method"],
                       "X-XR3D-FEM-Mesh-Status": status,
                       "X-XR3D-FEM-Material-Model": ("transversely-isotropic" if options.transverseIsotropy else "isotropic"),
                       "X-XR3D-FEM-Mesh-Passes": str(len(history)),
                       "X-XR3D-FEM-Preview-Simplified": str(summary["previewSimplified"]).lower()}
            for key, name in (("energyError", "Energy-Error"), ("sampledDeviationMm", "Surface-Deviation-Mm")):
                if key in summary:
                    headers[f"X-XR3D-FEM-{name}"] = str(summary[key])
            if "stopReason" in summary:
                headers["X-XR3D-FEM-Stop-Reason"] = " ".join(summary["stopReason"].split())[:256]
            keys = ("elements", "energyError", "complianceNmm", "workChange", "minQuality")
            headers["X-XR3D-FEM-Mesh-History"] = json.dumps(
                [{key: item[key] for key in keys if key in item} for item in history], separators=(",", ":"))
            response = FileResponse(result, filename="xr3d-fem.zip" if mobile else "xr3d-fem.vtu",
                                    media_type="application/zip" if mobile else "application/xml",
                                    headers=headers,
                                    background=BackgroundTask(temporary.cleanup))
            downloaded = True
            return response
    finally:
        await model.close()
        if not downloaded:
            temporary.cleanup()
