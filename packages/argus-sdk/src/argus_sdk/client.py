from typing import Any

import httpx
from pydantic import BaseModel


class GuardDecision(BaseModel):
    decision: str
    reason_code: str
    explanation: str
    allowed_alternatives: list[str]
    policy_id: str
    policy_version: str


class ArgusUnavailableError(RuntimeError):
    pass


class ArgusClient:
    def __init__(self, api_url: str, api_key: str, timeout_seconds: float = 2.0) -> None:
        self.api_url = api_url.rstrip("/")
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds

    async def guard(
        self,
        *,
        trace_id: str,
        action: str,
        actor: dict[str, Any],
        arguments: dict[str, Any],
        policy_id: str = "retail-core",
        policy_version: str = "v1",
    ) -> GuardDecision:
        try:
            async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
                response = await client.post(
                    f"{self.api_url}/guard",
                    headers={"Authorization": f"Bearer {self.api_key}"},
                    json={
                        "trace_id": trace_id,
                        "action": action,
                        "actor": actor,
                        "arguments": arguments,
                        "policy_id": policy_id,
                        "policy_version": policy_version,
                    },
                )
                response.raise_for_status()
                return GuardDecision.model_validate(response.json())
        except (httpx.HTTPError, ValueError) as exc:
            raise ArgusUnavailableError(
                "ARGUS guard is unavailable; protected mutation must fail closed"
            ) from exc
