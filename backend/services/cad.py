"""Dimensions accepted by XR3D's parametric part builder."""
from functools import lru_cache
from importlib.util import find_spec
from math import hypot
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_ARCHIVE_BYTES = 4 * 1024 * 1024
MIN_WALL_MM = 0.5
Dimension = Annotated[float, Field(ge=0.5, le=500)]
Position = Annotated[float, Field(ge=0, le=500)]


class CadModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, strict=True, hide_input_in_errors=True)


class Hole(CadModel):
    x: Position
    y: Position
    diameter: Dimension


class Plate(CadModel):
    kind: Literal["plate"]
    width: Dimension
    depth: Dimension
    thickness: Dimension
    holes: list[Hole] = Field(max_length=8)

    def validate_holes(self, front=0.0):
        for index, hole in enumerate(self.holes):
            clearance = hole.diameter / 2 + MIN_WALL_MM
            if not (clearance <= hole.x <= self.width - clearance
                    and front + clearance <= hole.y <= self.depth - clearance):
                raise ValueError(f"Hole {index + 1} needs at least 0.5 mm of material to the edge of the flat base.")
            for other in self.holes[:index]:
                distance = hypot(hole.x - other.x, hole.y - other.y)
                if distance < (hole.diameter + other.diameter) / 2 + MIN_WALL_MM:
                    raise ValueError(f"Hole {index + 1} needs at least 0.5 mm of material to the other holes.")

    @model_validator(mode="after")
    def validate_geometry(self):
        self.validate_holes()
        return self


class Bracket(Plate):
    kind: Literal["bracket"]
    height: Dimension

    @model_validator(mode="after")
    def validate_geometry(self):
        if min(self.depth, self.height) - self.thickness < MIN_WALL_MM:
            raise ValueError("Bracket depth and height must each exceed its thickness by at least 0.5 mm.")
        self.validate_holes(front=self.thickness)
        return self


class Spacer(CadModel):
    kind: Literal["spacer"]
    outerDiameter: Dimension
    innerDiameter: Dimension
    height: Dimension

    @model_validator(mode="after")
    def validate_geometry(self):
        if self.outerDiameter - self.innerDiameter < 2 * MIN_WALL_MM:
            raise ValueError("The spacer needs at least 0.5 mm of material around its bore.")
        return self


class CadRequest(CadModel):
    design: Annotated[Plate | Bracket | Spacer, Field(discriminator="kind")]


@lru_cache(maxsize=1)
def cad_dependencies_available():
    return all(find_spec(module) is not None for module in ("cad", "build123d", "OCP"))
