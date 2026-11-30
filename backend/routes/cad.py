"""XR3D solid modeling endpoints."""
import asyncio
import logging
from pathlib import Path
import sys
import tempfile

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import Response

from backend.config import settings
from backend.routes.fem import ROOT, run_stage
from backend.security import require_token
from backend.services.cad import CadRequest, cad_dependencies_available

router = APIRouter(prefix="/cad", tags=["XR3D CAD"], dependencies=[Depends(require_token)])
cad_slot = asyncio.Lock()
logger = logging.getLogger("uvicorn.error")


@router.get("")
async def cad_status():
    return {"configured": cad_dependencies_available(), "partTypes": ["plate", "spacer", "bracket"]}


@router.post("/generate", response_class=Response, responses={200: {"content": {"application/zip": {}}}})
async def generate_cad(request: CadRequest):
    if not cad_dependencies_available():
        raise HTTPException(503, "Run Install XR3D Server and restart it to enable CAD generation.")
    if cad_slot.locked():
        raise HTTPException(429, "XR3D Server is already building a part. Try again shortly.")

    async with cad_slot:
        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="cad-", dir=settings.DATA_DIR) as directory:
            folder = Path(directory)
            (folder / "design.json").write_text(request.model_dump_json(), encoding="utf-8")
            try:
                with (folder / "worker.log").open("wb") as log:
                    async with asyncio.timeout(45):
                        await run_stage(
                            (sys.executable, "-m", "backend.workers.cad", str(folder)), ROOT, log,
                            "XR3D Server could not build this part. Check the dimensions and try again.",
                            extra_env=("USERPROFILE",),
                        )
            except TimeoutError as error:
                raise HTTPException(504, "XR3D Server exceeded the time limit for building this part.") from error
            except HTTPException:
                logger.error("XR3D CAD worker failed to build the requested part.")
                if logger.isEnabledFor(logging.DEBUG):
                    logger.debug("XR3D CAD diagnostics: %s", (folder / "worker.log").read_bytes()[-4096:].decode(errors="replace"))
                raise
            result = (folder / "xr3d-design.zip").read_bytes()
    return Response(result, media_type="application/zip",
                    headers={"Content-Disposition": 'attachment; filename="xr3d-design.zip"'})
