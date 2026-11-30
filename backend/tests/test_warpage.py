import json
from io import BytesIO
import struct
from zipfile import ZipFile

from fastapi.testclient import TestClient
import numpy as np
import pytest

from backend.config import settings
from backend.main import app
from backend.services.fem import solver_executable, warpage_dependencies_available
from backend.workers.warpage import read_deposition

CONFIG = {"firstLayerHeightMm": .2, "nozzleDiameterMm": .4,
          "inPlaneShrinkagePercent": .4, "throughLayerShrinkagePercent": .1}


def coupon_toolpath():
    lines = ["G90", "M83", "G1 Z0.2", "; TYPE: Brim", "G0 X-5 Y-5", "G1 X30 E1"]
    for layer, length in enumerate((20, 20, 10, 10), 1):
        lines += [";LAYER_CHANGE", f"G0 Z{layer * .2:.1f}", ";TYPE:Internal solid infill"]
        for row in range(11):
            lines += [f"G0 X0 Y{row * .4:.1f}", f"G1 X{length} E1"]
    return "\n".join(lines).encode("ascii")


def test_reads_only_planar_part_deposition(tmp_path):
    toolpath = tmp_path / "coupon.gcode"
    toolpath.write_bytes(coupon_toolpath())
    layers = read_deposition(toolpath)
    assert list(layers) == [.2, .4, .6, .8]
    assert all(len(segments) == 11 for segments in layers.values())
    assert layers[.2][0] == (0, 0, 20, 0)


@pytest.mark.parametrize("shrinkage", [0, .4])
@pytest.mark.skipif(not (warpage_dependencies_available() and solver_executable()), reason="CalculiX runtime required")
def test_quasi_static_warpage_returns_finite_displacement(monkeypatch, tmp_path, shrinkage):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(settings, "API_TOKEN", "warpage-test")
    options = {**CONFIG, "inPlaneShrinkagePercent": shrinkage, "throughLayerShrinkagePercent": shrinkage / 4}
    client = TestClient(app, headers={"Authorization": "Bearer warpage-test"})
    try:
        response = client.post("/api/v1/fem/warpage", files={"toolpath": ("coupon.gcode", coupon_toolpath())},
                               data={"config": json.dumps(options)})
    finally:
        client.close()
    assert response.status_code == 200, response.text
    magic, nodes, triangles, layers, groups, pitch, base_variation, max_z = struct.unpack(
        "<4sIIIIfff", response.content[:32])
    assert magic == b"XRW1" and layers == groups == 4 and pitch == pytest.approx(.4)
    assert 0 < nodes < 36_000 and 0 < triangles <= 12_000
    displacement = np.frombuffer(response.content, dtype="<f4", offset=32, count=nodes * 6).reshape(-1, 6)[:, 3:]
    assert np.isfinite(displacement).all()
    if shrinkage == 0:
        np.testing.assert_allclose(displacement, 0, atol=1e-8)
        assert max_z == base_variation == 0
    else:
        assert 0 < base_variation < 1
        assert 0 < max_z < 1
    assert list(settings.DATA_DIR.iterdir()) == []


@pytest.mark.skipif(not (warpage_dependencies_available() and solver_executable()), reason="CalculiX runtime required")
def test_live_thermal_snapshot_and_two_cooling_scenarios(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(settings, "API_TOKEN", "thermal-test")
    options = dict(firstLayerHeightMm=.2, nozzleDiameterMm=.4, completedLayers=2, totalLayers=4,
                   elapsedSeconds=26, remainingSeconds=24, nozzleSetC=210, bedSetC=60, roomC=25,
                   samples=[dict(seconds=0, nozzleC=203, bedC=57), dict(seconds=26, nozzleC=205, bedC=60)])
    with TestClient(app, headers={"Authorization": "Bearer thermal-test"}) as client:
        def estimate(config):
            return client.post("/api/v1/fem/thermal", files={"toolpath": ("coupon.gcode", coupon_toolpath())},
                               data={"config": json.dumps(config)})
        assert estimate({**options, "totalLayers": 5}).status_code == 422
        response = estimate(options)
        assert response.status_code == 200, response.text
        cold_bed = estimate({**options, "samples": [dict(seconds=0, nozzleC=203, bedC=35),
                                                    dict(seconds=26, nozzleC=205, bedC=38)]})
        assert cold_bed.status_code == 200
        with ZipFile(BytesIO(cold_bed.content)) as archive:
            cold_summary = json.loads(archive.read("summary.json"))
    with ZipFile(BytesIO(response.content)) as archive:
        summary = json.loads(archive.read("summary.json"))
        assert summary["now"]["layers"] == summary["stop"]["layers"] == 2
        assert summary["finish"]["layers"] == 4
        assert summary["now"]["minC"] > cold_summary["now"]["minC"]
        assert summary["now"]["maxC"] >= summary["now"]["minC"] > 25
        for mode in ("now", "stop", "finish"):
            surface = archive.read(f"{mode}.bin")
            magic, nodes, triangles = struct.unpack("<4sII", surface[:12])
            assert magic == b"XRT1" and 0 < triangles <= 12000
            assert len(surface) == 12 + 32 * nodes + 12 * triangles
            values = np.frombuffer(surface, dtype="<f4", offset=12, count=8 * nodes).reshape(-1, 8)
            assert np.isfinite(values).all() and (values[:, 7] >= 0).all()
            if mode != "now":
                assert summary[mode]["changeMm"][0] < 0
                np.testing.assert_allclose(values[:, 6], 25.)
    assert list(settings.DATA_DIR.iterdir()) == []
