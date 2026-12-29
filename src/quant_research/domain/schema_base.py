from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

from pydantic import BaseModel, ConfigDict

type StructuredScalar = str | int | float | bool | None | date | datetime | Decimal | UUID
type StructuredLevel1 = StructuredScalar | list[StructuredScalar] | dict[str, StructuredScalar]
type StructuredLevel2 = StructuredScalar | list[StructuredLevel1] | dict[str, StructuredLevel1]
type StructuredLevel3 = StructuredScalar | list[StructuredLevel2] | dict[str, StructuredLevel2]
type StructuredLevel4 = StructuredScalar | list[StructuredLevel3] | dict[str, StructuredLevel3]
type StructuredLevel5 = StructuredScalar | list[StructuredLevel4] | dict[str, StructuredLevel4]
type StructuredLevel6 = StructuredScalar | list[StructuredLevel5] | dict[str, StructuredLevel5]
type StructuredLevel7 = StructuredScalar | list[StructuredLevel6] | dict[str, StructuredLevel6]
type StructuredLevel8 = StructuredScalar | list[StructuredLevel7] | dict[str, StructuredLevel7]
type StructuredLevel9 = StructuredScalar | list[StructuredLevel8] | dict[str, StructuredLevel8]
type StructuredLevel10 = StructuredScalar | list[StructuredLevel9] | dict[str, StructuredLevel9]
type StructuredLevel11 = StructuredScalar | list[StructuredLevel10] | dict[str, StructuredLevel10]
type StructuredLevel12 = StructuredScalar | list[StructuredLevel11] | dict[str, StructuredLevel11]
type StructuredLevel13 = StructuredScalar | list[StructuredLevel12] | dict[str, StructuredLevel12]
type StructuredLevel14 = StructuredScalar | list[StructuredLevel13] | dict[str, StructuredLevel13]
type StructuredLevel15 = StructuredScalar | list[StructuredLevel14] | dict[str, StructuredLevel14]
type StructuredLevel16 = StructuredScalar | list[StructuredLevel15] | dict[str, StructuredLevel15]
type StructuredValue = StructuredLevel16
type StructuredObject = dict[str, StructuredValue]


class ImmutableModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")
