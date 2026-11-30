"""Run the public AMB2018-01 IN625 bridge with the XR3D SLM worker."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import numpy as np
from scipy.spatial import cKDTree

from backend.services.fem import solver_executable
from backend.workers.slm_stress import convert, prepare, read_stages

# Measured P3 values reproduced by Carraturo et al., Table 2.
RIDGE_X = .5 + 7 * np.arange(11)
MEASURED_UPLIFT = np.array([1.276, .997, .754, .551, .387, .250, .146, .065, .012, 0, .003])
REFERENCE = {
    "youngsModulusMpa": 208000, "poissonsRatio": .277, "yieldMpa": 725, "hardeningMpa": 757,
    "inherentStrainPercent": [-.3655, -.3655, .9504], "layerThicknessMm": .02, "layerRotationDeg": 90,
    "layerGroups": 24, "plateThicknessMm": 12.7, "plateMarginMm": 7, "cutHeightMm": 0,
    "cutKerfMm": .25, "cutBeforeXmm": 55,
}


def compare(folder, strains_file):
    with np.load(folder / "mesh.npz") as mesh:
        points, elements = mesh["points"], mesh["elements"]
        printed = mesh["groups"] >= 0
        groups = int(mesh["layer_groups"])
    options = json.loads((folder / "request.json").read_text(encoding="utf-8"))
    attached, cut = read_stages(folder / "analysis.dat", len(points), len(elements))
    node_ids = np.unique(elements[printed])
    sample = np.column_stack((np.repeat(RIDGE_X, 3), np.tile([1, 2.5, 4], 11), np.full(33, 12.5)))
    distance, ids = cKDTree(points[node_ids]).query(sample, k=4)
    weights = 1 / np.maximum(distance, 1e-7)
    lift = cut["u"][:, 2] - attached["u"][:, 2]
    predicted = (np.sum(lift[node_ids[ids]] * weights, axis=1) / weights.sum(axis=1)).reshape(-1, 3).mean(axis=1)
    measured = np.loadtxt(strains_file, skiprows=1, encoding="utf-8-sig")[:, [0, 1, 3, 2, 4]]
    prediction, coverage = strain_gauges(points, elements[printed], attached["s"][printed], measured, options)
    valid = (coverage >= .75) & np.isfinite(prediction).all(axis=1)
    observed = measured[valid, 2:] * 1e6
    simulated = prediction[valid] * 1e6
    return {
        "elementSizeMm": options["elementSizeMm"],
        "layerGroups": groups,
        "ridgeXmm": RIDGE_X.tolist(),
        "measuredUpliftMm": MEASURED_UPLIFT.tolist(),
        "predictedUpliftMm": predicted.tolist(),
        "ridgeMeanAbsoluteErrorMm": float(np.mean(np.abs(predicted - MEASURED_UPLIFT))),
        "maximumUpliftErrorMm": float(predicted[0] - MEASURED_UPLIFT[0]),
        "evaluatedGauges": int(valid.sum()),
        "totalGauges": int(len(measured)),
        "strainMeanAbsoluteErrorMicrostrain": np.mean(np.abs(simulated - observed), axis=0).tolist(),
        "measuredMeanMicrostrain": observed.mean(axis=0).tolist(),
        "predictedMeanMicrostrain": simulated.mean(axis=0).tolist(),
        "measuredMicrostrain": observed.tolist(),
        "predictedMicrostrain": simulated.tolist(),
    }


def strain_gauges(points, cells, integration, measured, options):
    # NIST's 1.5 mm gauge cube is rotated 45 degrees about Z.
    offsets = np.stack(np.meshgrid(*[np.linspace(-.6, .6, 5)] * 3, indexing="ij"), axis=-1).reshape(-1, 3)
    offsets[:, :2] = offsets[:, :2] @ (np.array([[1, 1], [-1, 1]]) / np.sqrt(2))
    centers = np.column_stack((measured[:, 0], np.full(len(measured), 2.5), measured[:, 1]))
    samples = centers[:, None, :] + offsets
    low = points[cells].min(axis=1)
    high = points[cells].max(axis=1)
    axes = [np.unique(np.r_[low[:, i], high[:, i]]) for i in range(3)]
    available = np.full(tuple(len(axis) for axis in axes), -1)
    available[tuple(np.searchsorted(axis, low[:, i]) for i, axis in enumerate(axes))] = np.arange(len(cells))
    indices = [np.searchsorted(axis, samples[..., i], side="right") - 1 for i, axis in enumerate(axes)]
    inside = np.logical_and.reduce([(ids >= 0) & (ids < len(axes[i]) - 1) for i, ids in enumerate(indices)])
    cell_indices = available[tuple(np.maximum(0, ids) for ids in indices)]
    inside &= cell_indices >= 0
    stress = integration[:, :, :3].mean(axis=1)
    nu = options["poissonsRatio"]
    strain = ((1 + nu) * stress - nu * stress.sum(axis=1, keepdims=True)) / options["youngsModulusMpa"]
    return np.nanmean(np.where(inside[..., None], strain[cell_indices], np.nan), axis=1), inside.mean(axis=1)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("geometry", type=Path)
    parser.add_argument("strains", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--pitch", type=float, default=1)
    parser.add_argument("--compare-only", action="store_true", help="use an existing XR3D worker directory")
    args = parser.parse_args()
    directory = args.output.resolve()
    if not args.compare_only:
        executable = solver_executable()
        if not executable:
            parser.error("Install CalculiX or set XR3D_CCX_EXECUTABLE.")
        directory.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(args.geometry, directory / "model.stl")
        (directory / "request.json").write_text(json.dumps({**REFERENCE, "elementSizeMm": args.pitch}), encoding="utf-8")
        prepare(directory)
        started = time.monotonic()
        with (directory / "calculix.log").open("w", encoding="utf-8") as log:
            subprocess.run([executable, "-i", "analysis"], cwd=directory, stdout=log, stderr=log,
                           env={**os.environ, "OMP_NUM_THREADS": "1"}, check=True, timeout=600)
        print(f"CalculiX solve time {time.monotonic() - started:.1f} s")
        convert(directory)
    report = compare(directory, args.strains)
    (directory / "comparison.json").write_text(json.dumps(report, indent=2, allow_nan=False), encoding="utf-8")
    print(json.dumps({key: value for key, value in report.items() if key.endswith(("ErrorMm", "Microstrain"))
                      and not key.startswith(("measuredMicro", "predictedMicro"))}, indent=2))


if __name__ == "__main__":
    main()
