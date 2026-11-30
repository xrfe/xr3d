import io
from math import pi
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from backend.config import settings
from backend.main import app
from backend.services.cad import cad_dependencies_available


@pytest.fixture
def cad_client(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, "DATA_DIR", tmp_path)
    monkeypatch.setattr(settings, "API_TOKEN", "xr3d-cad-test")
    return TestClient(app, headers={"Authorization": "Bearer xr3d-cad-test"})


@pytest.mark.parametrize("design, extents, volume", [
    ({"kind": "plate", "width": 30, "depth": 20, "thickness": 3,
      "holes": [{"x": 6, "y": 10, "diameter": 4}, {"x": 24, "y": 10, "diameter": 4}]},
     (30, 20, 3), (30 * 20 - 2 * pi * 2**2) * 3),
    ({"kind": "spacer", "outerDiameter": 18, "innerDiameter": 6, "height": 5},
     (18, 18, 5), pi * (9**2 - 3**2) * 5),
    ({"kind": "bracket", "width": 30, "depth": 16, "height": 22, "thickness": 3,
      "holes": [{"x": 15, "y": 10, "diameter": 4}]},
     (30, 16, 22), 30 * 3 * (16 + 22 - 3) - pi * 2**2 * 3),
])
def test_build_real_solid(cad_client, tmp_path, design, extents, volume):
    if not cad_dependencies_available():
        pytest.skip("XR3D CAD packages have not been installed")
    from build123d import import_step
    import trimesh

    assert cad_client.get("/api/v1/cad").json()["configured"] is True
    response = cad_client.post("/api/v1/cad/generate", json={"design": design})
    assert response.status_code == 200, response.text
    assert list(tmp_path.iterdir()) == []
    with ZipFile(io.BytesIO(response.content)) as bundle:
        assert set(bundle.namelist()) == {"model.stl", "model.step", "design.json"}
        mesh = trimesh.load_mesh(io.BytesIO(bundle.read("model.stl")), file_type="stl")
        assert mesh.is_watertight and mesh.is_winding_consistent and mesh.is_volume
        assert mesh.extents == pytest.approx(extents, abs=0.05)
        assert mesh.volume == pytest.approx(volume, rel=0.003)
        path = tmp_path / "model.step"
        path.write_bytes(bundle.read("model.step"))
        solid = import_step(path)
        assert len(solid.solids()) == 1 and solid.is_valid
        assert solid.volume == pytest.approx(volume)


def test_cad_rejects_invalid_geometry_and_extra_commands(cad_client):
    route = "/api/v1/cad/generate"
    plate = {"kind": "plate", "width": 24, "depth": 12, "thickness": 3}
    hole = {"x": 5, "y": 6, "diameter": 4}
    assert cad_client.get("/api/v1/cad", headers={"Authorization": "Bearer wrong"}).status_code == 401
    for design in (
        {**plate, "holes": [hole, hole]},
        {**plate, "holes": [{**hole, "x": 2}]},
        {**plate, "holes": [hole], "script": "example"},
        {**plate, "holes": [hole], "width": "24"},
        {**plate, "kind": "bracket", "height": 15, "holes": [{**hole, "y": 4}]},
        {"kind": "spacer", "innerDiameter": 6, "outerDiameter": 6.5, "height": 5},
    ):
        response = cad_client.post(route, json={"design": design})
        assert response.status_code == 422
        assert "script" not in response.text


def test_cad_unavailable_message(cad_client, monkeypatch):
    monkeypatch.setattr("backend.routes.cad.cad_dependencies_available", lambda: False)
    assert cad_client.get("/api/v1/cad").json()["configured"] is False
    response = cad_client.post("/api/v1/cad/generate", json={"design": {
        "kind": "spacer", "innerDiameter": 6, "outerDiameter": 18, "height": 5,
    }})
    assert response.status_code == 503
    assert "Install XR3D Server" in response.json()["detail"]
