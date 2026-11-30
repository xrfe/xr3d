from pydantic import Field, model_validator

from backend.services.fem import FemOptionsModel


class SlmStressOptions(FemOptionsModel):
    youngsModulusMpa: float = Field(gt=0, le=500_000)
    poissonsRatio: float = Field(gt=0, lt=.49)
    yieldMpa: float = Field(gt=0, le=5000)
    hardeningMpa: float = Field(ge=0, le=100_000)
    # Signed percent in scan, transverse-scan, and build directions.
    inherentStrainPercent: tuple[float, float, float]
    layerThicknessMm: float = Field(ge=.01, le=1)
    hatchAngleDeg: float = Field(default=0, ge=0, lt=180)
    layerRotationDeg: float = Field(default=0, ge=0, lt=180)
    elementSizeMm: float = Field(default=1, ge=.2, le=20)
    layerGroups: int = Field(default=16, ge=2, le=32)
    plateThicknessMm: float = Field(default=12.7, gt=0, le=100)
    plateMarginMm: float = Field(default=5, ge=0, le=100)
    cutHeightMm: float = Field(default=0, ge=0, le=250)
    cutKerfMm: float = Field(default=.25, gt=0, le=5)
    # X measured from the STL's minimum X. Omit for a full-width cut.
    cutBeforeXmm: float | None = Field(default=None, gt=0, le=500)

    @model_validator(mode="after")
    def bounded_strain(self):
        if max(map(abs, self.inherentStrainPercent)) > 3:
            raise ValueError("Enter calibrated signed inherent strains within ±3 percent.")
        return self
