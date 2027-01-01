"""The two base classes every generated model derives from."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class ResponseModel(BaseModel):
    """Something the server sends.

    It keeps fields this SDK does not know yet instead of failing, so a server on a newer minor
    contract version still answers an older SDK.
    """

    model_config = ConfigDict(
        extra="allow",
        populate_by_name=True,
        use_attribute_docstrings=True,
    )


class RequestModel(BaseModel):
    """Something the caller sends.

    An unknown field is refused before the request leaves, where the server would refuse it anyway.
    Only the fields the caller set are sent.
    """

    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        use_attribute_docstrings=True,
    )
