"""Coarse PLA heat transfer followed by grouped, quasi-static thermoelastic analyses."""
import json
from pathlib import Path
import struct
import sys
from zipfile import ZIP_DEFLATED, ZipFile

import numpy as np
from scipy.sparse import coo_matrix, diags
from scipy.sparse.linalg import factorized

from backend.services.fem import InvalidModel
from backend.services.thermal import ThermalOptions
from backend.workers.fem import preview_surface, read_frd
from backend.workers.warpage import HEX_FACES, layer_bands, raster_mesh, read_deposition, release_anchors

# Provisional effective PLA properties for the coarse extrusion mesh. Units in the thermal network are SI.
LOCK_C = 60.
HEAT_CAPACITY = 1240. * 1800.
CONDUCTIVITY = np.array([.15, .15, .10])
FACE_AXES = np.array([2, 2, 1, 0, 1, 0])
BED_CONTACT = 130.


def geometry_faces(elements):
    faces = elements[:, HEX_FACES].reshape(-1, 4)
    _, inverse, counts = np.unique(np.sort(faces, axis=1), axis=0, return_inverse=True, return_counts=True)
    owners = np.repeat(np.arange(len(elements)), 6)
    order = np.argsort(inverse, kind="stable")
    pairs = order[np.searchsorted(inverse[order], np.flatnonzero(counts == 2))[:, None] + [0, 1]]
    return faces, owners, pairs, counts[inverse] == 1


def nodal_temperature(elements, cell_values, node_count):
    nodes = elements.ravel()
    weights = np.bincount(nodes, minlength=node_count)
    totals = np.bincount(nodes, weights=np.repeat(cell_values, 8), minlength=node_count)
    return np.divide(totals, weights, out=np.full(node_count, LOCK_C), where=weights > 0)


def boundary_at(samples, field, time, default):
    readings = [(s.seconds, getattr(s, field)) for s in samples if getattr(s, field) is not None]
    if not readings or time < readings[0][0]:
        return default
    seconds, values = zip(*readings)
    return float(np.interp(time, seconds, values))


def heat_history(points, elements, group, times, fans, options):
    faces, owners, pairs, outside = geometry_faces(elements)
    dimensions = np.ptp(points[elements], axis=1) * .001
    volume = np.prod(dimensions, axis=1)
    face_area = np.repeat(volume, 6) / dimensions[owners, np.tile(FACE_AXES, len(elements))]
    bed = outside & np.all(points[faces, 2] == 0., axis=1)
    left, right = owners[pairs].T
    axis = FACE_AXES[pairs[:, 0] % 6]
    length = (dimensions[left, axis] + dimensions[right, axis]) * .5
    conductance = CONDUCTIVITY[axis] * face_area[pairs[:, 0]] / length
    temp = np.full(len(elements), options.roomC)
    results = []
    for band, (start, stop) in enumerate(zip(times, times[1:])):
        active = int(np.searchsorted(group, band + 1))
        added = group[:active] == band
        reading = boundary_at(options.samples, "nozzleC", start, options.nozzleSetC)
        if start >= options.elapsedSeconds or reading < 140:
            reading = options.nozzleSetC
        temp[:active][added] = reading - 20.  # Effective deposition temperature after extrusion.
        links = (left < active) & (right < active)
        ends = np.concatenate((left[links], right[links]))
        other = np.concatenate((right[links], left[links]))
        rates = np.tile(conductance[links], 2)
        conduction = coo_matrix((-rates, (ends, other)), shape=(active, active)).tocsc()
        total_flux = np.bincount(ends, weights=rates, minlength=active)
        exposed = outside.copy()
        exposed[pairs[~links].ravel()] = True
        ambient_faces = exposed & ~bed & (owners < active)
        bed_faces = bed & (owners < active)
        air_loss = np.bincount(owners[ambient_faces], weights=face_area[ambient_faces], minlength=active)
        air_loss *= 10. + 22. * fans[band]
        bed_loss = np.bincount(owners[bed_faces], weights=face_area[bed_faces], minlength=active) * BED_CONTACT
        # Short steps capture early cooling. Larger implicit steps cover the rest of the layer group.
        duration = max(stop - start, .03)
        cuts = np.unique(np.clip([0., .25, 1., 3., 8., duration / 3, duration / 2, duration], 0., duration))
        for t0, t1 in zip(cuts, cuts[1:]):
            mid = start + (t0 + t1) / 2
            bed_c = (boundary_at(options.samples, "bedC", mid, options.bedSetC)
                     if mid <= options.elapsedSeconds else options.bedSetC)
            inertia = HEAT_CAPACITY * volume[:active] / (t1 - t0)
            system = conduction + diags(total_flux + inertia + air_loss + bed_loss, format="csc")
            source = inertia * temp[:active] + air_loss * options.roomC + bed_loss * bed_c
            temp[:active] = factorized(system)(source)
        results.append(nodal_temperature(elements[:active], temp[:active], len(points)))
    return results


def write_deck(path, points, elements, groups, temperatures, released, room):
    base = np.flatnonzero(points[:, 2] == 0.)
    count = int(groups.max()) + 1
    with path.open("w", encoding="ascii", newline="\n") as out:
        out.write("*HEADING\nXR3D PLA thermal preview\n*NODE,NSET=ALLN\n")
        for index, (x, y, z) in enumerate(points, 1):
            out.write(f"{index},{x:.9g},{y:.9g},{z:.9g}\n")
        out.write("*ELEMENT,TYPE=C3D8,ELSET=PART\n")
        for index, element in enumerate(elements, 1):
            out.write(f"{index}," + ",".join(str(node + 1) for node in element) + "\n")
        out.write("*NSET,NSET=BED\n")
        for chunk in np.array_split(base + 1, max(1, (len(base) + 11) // 12)):
            out.write(",".join(map(str, chunk)) + "\n")
        for group in range(count):
            out.write(f"*ELSET,ELSET=G{group}\n")
            ids = np.flatnonzero(groups == group) + 1
            for chunk in np.array_split(ids, max(1, (len(ids) + 11) // 12)):
                out.write(",".join(map(str, chunk)) + "\n")
        out.write("*MATERIAL,NAME=PLA\n*ELASTIC\n2200.,0.35,25.\n1600.,0.35,50.\n500.,0.35,60.\n")
        out.write(f"*EXPANSION,TYPE=ORTHO,ZERO={LOCK_C}\n6.5e-5,6.5e-5,8.5e-5\n")
        out.write("*SOLID SECTION,ELSET=PART,MATERIAL=PLA\n")
        out.write(f"*INITIAL CONDITIONS,TYPE=TEMPERATURE\nALLN,{LOCK_C}\n*BOUNDARY\nBED,1,3,0.\n")
        out.write("*STEP,NLGEOM\n*STATIC\n*MODEL CHANGE,TYPE=ELEMENT,REMOVE\n")
        out.write(",".join(f"G{i}" for i in range(1, count)) + "\n*END STEP\n")
        for group, field in enumerate(temperatures):
            if group:
                out.write(f"*STEP\n*STATIC\n*MODEL CHANGE,TYPE=ELEMENT,ADD=STRAIN FREE\nG{group}\n*END STEP\n")
            out.write("*STEP\n*STATIC\n*TEMPERATURE\n")
            for index, degrees in enumerate(np.minimum(field, LOCK_C), 1):
                out.write(f"{index},{degrees:.6f}\n")
            if group == count - 1 and not released:
                out.write("*NODE FILE\nU\n*EL FILE,GLOBAL=YES\nS,E\n")
            out.write("*END STEP\n")
        if released:
            out.write(f"*STEP\n*STATIC\n*TEMPERATURE\nALLN,{room:.8g}\n*END STEP\n")
            out.write("*STEP\n*STATIC\n*BOUNDARY,OP=NEW\n")
            for node, first, last in release_anchors(points, base):
                out.write(f"{node + 1},{first},{last},0.\n")
            out.write("*NODE FILE\nU\n*EL FILE,GLOBAL=YES\nS,E\n*END STEP\n")


def prepare(folder):
    options = ThermalOptions.model_validate_json((folder / "request.json").read_bytes())
    paths, timeline = read_deposition(folder / "toolpath.gcode", timeline=True)
    heights = list(paths)
    if options.totalLayers != len(heights):
        raise InvalidModel("Printer layer counts do not match the part toolpath. Use a single bed-supported model without a raft.")
    cutoff = heights[options.completedLayers - 1]
    measured_end = timeline[cutoff][0]
    estimated_remaining = max(.1, timeline[heights[-1]][0] - measured_end)
    observed = {0.: 0.}
    for sample in options.samples:
        if sample.completedLayers:
            observed.setdefault(timeline[heights[sample.completedLayers - 1]][0], sample.seconds)
    observed.setdefault(measured_end, options.elapsedSeconds)
    counters = sorted(observed)
    complete_bands = layer_bands(heights, completed=options.completedLayers)
    for name, selection in (("now", heights[:options.completedLayers]), ("finish", heights)):
        bands = [band for band in complete_bands if band[-1] <= selection[-1]]
        points, elements, group, pitch = raster_mesh({z: paths[z] for z in selection}, options, bands=bands)
        ends = []
        for band in bands:
            time = timeline[band[-1]][0]
            ends.append(float(np.interp(time, counters, [observed[c] for c in counters])) if time < measured_end else
                        options.elapsedSeconds + (time - measured_end) / estimated_remaining
                        * (options.remainingSeconds or estimated_remaining))
        times = [0., *ends]
        fields = heat_history(points, elements, group, times, [timeline[band[-1]][1] for band in bands], options)
        modes = ("now", "stop") if name == "now" else ("finish",)
        for mode in modes:
            path = folder / mode
            path.mkdir()
            write_deck(path / "analysis.inp", points, elements, group, fields, mode != "now", options.roomC)
            np.savez(path / "mesh.npz", points=points, elements=elements, temperatures=fields[-1] if mode == "now" else
                     np.full(len(points), options.roomC), layers=len(selection), pitch=pitch)


def convert(folder):
    summary = {}
    with ZipFile(folder / "thermal.zip", "w", compression=ZIP_DEFLATED, compresslevel=3) as result:
        for mode in ("now", "stop", "finish"):
            path = folder / mode
            with np.load(path / "mesh.npz") as info:
                points, elements, temperature = info["points"], info["elements"], info["temperatures"]
                layers, pitch = int(info["layers"]), float(info["pitch"])
            displacement, stress, _ = read_frd(path / "analysis.frd", len(points))
            base = points[:, 2] == 0.
            xy = points[base, :2] - points[base, :2].mean(axis=0)
            plane = np.linalg.lstsq(np.column_stack((xy, np.ones(len(xy)))), displacement[base, 2], rcond=None)[0]
            relative_z = displacement[base, 2] - (xy @ plane[:2] + plane[2])
            xx, yy, zz, xy, yz, zx = stress.T
            mises = np.sqrt(((xx-yy)**2 + (yy-zz)**2 + (zz-xx)**2) / 2 + 3 * (xy**2 + yz**2 + zx**2))
            faces, _, _, outside = geometry_faces(elements)
            triangles = faces[outside][:, [[0, 1, 2], [0, 2, 3]]].reshape(-1, 3)
            values, indices = preview_surface(points, triangles, np.column_stack((displacement, temperature, mises)))
            values = values.astype("<f4")
            if not np.isfinite(values).all():
                raise InvalidModel("The thermal result exceeded the supported display range.")
            result.writestr(f"{mode}.bin", struct.pack("<4sII", b"XRT1", len(values), len(indices))
                            + values.tobytes() + indices.astype("<i4").tobytes())
            summary[mode] = {
                "layers": layers, "pitchMm": pitch, "baseFlatnessMm": float(np.ptp(relative_z)),
                "changeMm": (np.ptp(points + displacement, axis=0) - np.ptp(points, axis=0)).tolist(),
                "minC": float(temperature.min()), "maxC": float(temperature.max()),
                "peakStressMpa": float(mises.max()),
            }
        result.writestr("summary.json", json.dumps(summary, allow_nan=False))


if __name__ == "__main__":
    task, directory = sys.argv[1:]
    work = Path(directory)
    try:
        (prepare if task == "prepare" else convert)(work)
    except (InvalidModel, ValueError) as error:
        (work / "invalid-model.txt").write_text(str(error), encoding="utf-8")
        raise SystemExit(2) from error
