"""Provider quota response schemas."""

from typing import Any, List, Optional

from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer


class QuotaLimit(BaseModel):
    """One rate-limit window reported by a provider.

    ``scope`` is a stable machine identifier the UI can key on across polls;
    ``label`` is the English display name. States are the provider-neutral
    vocabulary ``within|near|over|no_limit|no_data|unknown``.
    """

    scope: str
    label: str
    state: str
    used_percent: Optional[int] = None
    remaining_percent: Optional[int] = None
    resets_at: Optional[str] = None
    stale: bool = False

    @model_serializer(mode="wrap")
    def _serialize_quota_limit(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if not self.stale:
            data.pop("stale", None)
        return data


class ProviderQuota(BaseModel):
    """One provider's reading, including why it could not be read.

    ``state`` extends the limit vocabulary with two provider-only values:
    ``unavailable`` (the provider belongs to this deployment but could not be
    read) and ``not_configured`` (the provider is absent from this deployment,
    a statement of fact rather than a fault). ``available`` is False for both
    and ``message`` then says which case applies; an actionable English
    explanation for a fault, a neutral one otherwise. ``stale`` marks a reading
    that no longer describes the current window or could not be refreshed.
    An unavailable provider may retain its last successful limits and original
    ``as_of`` with ``stale=True``; those are historical, not a fresh reading.

    ``refreshing`` says a background probe is running for this provider right
    now, so the reading shown is the cached one and a newer value is on its
    way. It is what lets a panel paint instantly and then update in place
    instead of holding the request open for a slow provider.
    """

    provider: str
    available: bool
    state: str
    message: str = ""
    as_of: Optional[str] = None
    stale: bool = False
    limits: List[QuotaLimit] = Field(default_factory=list)
    plan: Optional[str] = None
    credit_balance: Optional[str] = None
    enforcing: Optional[bool] = None
    refreshing: bool = False

    @model_serializer(mode="wrap")
    def _serialize_provider_quota(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if not self.refreshing:
            data.pop("refreshing", None)
        return data


class QuotaResponse(BaseModel):
    """Remaining-quota readings for all providers, or the requested provider."""

    providers: List[ProviderQuota] = Field(default_factory=list)
