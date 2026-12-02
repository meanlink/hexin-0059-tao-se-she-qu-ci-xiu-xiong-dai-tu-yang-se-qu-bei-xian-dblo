from typing import Annotated, Literal

from pydantic import BaseModel, Field, model_validator

Code = Annotated[str, Field(min_length=3, max_length=32, pattern=r"^[A-Z0-9]+(?:-[A-Z0-9]+)*$")]
Color = Literal["rose", "indigo", "ecru"]


class CardIn(BaseModel):
    code: Code
    motif_code: Code
    pockets: int = Field(ge=1, le=30)


class TopupIn(BaseModel):
    refill_code: Code
    color: Color
    added_grams: int = Field(ge=1, le=2000)


class IssueIn(BaseModel):
    bag_code: Code


class RecomputeIn(BaseModel):
    target_probability: float = Field(default=0.95, ge=0.5, le=0.9999)


class ReceiptIn(BaseModel):
    receipt_code: Code
    card_id: int | None = Field(default=None, ge=1)
    card_code: Code | None = None
    note: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def require_batch(self) -> "ReceiptIn":
        if self.card_id is None and not self.card_code:
            raise ValueError("card_id or card_code is required")
        return self


class CardCompletionIn(BaseModel):
    receipt_code: Code
    note: str | None = Field(default=None, max_length=200)
