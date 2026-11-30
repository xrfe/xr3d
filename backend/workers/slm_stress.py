"""Part-scale LPBF inherent strain and elastic-plastic equilibrium in CalculiX."""
import json
from pathlib import Path
import re
import struct
import sys
from zipfile import ZIP_DEFLATED, ZipFile

import numpy as np
from scipy.ndimage import label
import trimesh

from backend.services.fem import InvalidModel
from backend.services.slm_stress import SlmStressOptions
from backend.workers.fem import preview_surface, write_array
from backend.workers.warpage import HEX_FACES, HEX_OFFSETS, release_anchors

MAX_CELLS = 24_000


def edges(stop, pitch, special=()):
    grid = np.r_[np.arange(0, stop, pitch), stop]
    for value in special:
        grid = grid[np.abs(grid - value) > 1e-7]
        grid = np.sort(np.r_[grid, value])
    return grid


def mesh_model(path, options):
    surface = trimesh.load_mesh(path, file_type="stl")
    if not surface.is_volume or len(surface.faces) > 80_000:
        raise InvalidModel("Provide a closed, consistently oriented STL with at most 80,000 triangles.")
    origin = surface.bounds[0]
    surface.apply_translation(-origin)
    sx, sy, sz = surface.extents
    pitch = options.elementSizeMm
    if not np.isfinite(surface.extents).all() or min(surface.extents) <= 0 or max(surface.extents) > 500:
        raise InvalidModel("Use a solid up to 500 mm across, oriented with the build direction along +Z.")
    cut_x = options.cutBeforeXmm
    cut_z = options.cutHeightMm
    cut_top = cut_z + options.cutKerfMm
    if cut_top >= sz or (cut_x is not None and cut_x >= sx):
        raise InvalidModel("The cut must pass through the model. Omit the X limit for a full cut.")
    x = edges(sx, pitch, () if cut_x is None else (cut_x,))
    y = edges(sy, pitch)
    z = edges(sz, pitch, (cut_z, cut_top))
    margin = options.plateMarginMm
    if margin:
        x = np.r_[-margin, x, sx + margin]
        y = np.r_[-margin, y, sy + margin]
    plate_layers = 3
    z = np.r_[np.linspace(-options.plateThicknessMm, 0, plate_layers, endpoint=False), z]
    shape = tuple(len(axis) - 1 for axis in (x, y, z))
    if np.prod(shape) > MAX_CELLS:
        raise InvalidModel("The SLM estimate mesh exceeds its size budget. Increase the element size.")
    centers = [(axis[1:] + axis[:-1]) / 2 for axis in (x, y, z)]
    coords = np.stack(np.meshgrid(*centers, indexing="ij"), axis=-1)
    plate = coords[..., 2] < 0
    interior = ((coords[..., 0] > 0) & (coords[..., 0] < sx) &
                (coords[..., 1] > 0) & (coords[..., 1] < sy) & ~plate)
    printed = np.zeros(shape, bool)
    candidates = coords[interior]
    if len(candidates):
        printed[interior] = np.concatenate([surface.contains(batch) for batch in np.array_split(
            candidates, max(1, int(np.ceil(len(candidates) / 1000))))])
    if not printed.any() or not printed[:, :, plate_layers].any():
        raise InvalidModel("The estimate mesh found no part contact with the plate. Reduce the element size.")
    if label(plate | printed)[1] != 1:
        raise InvalidModel("The estimate mesh has a detached region. Check supports or reduce the element size.")
    cell_volumes = np.diff(x)[:, None, None] * np.diff(y)[None, :, None] * np.diff(z)[None, None, :]
    if abs(cell_volumes[printed].sum() / surface.volume - 1) > .15:
        raise InvalidModel("The coarse grid missed too much of the part volume. Reduce the element size.")
    kerf = printed & (coords[..., 2] >= cut_z) & (coords[..., 2] < cut_top)
    if cut_x is not None:
        kerf &= coords[..., 0] < cut_x
    if not kerf.any():
        raise InvalidModel("The cut does not intersect a printed region.")
    region_labels, _ = label((plate | printed) & ~kerf)
    retained = printed & ~kerf
    free_labels = set(region_labels[retained]) - {region_labels[0, 0, 0]}
    if len(free_labels) > 1 or (cut_x is not None and free_labels):
        raise InvalidModel("The specified cut detaches multiple pieces or releases a nominally partial cut.")
    upper = retained & (coords[..., 2] >= cut_top)
    if cut_x is None and (not free_labels or not np.all(np.isin(region_labels[upper], list(free_labels)))):
        raise InvalidModel("The cut did not free a connected part. Adjust the cut height or supports.")

    mask = plate | printed
    ijk = np.argwhere(mask)
    nodes, elements = np.unique((ijk[:, None, :] + HEX_OFFSETS).reshape(-1, 3), axis=0, return_inverse=True)
    points = np.column_stack([axis[nodes[:, i]] for i, axis in enumerate((x, y, z))])
    elements = elements.reshape(-1, 8)
    # Build groups cover physical layers, with element rows assigned in Z order.
    physical_layers = max(2, int(np.ceil(sz / options.layerThicknessMm - 1e-9)))
    active_rows = np.flatnonzero(printed.any(axis=(0, 1)))
    groups = [row for row in np.array_split(active_rows, min(options.layerGroups, len(active_rows), physical_layers)) if len(row)]
    if len(groups) < 2:
        raise InvalidModel("The simulation needs at least two activation groups. Reduce the element size.")
    group = np.full(shape, -1, dtype=int)
    angles = []
    previous = plate.copy()
    pending = []
    for rows in groups:
        pending.extend(rows)
        new = np.zeros(shape, bool)
        new[:, :, pending] = printed[:, :, pending]
        if label(previous | new)[1] != 1:
            continue
        group[new] = len(angles)
        start = int(round(z[pending[0]] / options.layerThicknessMm))
        stop = min(physical_layers, max(start + 1, int(round(z[pending[-1] + 1] / options.layerThicknessMm))))
        angles.append((start, stop))
        previous |= new
        pending.clear()
    if len(angles) < 2:
        raise InvalidModel("The grid could not form two connected deposition groups. Reduce the element size.")
    after_part = upper if cut_x is None else retained
    return (points, elements, group[mask], kerf[mask], after_part[mask], angles, physical_layers)


def effective_strain(options, start, stop):
    parallel, transverse, vertical = np.asarray(options.inherentStrainPercent) / 100
    hatch = np.deg2rad(options.hatchAngleDeg + np.arange(start, stop) * options.layerRotationDeg)
    mean = (parallel + transverse) / 2
    axis = ((parallel - transverse) / 2) * np.exp(2j * hatch).mean()
    return [mean + abs(axis), mean - abs(axis), vertical], np.angle(axis) / 2


def write_set(output, keyword, name, indices):
    output.write(f"*{keyword},{keyword}={name}\n")
    for offset in range(0, len(indices), 12):
        output.write(",".join(str(index + 1) for index in indices[offset:offset + 12]) + "\n")


def material(output, name, options):
    output.write(f"*MATERIAL,NAME={name}\n*ELASTIC\n{options.youngsModulusMpa},{options.poissonsRatio}\n")
    output.write("*PLASTIC,HARDENING=ISOTROPIC\n")
    output.write(f"{options.yieldMpa},0.\n{options.yieldMpa + .1 * options.hardeningMpa},.1\n")


def write_deck(path, points, elements, groups, kerf, after, angles, options):
    fixed = np.flatnonzero(points[:, 2] == points[:, 2].min())
    with path.open("w", encoding="ascii", newline="\n") as output:
        output.write("*HEADING\nXR3D SLM quasi-static inherent strain\n*NODE,NSET=ALLN\n")
        for i, point in enumerate(points, 1):
            output.write(f"{i}," + ",".join(f"{value:.10g}" for value in point) + "\n")
        output.write("*ELEMENT,TYPE=C3D8\n")
        for i, element in enumerate(elements, 1):
            output.write(f"{i}," + ",".join(str(node + 1) for node in element) + "\n")
        write_set(output, "NSET", "CLAMP", fixed)
        write_set(output, "NSET", "PRINTN", np.unique(elements[groups >= 0]))
        write_set(output, "ELSET", "PRINTED", np.flatnonzero(groups >= 0))
        write_set(output, "ELSET", "PLATE", np.flatnonzero(groups < 0))
        write_set(output, "ELSET", "KERF", np.flatnonzero(kerf))
        material(output, "SUBSTRATE", options)
        output.write("*SOLID SECTION,ELSET=PLATE,MATERIAL=SUBSTRATE\n")
        for group, (start, stop) in enumerate(angles, 1):
            write_set(output, "ELSET", f"G{group}", np.flatnonzero(groups == group - 1))
            strain, angle = effective_strain(options, start, stop)
            cx, sx = np.cos(angle), np.sin(angle)
            output.write(f"*ORIENTATION,NAME=R{group}\n{cx:.12g},{sx:.12g},0.,{-sx:.12g},{cx:.12g},0.\n")
            material(output, f"M{group}", options)
            output.write(f"*EXPANSION,TYPE=ORTHO,ZERO=0.\n0.,0.,0.,{group - 1}.\n")
            # Tabulate the secant coefficient within each step. CalculiX interpolates
            # the coefficient, so integer steps alone overshoot the already applied strain.
            subdivisions = 8
            for interval in range((group - 1) * subdivisions + 1, len(angles) * subdivisions + 1):
                stage = interval / subdivisions
                fraction = min(stage - group + 1, 1)
                output.write(",".join(f"{value * fraction / stage:.12g}" for value in strain) + f",{stage:.8f}\n")
            output.write(f"*SOLID SECTION,ELSET=G{group},MATERIAL=M{group},ORIENTATION=R{group}\n")
        output.write("*INITIAL CONDITIONS,TYPE=TEMPERATURE\nALLN,0.\n*BOUNDARY\nCLAMP,1,3,0.\n")
        output.write("*STEP,NLGEOM\n*STATIC\n1.,1.\n*MODEL CHANGE,TYPE=ELEMENT,REMOVE\n")
        output.write(",\n".join(f"G{i}" for i in range(1, len(angles) + 1)) + "\n*END STEP\n")
        for group in range(1, len(angles) + 1):
            output.write(f"*STEP\n*STATIC\n1.,1.\n*MODEL CHANGE,TYPE=ELEMENT,ADD=STRAIN FREE\nG{group}\n*END STEP\n")
            output.write(f"*STEP\n*STATIC\n1.,1.\n*TEMPERATURE\nALLN,{group}.\n")
            if group == len(angles):
                save_stage(output)
            output.write("*END STEP\n")
        output.write("*STEP\n*STATIC\n1.,1.\n*MODEL CHANGE,TYPE=ELEMENT,REMOVE\nKERF\n")
        if options.cutBeforeXmm is None:
            retained = np.unique(elements[after])
            base = retained[points[retained, 2] == points[retained, 2].min()]
            if len(base) < 3 or np.linalg.matrix_rank(points[base, :2] - points[base[0], :2]) < 2:
                raise InvalidModel("The released part lacks a stable reference plane.")
            output.write("*BOUNDARY,FIXED\n")
            for node, start, stop in release_anchors(points, base):
                output.write(f"{node + 1},{start},{stop}\n")
        save_stage(output)
        output.write("*END STEP\n")


def save_stage(output):
    output.write("*NODE PRINT,NSET=PRINTN,FREQUENCY=999999\nU\n")
    output.write("*EL PRINT,ELSET=PRINTED,GLOBAL=YES,FREQUENCY=999999\nS,PEEQ\n")


def prepare(folder):
    options = SlmStressOptions.model_validate_json((folder / "request.json").read_text(encoding="utf-8"))
    points, elements, groups, kerf, after, angles, layers = mesh_model(folder / "model.stl", options)
    write_deck(folder / "analysis.inp", points, elements, groups, kerf, after, angles, options)
    np.savez(folder / "mesh.npz", points=points, elements=elements, groups=groups, after=after,
             layer_groups=len(angles), layers=layers)


def read_stages(path, nodes, cells):
    stages = {}
    field = None
    time = re.compile(r"and time\s+([-.0-9Ee+]+)")
    with path.open(encoding="ascii") as stream:
        for line in stream:
            key = line.strip()
            match = time.search(key)
            if match:
                section = key.split("(", 1)[0].strip()
                field = {"displacements": "u", "stresses": "s", "equivalent plastic strain": "p"}.get(section)
                if field is not None:
                    stage = stages.setdefault(float(match[1]), {})
                    values = stage.setdefault(field, np.full(
                        (nodes, 3) if field == "u" else (cells, 8, 6 if field == "s" else 1), np.nan))
                continue
            values_text = key.split()
            if field and values_text and values_text[0].isdigit():
                if field == "u":
                    values[int(values_text[0]) - 1] = list(map(float, values_text[1:4]))
                else:
                    values[int(values_text[0]) - 1, int(values_text[1]) - 1] = list(map(float, values_text[2:]))
    complete = [stage for _, stage in sorted(stages.items()) if {"u", "s", "p"} <= stage.keys()]
    if len(complete) < 2:
        raise InvalidModel("The FEA solver did not return both attached and released stress results.")
    return complete[-2:]


def stage_result(points, elements, mask, solution):
    cells = elements[mask]
    integration = solution["s"][mask]
    equivalent = solution["p"][mask, :, 0]
    nodes, indices = np.unique(cells, return_inverse=True)
    cells = indices.reshape(-1, 8)
    displacement = solution["u"][nodes]
    if not all(np.isfinite(data).all() for data in (integration, equivalent, displacement)):
        raise InvalidModel("The FEA solver returned an incomplete stress field.")
    quads = cells[:, HEX_FACES].reshape(-1, 4)
    _, first, counts = np.unique(np.sort(quads, axis=1), axis=0, return_index=True, return_counts=True)
    triangles = quads[first[counts == 1]][:, [[0, 1, 2], [0, 2, 3]]].reshape(-1, 3)
    stress = integration.mean(axis=1)
    plastic = equivalent.max(axis=1)
    components = np.zeros((len(nodes), 4))
    node_counts = np.zeros(len(nodes))
    np.add.at(components, cells.ravel(), np.repeat(np.column_stack((stress[:, :3], plastic)), 8, axis=0))
    np.add.at(node_counts, cells.ravel(), 1)
    components /= node_counts[:, None]
    preview, faces = preview_surface(points[nodes], triangles, np.column_stack((displacement, components)))
    return nodes, cells, stress, plastic, preview, faces


def write_vtu(path, points, cells, displacement, stress, plastic):
    with path.open("w", encoding="ascii", newline="\n") as output:
        output.write('<?xml version="1.0"?>\n<VTKFile type="UnstructuredGrid" version="0.1" byte_order="LittleEndian">\n')
        output.write(f'<UnstructuredGrid><Piece NumberOfPoints="{len(points)}" NumberOfCells="{len(cells)}">\n')
        output.write('<PointData Vectors="DisplacementMm">\n')
        write_array(output, "DisplacementMm", displacement)
        output.write("</PointData><CellData>\n")
        write_array(output, "StressComponentsMPa_XX_YY_ZZ_XY_XZ_YZ", stress)
        write_array(output, "EquivalentPlasticStrain", plastic)
        output.write("</CellData><Points>\n")
        write_array(output, "Coordinates", points)
        output.write("</Points><Cells>\n")
        write_array(output, "connectivity", cells, "Int32")
        write_array(output, "offsets", np.arange(1, len(cells) + 1) * 8, "Int32")
        write_array(output, "types", np.full(len(cells), 12), "UInt8")
        output.write("</Cells></Piece></UnstructuredGrid></VTKFile>\n")


def convert(folder):
    with np.load(folder / "mesh.npz") as mesh:
        points, elements, groups, after = (mesh[key] for key in ("points", "elements", "groups", "after"))
        summary = {"physicalLayers": int(mesh["layers"]), "layerGroups": int(mesh["layer_groups"])}
    attached, released = read_stages(folder / "analysis.dat", len(points), len(elements))
    with ZipFile(folder / "slm-stress.zip", "w", compression=ZIP_DEFLATED, compresslevel=3) as bundle:
        for stage, mask, solution in (("attached", groups >= 0, attached), ("released", after, released)):
            nodes, cells, stress, plastic, preview, faces = stage_result(points, elements, mask, solution)
            vtu = folder / f"{stage}.vtu"
            write_vtu(vtu, points[nodes], cells, solution["u"][nodes], stress, plastic)
            bundle.write(vtu, vtu.name)
            bundle.writestr(f"{stage}.bin", struct.pack("<4sII", b"XRS1", len(preview), len(faces)) +
                            preview.astype("<f4").tobytes() + faces.astype("<i4").tobytes())
        bundle.writestr("summary.json", json.dumps(summary))


if __name__ == "__main__":
    operation, folder_name = sys.argv[1:]
    folder = Path(folder_name)
    try:
        {"prepare": prepare, "convert": convert}[operation](folder)
    except (InvalidModel, ValueError) as error:
        (folder / "invalid-model.txt").write_text(str(error), encoding="utf-8")
        raise SystemExit(2) from error
