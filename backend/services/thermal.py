"""Mobile contract for the experimental, sequential FDM thermal model."""
from pydantic import BaseModel, ConfigDict, Field, model_validator


class ThermalModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)


class ThermalSample(ThermalModel):
    seconds: float = Field(ge=0, le=172800)
    nozzleC: float | None = Field(default=None, ge=0, le=350)
    bedC: float | None = Field(default=None, ge=0, le=150)
    completedLayers: int | None = Field(default=None, ge=0, le=100000)


class ThermalOptions(ThermalModel):
    firstLayerHeightMm: float = Field(gt=0, le=2)
    nozzleDiameterMm: float = Field(gt=0, le=2)
    completedLayers: int = Field(ge=2, le=100000)
    totalLayers: int = Field(ge=2, le=100000)
    elapsedSeconds: float = Field(gt=0, le=172800)
    remainingSeconds: float | None = Field(default=None, gt=0, le=172800)
    nozzleSetC: float = Field(ge=140, le=280)
    bedSetC: float = Field(ge=0, le=120)
    roomC: float = Field(ge=10, le=40)
    samples: list[ThermalSample] = Field(min_length=1, max_length=360)

    @model_validator(mode="after")
    def validate_history(self):
        if self.completedLayers > self.totalLayers or self.samples[-1].seconds > self.elapsedSeconds:
            raise ValueError("Print progress or sample times are inconsistent.")
        if any(a.seconds >= b.seconds for a, b in zip(self.samples, self.samples[1:])):
            raise ValueError("Temperature samples must be in time order.")
        layers = [s.completedLayers for s in self.samples if s.completedLayers is not None]
        if layers and (layers != sorted(layers) or layers[-1] > self.completedLayers):
            raise ValueError("The observed layer history does not match the snapshot.")
        if not any(s.nozzleC is not None for s in self.samples) or not any(s.bedC is not None for s in self.samples):
            raise ValueError("Provide actual nozzle and bed temperatures.")
        return self
