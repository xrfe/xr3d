"""Layer-grouped inherent-strain estimate using a fixed mesh and CalculiX."""
import json
import math
from pathlib import Path
import re
import struct
import sys

import numpy as np
from scipy.ndimage import label

from backend.services.fem import InvalidModel, WarpageOptions
from backend.workers.fem import preview_surface, read_frd

MAX_CELLS = 8_000
MAX_BANDS = 8
MAX_SEGMENTS = 400_000
MAX_SWEEP_SAMPLES = 1_500_000
PART_PATHS = {
    "outer wall", "inner wall", "overhang wall", "external perimeter", "perimeter",
    "overhang perimeter", "internal solid infill", "sparse infill", "solid infill", "infill",
    "top surface", "bottom surface", "top solid infill", "bottom solid infill", "bridge",
    "bridge infill", "internal bridge", "overhang infill", "gap fill", "gap infill",
}
FEATURE = re.compile(r"^\s*(?:type|feature)\s*:\s*(.+)$", re.IGNORECASE)
COMMAND = re.compile(r"^([GMT])(\d+)", re.IGNORECASE)
WORD = re.compile(r"([XYZEF])\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+))", re.IGNORECASE)
HEX_OFFSETS = np.array([
    [0, 0, 0], [1, 0, 0], [1, 1, 0], [0, 1, 0],
    [0, 0, 1], [1, 0, 1], [1, 1, 1], [0, 1, 1],
])
HEX_FACES = np.array([[0, 3, 2, 1], [4, 5, 6, 7], [0, 1, 5, 4],
                      [1, 2, 6, 5], [2, 3, 7, 6], [3, 0, 4, 7]])


def read_deposition(path, *, timeline=False):
    """Read planar part extrusion from feature-labelled, millimetre G-code."""
    xyz = np.zeros(3)
    extrusion = 0.0
    absolute = True
    relative_e = False
    part = False
    layers = {}
    layer_times = {}
    clock, speed, fan = 0.0, 60.0, 0.0
    segment_count = 0
    with path.open(encoding="utf-8-sig", errors="replace") as stream:
        for line in stream:
            code, _, comment = line.partition(";")
            feature = FEATURE.match(comment.strip())
            if feature:
                part = feature[1].strip().casefold() in PART_PATHS
            elif comment.strip().upper() in {"LAYER_CHANGE", "CHANGE_LAYER"}:
                part = False
            code = code.strip()
            match = COMMAND.match(code)
            if not match:
                continue
            command = match[1].upper() + str(int(match[2]))
            if timeline and command == "M106":
                fan_value = re.search(r"\bS\s*(\d{1,3})\b", code[match.end():], re.IGNORECASE)
                fan = min(1., int(fan_value[1]) / 255) if fan_value else 1.
            elif timeline and command == "M107":
                fan = 0.
            if command in {"G20", "M6"} or (command.startswith("T") and command != "T0"):
                raise InvalidModel("Warpage requires millimetre G-code from a single-extruder FDM slice.")
            if command in {"G90", "G91"}:
                absolute = command == "G90"
                continue
            if command in {"M82", "M83"}:
                relative_e = command == "M83"
                continue
            if command not in {"G0", "G1", "G2", "G3", "G92"}:
                continue
            words = {key.upper(): float(value) for key, value in WORD.findall(code[match.end():])}
            if any(not math.isfinite(value) or abs(value) > 1e8 for value in words.values()):
                raise InvalidModel("The G-code contains coordinates outside the supported range.")
            target = xyz.copy()
            for axis, coordinate in enumerate("XYZ"):
                if coordinate in words:
                    target[axis] = words[coordinate] + (xyz[axis] if not absolute and command != "G92" else 0)
            next_e = words.get("E")
            delta_e = 0.0
            if next_e is not None:
                if relative_e and command != "G92":
                    delta_e = next_e
                    extrusion += next_e
                else:
                    delta_e = next_e - extrusion
                    extrusion = next_e
            if timeline and command in {"G0", "G1"}:
                if "F" in words and words["F"] > 0:
                    speed = max(.5, words["F"] / 60)
                clock += float(np.linalg.norm(target - xyz)) / speed
            if part and delta_e > 1e-6 and command in {"G1", "G2", "G3"}:
                if command != "G1" or abs(target[2] - xyz[2]) > 1e-5:
                    raise InvalidModel("Warpage supports planar, straight-line toolpaths. Disable arc fitting or spiral mode and slice again.")
                if np.linalg.norm(target[:2] - xyz[:2]) > 1e-5:
                    z = round(float(target[2]), 5)
                    if not 0 < z <= 500 or (layers and z < next(reversed(layers))):
                        raise InvalidModel("Warpage requires a planar toolpath that builds upward from the print bed.")
                    layers.setdefault(z, []).append((*xyz[:2], *target[:2]))
                    if timeline:
                        layer_times[z] = clock, fan
                    segment_count += 1
                    if segment_count > MAX_SEGMENTS:
                        raise InvalidModel("The toolpath is too detailed for a quick warpage estimate.")
            xyz = target
    if len(layers) < 2:
        raise InvalidModel("Warpage needs at least two layers of labelled part extrusion. Slice a model in XR3D first.")
    return (layers, layer_times) if timeline else layers


def layer_bands(heights, completed=None):
    if completed is None or completed >= len(heights):
        return [heights[:1], *map(list, np.array_split(heights[1:], min(MAX_BANDS - 1, len(heights) - 1)))]
    # Keep the live checkpoint between groups so the forecast adds future geometry only after it.
    before = min(completed - 1, max(1, min(MAX_BANDS - 2, round((MAX_BANDS - 1) * (completed - 1) / (len(heights) - 1)))))
    after = min(MAX_BANDS - 1 - before, len(heights) - completed)
    before = min(MAX_BANDS - 1 - after, completed - 1)
    return [heights[:1], *map(list, np.array_split(heights[1:completed], before)),
            *map(list, np.array_split(heights[completed:], after))]


def raster_mesh(layers, options, *, bands=None):
    heights = list(layers)
    if not math.isclose(heights[0], options.firstLayerHeightMm, rel_tol=.12, abs_tol=.035):
        raise InvalidModel("The first part layer must rest on the build plate. Rafts and support-only starts are unsupported.")
    # Keep the actual first layer separate for bed contact, then group the remaining layers.
    if bands is None:
        bands = layer_bands(heights)
    segments = np.asarray([segment for height in heights for segment in layers[height]])
    endpoints = segments.reshape(-1, 2)
    low = endpoints.min(axis=0) - options.nozzleDiameterMm / 2
    extent = endpoints.max(axis=0) + options.nozzleDiameterMm / 2 - low
    if np.any(extent > 500):
        raise InvalidModel("Warpage supports parts at most 500 mm across.")
    pitch = max(options.nozzleDiameterMm, math.sqrt(float(np.prod(extent)) * len(bands) / (MAX_CELLS * .65)),
                float(max(extent)) / 95)
    nx, ny = np.ceil(extent / pitch).astype(int)
    occupied = np.zeros((len(bands), nx, ny), dtype=bool)
    offset = 0
    samples_used = 0
    for group, heights_in_band in enumerate(bands):
        count = sum(len(layers[z]) for z in heights_in_band)
        band = segments[offset:offset + count].reshape(-1, 2, 2)
        offset += count
        for batch in np.array_split(band, max(1, math.ceil(count / 512))):
            start = batch[:, 0, :]
            vector = batch[:, 1, :] - start
            steps = np.maximum(1, np.ceil(np.linalg.norm(vector, axis=1) / (pitch * .45)).astype(int))
            samples_used += int(np.sum(steps + 1))
            if samples_used > MAX_SWEEP_SAMPLES:
                raise InvalidModel("This toolpath exceeds the quick warpage mesh budget.")
            counts = steps + 1
            owner = np.repeat(np.arange(len(batch)), counts)
            local = np.arange(len(owner)) - np.repeat(np.cumsum(counts) - counts, counts)
            coords = start[owner] + vector[owner] * (local / steps[owner])[:, None]
            indices = np.minimum(np.floor((coords - low) / pitch).astype(int), [nx - 1, ny - 1])
            occupied[group, indices[:, 0], indices[:, 1]] = True
            # Connect rasterized diagonal roads by faces instead of a single corner.
            continuous = owner[1:] == owner[:-1]
            occupied[group, indices[:-1, 0][continuous], indices[1:, 1][continuous]] = True
    cells = np.argwhere(occupied)[:, [1, 2, 0]]
    if len(cells) > MAX_CELLS:
        raise InvalidModel("The estimate mesh exceeds its size budget. Try a smaller part.")
    _, components = label(occupied)
    if components != 1:
        raise InvalidModel("The estimate requires one connected part. Slice one model at a time.")
    for group in range(1, len(bands)):
        labels, n = label(occupied[group])
        if len(np.unique(labels[occupied[group] & occupied[group - 1]])) != n:
            raise InvalidModel("A layer group is detached in the estimate mesh. Try a simpler bed-supported shape.")
    z = np.asarray([0.0, *(band[-1] for band in bands)])
    nodes, elements = np.unique((cells[:, None, :] + HEX_OFFSETS).reshape(-1, 3), axis=0, return_inverse=True)
    points = np.column_stack((low + nodes[:, :2] * pitch, z[nodes[:, 2]]))
    return points, elements.reshape(-1, 8), cells[:, 2], pitch


def release_anchors(points, base):
    xy = points[base, :2]
    a = 0
    b = int(np.argmax(np.linalg.norm(xy - xy[a], axis=1)))
    axis = xy[b] - xy[a]
    c = int(np.argmax(np.abs(axis[0] * (xy[:, 1] - xy[a, 1]) - axis[1] * (xy[:, 0] - xy[a, 0]))))
    dof_b = 2 if abs(axis[0]) > abs(axis[1]) else 1
    return [(base[a], 1, 3), (base[b], dof_b, dof_b), (base[b], 3, 3), (base[c], 3, 3)]


def write_deck(path, points, elements, layers, options):
    base = np.flatnonzero(points[:, 2] == 0)
    group_count = int(layers.max()) + 1
    shrink = np.asarray([-options.inPlaneShrinkagePercent / 100, -options.inPlaneShrinkagePercent / 100,
                         -options.throughLayerShrinkagePercent / 100])
    with path.open("w", encoding="ascii", newline="\n") as output:
        output.write("*HEADING\nXR3D calibrated strain estimate\n*NODE,NSET=ALLN\n")
        for i, point in enumerate(points, 1):
            output.write(f"{i}," + ",".join(f"{coordinate:.10g}" for coordinate in point) + "\n")
        output.write("*ELEMENT,TYPE=C3D8,ELSET=PART\n")
        for i, element in enumerate(elements, 1):
            output.write(f"{i}," + ",".join(str(node + 1) for node in element) + "\n")
        output.write("*NSET,NSET=BED\n")
        for chunk in range(0, len(base), 12):
            output.write(",".join(str(node + 1) for node in base[chunk:chunk + 12]) + "\n")
        for group in range(group_count):
            output.write(f"*ELSET,ELSET=G{group}\n")
            ids = np.flatnonzero(layers == group) + 1
            for chunk in range(0, len(ids), 12):
                output.write(",".join(map(str, ids[chunk:chunk + 12])) + "\n")
            # A uniform stiffness scale cancels from this displacement-only, force-free solve.
            output.write(f"*MATERIAL,NAME=M{group}\n*ELASTIC\n1.,{options.poissonsRatio}\n")
            output.write("*EXPANSION,TYPE=ORTHO,ZERO=0.\n")
            # Temperature is a synthetic step parameter encoding the imposed eigenstrain.
            # For each group strain is zero before deposition and constant after contraction.
            output.write(f"0.,0.,0.,{group}.\n")
            for stage in range(group + 1, group_count + 1):
                coefficients = ",".join(f"{value / stage:.12g}" for value in shrink)
                output.write(f"{coefficients},{stage}.\n")
            output.write(f"*SOLID SECTION,ELSET=G{group},MATERIAL=M{group}\n")
        output.write("*INITIAL CONDITIONS,TYPE=TEMPERATURE\nALLN,0.\n*BOUNDARY\nBED,1,3,0.\n")
        # Quadrature-point activation changes only between static steps.
        # CalculiX requires NLGEOM for stress-free activation of deposited groups.
        output.write("*STEP,NLGEOM\n*STATIC\n")
        if group_count > 1:
            output.write("*MODEL CHANGE,TYPE=ELEMENT,REMOVE\n")
            output.write(",\n".join(f"G{group}" for group in range(1, group_count)) + "\n")
        output.write("*TEMPERATURE\nALLN,1.\n*END STEP\n")
        for group in range(1, group_count):
            output.write("*STEP\n*STATIC\n*MODEL CHANGE,TYPE=ELEMENT,ADD=STRAIN FREE\n")
            output.write(f"G{group}\n*END STEP\n")
            output.write(f"*STEP\n*STATIC\n*TEMPERATURE\nALLN,{group + 1}.\n*END STEP\n")
        output.write("*STEP\n*STATIC\n*BOUNDARY,OP=NEW\n")
        for node, first, last in release_anchors(points, base):
            output.write(f"{node + 1},{first},{last},0.\n")
        output.write("*NODE FILE\nU\n*EL FILE,GLOBAL=YES\nS,E\n*END STEP\n")


def prepare(folder):
    options = WarpageOptions.model_validate_json((folder / "request.json").read_text(encoding="utf-8"))
    paths = read_deposition(folder / "toolpath.gcode")
    points, elements, groups, pitch = raster_mesh(paths, options)
    write_deck(folder / "analysis.inp", points, elements, groups, options)
    np.savez(folder / "mesh.npz", points=points, elements=elements, layers=len(paths),
             groups=int(groups.max()) + 1, pitch=pitch)


def convert(folder):
    with np.load(folder / "mesh.npz") as grid:
        points, elements = grid["points"], grid["elements"]
        layers, groups, pitch = int(grid["layers"]), int(grid["groups"]), float(grid["pitch"])
    displacement, _, _ = read_frd(folder / "analysis.frd", len(points))
    base = points[:, 2] == 0
    planar = np.column_stack((points[:, :2] - points[base, :2].mean(axis=0), np.ones(len(points))))
    tilt = np.linalg.lstsq(planar[base], displacement[base, 2], rcond=None)[0]
    displacement[:, 2] -= planar @ tilt
    # Remove the same infinitesimal rigid rotation from the in-plane components.
    displacement[:, :2] += points[:, 2, None] * tilt[:2]
    quads = elements[:, HEX_FACES].reshape(-1, 4)
    _, first, counts = np.unique(np.sort(quads, axis=1), axis=0, return_index=True, return_counts=True)
    triangles = quads[first[counts == 1]][:, [[0, 1, 2], [0, 2, 3]]].reshape(-1, 3)
    surface, faces = preview_surface(points, triangles, displacement)
    surface = surface.astype("<f4")
    if not np.isfinite(surface).all():
        raise InvalidModel("The FEA solver did not produce a valid warpage preview.")
    base_variation = float(np.ptp(displacement[base, 2]))
    maximum = float(np.max(np.abs(displacement[:, 2])))
    (folder / "warpage.bin").write_bytes(
        struct.pack("<4sIIIIfff", b"XRW1", len(surface), len(faces), layers, groups, pitch, base_variation, maximum)
        + surface.tobytes() + faces.astype("<i4").tobytes()
    )


if __name__ == "__main__":
    operation, folder_path = sys.argv[1:]
    work = Path(folder_path)
    try:
        (prepare if operation == "prepare" else convert)(work)
    except (InvalidModel, ValueError) as error:
        (work / "invalid-model.txt").write_text(str(error), encoding="utf-8")
        raise SystemExit(2) from error
