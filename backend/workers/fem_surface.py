"""Prepare an STL boundary for review before selecting FEM boundary conditions."""

import json
from pathlib import Path
import sys

import numpy as np
from scipy import ndimage
from skimage.measure import marching_cubes
import trimesh

from backend.services.fem import InvalidModel
from backend.workers.fem_geometry import (
    MAX_STL_TRIANGLES, has_surface_overlap, repair_intersections, sampled_deviation, validate_stl_solid,
)

MAX_VOXELS = 6_000_000
MAX_SAMPLED_FACES = 2_000_000
MAX_BOUNDARY_CELLS = 200_000
MAX_PREPARATION_TRIANGLES = 400_000
PADDING = 3


def remove_exterior_debris(mesh):
    components = trimesh.graph.connected_components(mesh.face_adjacency, nodes=np.arange(len(mesh.faces)))
    if len(components) == 1:
        return mesh, 0
    areas = mesh.area_faces
    largest = max(components, key=lambda faces: areas[faces].sum())
    main = mesh.submesh([largest], append=True)
    remaining = len(mesh.faces) - len(largest)
    if float(mesh.area - main.area) > main.area * .005:
        raise InvalidModel("The model contains multiple substantial surfaces. Isolate the single part you want to analyze.")
    if main.scale <= 0:
        raise InvalidModel("The main surface has no usable size")
    for faces in components:
        if faces is largest:
            continue
        points = mesh.triangles[faces].reshape(-1, 3)
        bounds = np.array([points.min(axis=0), points.max(axis=0)])
        outside = np.any((bounds[0] > main.bounds[1]) | (bounds[1] < main.bounds[0]))
        if not outside or np.linalg.norm(bounds[1] - bounds[0]) > .05 * main.scale:
            raise InvalidModel("A separate surface may be part of the model. Isolate the intended solid before preparing it.")
    return main, remaining


def rebuild_surface(mesh, pitch):
    extent_cells = mesh.extents / pitch
    if not np.isfinite(extent_cells).all() or np.any(extent_cells > MAX_VOXELS):
        raise InvalidModel("The voxel grid is too large. Increase the voxel size.")
    grid = np.ceil(extent_cells).astype(np.int64) + 2 * PADDING + 3
    if np.prod(grid, dtype=np.float64) > MAX_VOXELS:
        raise InvalidModel("The voxel grid is too large. Increase the voxel size.")
    if min(extent_cells) < 4:
        raise InvalidModel("The part is too thin at this resolution. Use a smaller voxel size or repair the original surface.")

    triangles = mesh.triangles
    longest = np.linalg.norm(triangles - np.roll(triangles, 1, axis=1), axis=2).max(axis=1)
    depths = np.ceil(np.log2(np.maximum(1, longest / pitch)))
    if (depths > 10).any() or np.sum(4.0 ** depths) > MAX_SAMPLED_FACES:
        raise InvalidModel("Surface sampling exceeds the preparation budget. Use a larger voxel size or reduce mesh complexity.")
    voxels = mesh.voxelized(pitch, method="subdivide", edge_factor=1.0, max_iter=int(depths.max()) + 1)
    if np.prod(np.asarray(voxels.shape) + 2 * PADDING, dtype=np.float64) > MAX_VOXELS:
        raise InvalidModel("The voxel grid is too large. Increase the voxel size.")
    shell = np.pad(voxels.matrix, PADDING)
    thick_shell = ndimage.binary_dilation(shell)
    solid = ndimage.binary_fill_holes(thick_shell)
    if not np.any(solid & ~thick_shell):
        raise InvalidModel("The surface has gaps too large to recover a solid at this resolution. Repair the holes or try a larger voxel size.")
    # Undo the one-voxel expansion after it has sealed the small openings.
    solid = ndimage.binary_erosion(solid) | shell
    mixed = ndimage.maximum_filter(solid, size=2) ^ ndimage.minimum_filter(solid, size=2)
    if np.count_nonzero(mixed) > MAX_BOUNDARY_CELLS:
        raise InvalidModel("The rebuilt boundary exceeds the preparation budget. Increase the voxel size.")
    points, faces, _, _ = marching_cubes(solid.astype(np.float32), level=.5, spacing=(pitch,) * 3,
                                          allow_degenerate=False)
    points += voxels.transform[:3, 3] - PADDING * pitch
    candidate = trimesh.Trimesh(vertices=points, faces=faces, process=False)
    if len(candidate.faces) > MAX_STL_TRIANGLES:
        candidate = candidate.simplify_quadric_decimation(face_count=72_000)
    candidate.fix_normals()
    return candidate


def read_surface(source):
    try:
        with source.open("rb") as stream:
            if source.suffix.lower() == ".glb":
                scene = trimesh.load_scene(stream, file_type="glb", resolver={}, skip_materials=True)
                instance_faces = sum(len(scene.geometry[scene.graph[node][1]].faces)
                                     for node in scene.graph.nodes_geometry)
                if not 0 < instance_faces <= MAX_PREPARATION_TRIANGLES:
                    raise InvalidModel("FEM preparation supports up to 400,000 input triangles.")
                mesh = scene.to_geometry()
                # Match Android's glTF import: metres to mm, Y-up to Z-up.
                mesh.apply_transform([[1000, 0, 0, 0], [0, 0, -1000, 0], [0, 1000, 0, 0], [0, 0, 0, 1]])
                mesh.merge_vertices(merge_tex=True, merge_norm=True)
            else:
                mesh = trimesh.load_mesh(stream, file_type="stl")
    except InvalidModel:
        raise
    except (ValueError, TypeError, IndexError, KeyError, OverflowError) as error:
        raise InvalidModel("Provide a readable binary GLB or STL surface") from error
    if (not isinstance(mesh, trimesh.Trimesh) or not 0 < len(mesh.faces) <= MAX_PREPARATION_TRIANGLES
            or not np.isfinite(mesh.vertices).all()):
        raise InvalidModel("Provide a finite GLB or STL surface with at most 400,000 triangles")
    return mesh


def coarsen_solid(mesh):
    tolerance = float(mesh.extents.max()) * .001
    for count in (12_000, 32_000, 64_000):
        candidate = mesh.simplify_quadric_decimation(face_count=count)
        try:
            validate_stl_solid(candidate)
            if (candidate.euler_number != mesh.euler_number
                    or abs(candidate.volume - mesh.volume) > min(mesh.volume * .01, mesh.area * tolerance)
                    or has_surface_overlap(candidate)):
                continue
            deviation = max(sampled_deviation(mesh, candidate), sampled_deviation(candidate, mesh))
            if np.isfinite(deviation) and deviation <= tolerance:
                return candidate, deviation
        except InvalidModel:
            continue
    raise InvalidModel("Could not reduce the solid within the surface tolerance. Simplify the source in a mesh editor.")


def solid_exterior(mesh):
    groups = trimesh.graph.connected_components(mesh.face_adjacency, nodes=np.arange(len(mesh.faces)))
    if len(groups) < 2:
        return None
    if len(groups) > 64:
        raise InvalidModel("Too many separate surfaces to identify an exterior. Isolate the part in a mesh editor.")
    areas = mesh.area_faces
    largest = max(groups, key=lambda faces: areas[faces].sum())
    outer = mesh.submesh([largest], append=True, repair=False)
    outer.fix_normals()
    if not outer.is_volume:
        raise InvalidModel("Exterior as solid needs a closed outer shell.")
    candidate, deviation = coarsen_solid(outer) if len(outer.faces) > MAX_STL_TRIANGLES else (outer, 0.0)
    validate_stl_solid(candidate)
    if has_surface_overlap(candidate):
        raise InvalidModel("The exterior has overlapping triangles.")
    debris_triangles = 0
    debris_area = 0.0
    for group in groups:
        if group is largest:
            continue
        vertices = mesh.vertices[np.unique(mesh.faces[group])]
        if np.any(vertices.min(axis=0) <= outer.bounds[0]) or np.any(vertices.max(axis=0) >= outer.bounds[1]):
            raise InvalidModel("A separate surface extends outside the exterior. Isolate the part in a mesh editor.")
        samples = vertices[np.linspace(0, len(vertices) - 1, min(384, len(vertices)), dtype=int)]
        if all(candidate.contains(batch).all() for batch in np.array_split(samples, min(12, len(samples)))):
            continue
        debris_area += areas[group].sum()
        if (debris_area > outer.area * .0001 or
                trimesh.proximity.closest_point(candidate, samples)[1].max() > outer.extents.max() * .001):
            raise InvalidModel("A separate surface is outside or intersects the exterior. Isolate the part in a mesh editor.")
        debris_triangles += len(group)
    return candidate, deviation, len(mesh.faces) - len(outer.faces) - debris_triangles, debris_triangles


def prepare_surface(source, pitch=None, exterior_as_solid=False):
    mesh = read_surface(source)
    original_faces = len(mesh.faces)
    if (original_faces <= MAX_STL_TRIANGLES and mesh.is_volume and mesh.body_count == 1
            and mesh.nondegenerate_faces(height=0).all() and not has_surface_overlap(mesh)):
        validate_stl_solid(mesh)
        return mesh, {"method": "validated", "inputTriangles": original_faces, "outputTriangles": original_faces,
                      "removedDebrisTriangles": 0, "sampledDeviationMm": 0.0}

    mesh.update_faces(mesh.unique_faces() & mesh.nondegenerate_faces(height=0))
    mesh.remove_unreferenced_vertices()
    if not len(mesh.faces) or mesh.scale <= 0 or not np.isfinite(mesh.scale):
        raise InvalidModel("No usable surface triangles remain after cleanup")
    if exterior_as_solid:
        exterior = solid_exterior(mesh)
        if exterior is not None:
            candidate, deviation, interior_triangles, debris = exterior
            return candidate, {"method": "outer-solid", "inputTriangles": original_faces,
                               "outputTriangles": len(candidate.faces), "removedDebrisTriangles": debris,
                               "omittedInteriorTriangles": interior_triangles, "sampledDeviationMm": deviation}
    mesh, debris = remove_exterior_debris(mesh)
    mesh.fix_normals()
    if len(mesh.faces) > MAX_STL_TRIANGLES and mesh.is_volume:
        candidate, deviation = coarsen_solid(mesh)
        return candidate, {"method": "coarsened", "inputTriangles": original_faces,
                           "outputTriangles": len(candidate.faces), "removedDebrisTriangles": debris,
                           "sampledDeviationMm": deviation}
    method = "cleaned"
    used_pitch = None

    try:
        validate_stl_solid(mesh)
        closed = True
    except InvalidModel:
        closed = False
    candidate = mesh if closed else None
    if closed and has_surface_overlap(mesh):
        try:
            candidate, _ = repair_intersections(mesh, min(1, mesh.scale * .0005))
            method = "cgal"
        except (ImportError, ValueError, RuntimeError):
            candidate = None
    if candidate is None:
        used_pitch = pitch if pitch is not None else max(mesh.extents) / 128
        if not np.isfinite(used_pitch) or not 0 < used_pitch <= 25:
            raise InvalidModel("Choose a voxel size greater than zero and at most 25 mm")
        candidate = rebuild_surface(mesh, used_pitch)
        method = "voxel"

    validate_stl_solid(candidate)
    if has_surface_overlap(candidate):
        raise InvalidModel("The prepared surface still has overlapping triangles")
    deviation = max(sampled_deviation(candidate, mesh), sampled_deviation(mesh, candidate)) if candidate is not mesh else 0.0
    if not np.isfinite(deviation) or (used_pitch is not None and deviation > 2 * used_pitch):
        raise InvalidModel("Surface reconstruction changed the model too much. Try a finer voxel size or repair the original surface.")
    report = {"method": method, "inputTriangles": original_faces, "outputTriangles": len(candidate.faces),
              "removedDebrisTriangles": debris, "sampledDeviationMm": deviation}
    if used_pitch is not None:
        report["voxelSizeMm"] = used_pitch
    return candidate, report


def main():
    folder = Path(sys.argv[1])
    try:
        options = json.loads((folder / "prepare.json").read_text(encoding="utf-8"))
        candidate, report = prepare_surface(folder / options["filename"], options["pitch"], options["exteriorAsSolid"])
        staged = folder / "prepared.stl"
        candidate.export(staged)
        # Validate the binary STL round trip as it will enter the solver.
        from backend.workers.fem_geometry import read_stl

        read_stl(staged)
        (folder / "report.json").write_text(json.dumps(report, allow_nan=False), encoding="utf-8")
    except InvalidModel as error:
        (folder / "invalid-model.txt").write_text(str(error), encoding="utf-8")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
