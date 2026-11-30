from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

Role = Literal["viewer", "operator", "admin"]
Protocol = Literal["responses", "messages", "chat"]


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class Login(Input):
    username: str = Field(min_length=1, max_length=48)
    password: SecretStr


class Password(Input):
    current_password: SecretStr
    new_password: SecretStr


class NewUser(Login):
    role: Role


class EditUser(Input):
    role: Role | None = None
    active: bool | None = None
    password: SecretStr | None = None


class ValidateModel(Input):
    model: str = Field(min_length=1, max_length=79)
    protocol: Protocol | None = None


class Revision(Input):
    expected_revision: int = Field(ge=1, le=9_007_199_254_740_991)


class EditModel(Revision):
    display_name: str | None = None
    enabled: bool | None = None
    vendor: Literal["other", "openai", "anthropic"] | None = None
    aliases: list[str] | None = Field(default=None, max_length=10)
    interval_seconds: int | None = None
    ttl_seconds: int | None = None
    official_url: str | None = None


class NewModel(EditModel, ValidateModel):
    pass


class MerchantColorInput(Input):
    supplier_id: int = Field(gt=0)
    color: str


class ColorUpdate(Revision):
    merchants: list[MerchantColorInput] = Field(min_length=1, max_length=128)
