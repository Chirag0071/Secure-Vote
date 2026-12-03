import re
from typing import List
from pydantic import BaseModel, field_validator

# UP Vidhan Sabha voter ID format, e.g. UP/23/142/0001234
VOTER_ID_PATTERN = re.compile(r"^UP/\d{2}/\d{3}/\d{7}$")


class RegisterIn(BaseModel):
    voter_id: str
    name: str
    contact: str            # email OR mobile number (one of the two)
    has_twin: bool          # required -- the voter must answer yes or no
    constituency: str
    images: List[str]       # short burst of frames; the server picks the sharpest

    @field_validator("voter_id")
    @classmethod
    def validate_voter_id(cls, v: str) -> str:
        v = v.strip()
        if not VOTER_ID_PATTERN.match(v):
            raise ValueError(
                "Voter ID must match the format UP/23/142/0001234 (state/year/constituency code/7-digit number)."
            )
        return v

    @field_validator("images")
    @classmethod
    def validate_images(cls, v: List[str]) -> List[str]:
        if not 1 <= len(v) <= 8:
            raise ValueError("Send between 1 and 8 captured frames.")
        return v


class ContactIn(BaseModel):
    contact: str


class ContactVerifyIn(BaseModel):
    contact: str
    code: str


class OtpCodeIn(BaseModel):
    code: str


class AuthenticateIn(BaseModel):
    voter_id: str
    frames: List[str]


class CastVoteIn(BaseModel):
    candidate_id: int