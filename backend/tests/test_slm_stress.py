import json
from io import BytesIO
import struct
from zipfile import ZipFile

from fastapi.testclient import TestClient
import numpy as np
import pytest
import trimesh

from backend.config import settings
from backend.main import app
from backend.services.fem import solver_executable, warpage_dependencies_available
from backend.services.slm_stress import SlmStressOptions
from backend.workers.slm_stress import effective_strain


OPTIONS = {
    "youngsModulusMpa": 200_000, "poissonsRatio": .3, "yieldMpa": 80, "hardeningMpa": 500,
    "inherentStrainPercent": [-.4, -.2, .07], "layerThicknessMm": .05,
    "elementSizeMm": .8, "layerGroups": 4, "plateThicknessMm": 3, "plateMarginMm": 1,
}


def test_orthogonal_hatches_average_in_plane_strain():
    options = SlmStressOptions.model_validate({**OPTIONS, "layerRotationDeg": 90})
    strain, _ = effective_strain(options, 0, 2)
    np.testing.assert_allclose(strain, [-.003, -.003, .0007])


@pytest.mark.parametrize("zero,partial", [(True, False), (False, False), (False, True)])
@pytest.mark.skipif(not (warpage_dependencies_available() and solver_executable()), reason="CalculiX required")
def test_slm_static_activation_and_cut_return_both_stages(monkeypatch, tmp_path, zero, partial):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path / "jobs")
    monkeypatch.setattr(settings, "API_TOKEN", "slm-stress-test")
    geometry = trimesh.creation.box(extents=(8, 4, 3))
    config = {**OPTIONS}
    if zero:
        config["inherentStrainPercent"] = [0, 0, 0]
    if partial:
        config["cutBeforeXmm"] = 5
    with TestClient(app, headers={"Authorization": "Bearer slm-stress-test"}) as client:
        response = client.post("/api/v1/slm/residual-stress", files={"model": ("part.stl", geometry.export(file_type="stl"))},
                               data={"config": json.dumps(config)})
    assert response.status_code == 200, response.text
    with ZipFile(BytesIO(response.content)) as bundle:
        assert json.loads(bundle.read("summary.json"))["layerGroups"] == 4
        for stage in ("attached", "released"):
            assert b"EquivalentPlasticStrain" in bundle.read(f"{stage}.vtu")
            payload = bundle.read(f"{stage}.bin")
            magic, vertices, triangles = struct.unpack("<4sII", payload[:12])
            assert magic == b"XRS1" and vertices > 0 and triangles > 0
            data = np.frombuffer(payload, dtype="<f4", offset=12, count=vertices * 10).reshape(-1, 10)
            assert np.isfinite(data).all()
            if zero:
                np.testing.assert_allclose(data[:, 3:], 0, atol=1e-5)
            elif stage == "attached":
                assert np.max(abs(data[:, 6:9])) > 10
                assert np.max(data[:, 9]) > 0
    assert not list(settings.DATA_DIR.iterdir())
