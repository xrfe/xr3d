"""Build one validated XR3D part and return its exact solid and print mesh."""
from pathlib import Path
import os
import struct
import sys
from zipfile import ZIP_DEFLATED, ZipFile

from backend.services.cad import Bracket, CadRequest, MAX_ARCHIVE_BYTES, Spacer


def build_part(design):
    from build123d import Align, Box, Cylinder, Pos

    floor = (Align.CENTER, Align.CENTER, Align.MIN)
    corner = (Align.MIN, Align.MIN, Align.MIN)
    if isinstance(design, Spacer):
        outside = Cylinder(design.outerDiameter / 2, design.height, align=floor)
        bore = Pos(0, 0, -1) * Cylinder(design.innerDiameter / 2, design.height + 2, align=floor)
        return outside - bore
    base = Box(design.width, design.depth, design.thickness, align=corner)
    if isinstance(design, Bracket):
        base += Box(design.width, design.thickness, design.height, align=corner)
    for hole in design.holes:
        base -= Pos(hole.x, hole.y, -1) * Cylinder(hole.diameter / 2, design.thickness + 2, align=floor)
    return base


def generate(folder: Path):
    # Keep dependency state inside this request and use the local exporter without the upstream server.
    folder = folder.resolve()
    os.environ.update(
        CAD_TELEMETRY="0",
        CAD_STATE_DIR=str(folder / "state"),
        CAD_CACHE_DIR=str(folder / "cache"),
        XDG_CONFIG_HOME=str(folder / "config"),
        XDG_CACHE_HOME=str(folder / "cache"),
        MPLCONFIGDIR=str(folder / "matplotlib"),
    )
    from build123d import export_step
    from cad import step

    request_path = folder / "design.json"
    design = CadRequest.model_validate_json(request_path.read_bytes()).design
    part = build_part(design)
    if not part.is_valid or len(part.solids()) != 1 or part.volume <= 0:
        raise ValueError("Expected one valid solid")
    part.label = "XR3D"
    solid = folder / "XR3D.step"
    mesh = folder / "XR3D.stl"
    if not export_step(part, solid):
        raise ValueError("Could not export the XR3D solid")
    step.export(solid, mesh, tolerance=0.02, angle=10, daemon=False)
    with mesh.open("rb") as stream:
        stream.seek(80)
        triangles, = struct.unpack("<I", stream.read(4))
    if not 0 < triangles <= 40_000 or mesh.stat().st_size != 84 + 50 * triangles:
        raise ValueError("Unexpected print mesh size")
    if not 0 < solid.stat().st_size <= 2 * 1024 * 1024:
        raise ValueError("Unexpected exact solid size")
    bundle = folder / "xr3d-design.zip"
    with ZipFile(bundle, "w", ZIP_DEFLATED) as archive:
        archive.write(mesh, "model.stl")
        archive.write(solid, "model.step")
        archive.write(request_path, "design.json")
    if bundle.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError("Unexpected design archive size")


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
