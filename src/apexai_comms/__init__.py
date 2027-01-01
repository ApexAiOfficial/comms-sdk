"""Python client for the Comms Bot API, by ApexAi.

Comms is a shared inbox for customer conversations that ApexAi operates. This package is only a
client for its public API: it calls the API over HTTPS and contains none of the service itself.

    from apexai_comms import CommsClient

    with CommsClient() as client:  # reads COMMS_API_KEY and COMMS_API_URL
        for conversation in client.iter_conversations_list(status="open"):
            print(conversation.id, conversation.channel)
"""

from __future__ import annotations

from . import errors, models, webhooks, worker
from ._base import idempotency_key
from ._following import ApprovalDecision, DeliveryReport
from ._operations import CONTRACT_SHA256, CONTRACT_VERSION
from ._version import __version__
from .client import AsyncCommsClient, CommsClient
from .errors import (
    ApiError,
    ApprovalDeclinedError,
    ApprovalOutcomeUnknownError,
    ApprovalPendingError,
    ApprovalQueueFullError,
    ApprovalResultLostError,
    ApprovalStaleError,
    ApprovalTimeoutError,
    AuthenticationError,
    CommsError,
    ConfirmationInvalidError,
    ConfirmationRequiredError,
    ConflictError,
    DeliveryTimeoutError,
    IdempotencyInProgressError,
    InternalServerError,
    InvalidRequestError,
    MachineWritesPausedError,
    NetworkError,
    NotFoundError,
    PaymentRequiredError,
    PermissionDeniedError,
    PlanLimitReachedError,
    ProviderError,
    RateLimitError,
    ResponseTooLargeError,
    ResponseValidationError,
    ServiceUnavailableError,
    UnknownStateError,
    WebhookVerificationError,
)
from .scopes import OPERATION_SCOPES
from .worker import HandOver, QueueTask, Reply, Skip, WorkResult

__all__ = [
    "CONTRACT_SHA256",
    "CONTRACT_VERSION",
    "OPERATION_SCOPES",
    "ApiError",
    "ApprovalDecision",
    "ApprovalDeclinedError",
    "ApprovalOutcomeUnknownError",
    "ApprovalPendingError",
    "ApprovalQueueFullError",
    "ApprovalResultLostError",
    "ApprovalStaleError",
    "ApprovalTimeoutError",
    "AsyncCommsClient",
    "AuthenticationError",
    "CommsClient",
    "CommsError",
    "ConfirmationInvalidError",
    "ConfirmationRequiredError",
    "ConflictError",
    "DeliveryReport",
    "DeliveryTimeoutError",
    "HandOver",
    "IdempotencyInProgressError",
    "InternalServerError",
    "InvalidRequestError",
    "MachineWritesPausedError",
    "NetworkError",
    "NotFoundError",
    "PaymentRequiredError",
    "PermissionDeniedError",
    "PlanLimitReachedError",
    "ProviderError",
    "QueueTask",
    "RateLimitError",
    "Reply",
    "ResponseTooLargeError",
    "ResponseValidationError",
    "ServiceUnavailableError",
    "Skip",
    "UnknownStateError",
    "WebhookVerificationError",
    "WorkResult",
    "__version__",
    "errors",
    "idempotency_key",
    "models",
    "webhooks",
    "worker",
]
