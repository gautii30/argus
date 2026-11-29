import json
from dataclasses import dataclass, field
from typing import Any, Protocol

import boto3  # type: ignore[import-untyped]

from argus_api.config import Settings, aws_client_kwargs
from argus_api.telemetry import sanitize_event_for_queue


class PublishError(Exception):
    def __init__(self, message: str, accepted_ids: list[str] | None = None) -> None:
        super().__init__(message)
        self.accepted_ids = accepted_ids or []


class EventPublisher(Protocol):
    def publish(self, project_id: str, events: list[dict[str, Any]]) -> list[str]: ...


class SanitizingPublisher:
    """Sanitize before data crosses the in-process queue admission boundary."""

    def __init__(self, inner: EventPublisher) -> None:
        self.inner = inner

    def publish(self, project_id: str, events: list[dict[str, Any]]) -> list[str]:
        return self.inner.publish(project_id, [sanitize_event_for_queue(event) for event in events])


@dataclass
class MemoryPublisher:
    messages: list[dict[str, Any]] = field(default_factory=list)

    def publish(self, project_id: str, events: list[dict[str, Any]]) -> list[str]:
        self.messages.extend({"project_id": project_id, "event": event} for event in events)
        return [str(event["event_id"]) for event in events]


class SqsPublisher:
    def __init__(self, settings: Settings) -> None:
        if not settings.sqs_queue_url:
            raise ValueError("ARGUS_SQS_QUEUE_URL is required for the SQS queue backend")
        self.queue_url = settings.sqs_queue_url
        self.client = boto3.client("sqs", **aws_client_kwargs(settings))

    def publish(self, project_id: str, events: list[dict[str, Any]]) -> list[str]:
        accepted: list[str] = []
        for offset in range(0, len(events), 10):
            chunk = events[offset : offset + 10]
            response = self.client.send_message_batch(
                QueueUrl=self.queue_url,
                Entries=[
                    {
                        "Id": str(index),
                        "MessageBody": json.dumps({"project_id": project_id, "event": event}),
                    }
                    for index, event in enumerate(chunk)
                ],
            )
            successful = {entry["Id"] for entry in response.get("Successful", [])}
            accepted.extend(
                str(event["event_id"])
                for index, event in enumerate(chunk)
                if str(index) in successful
            )
            if response.get("Failed"):
                raise PublishError("Queue rejected part of the event batch", accepted_ids=accepted)
        return accepted


def build_publisher(settings: Settings) -> EventPublisher:
    return SqsPublisher(settings) if settings.queue_backend == "sqs" else MemoryPublisher()
