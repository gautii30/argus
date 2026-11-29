import json
import logging
import signal
import time
from types import FrameType
from typing import Any

import boto3  # type: ignore[import-untyped]
from argus_api.config import aws_client_kwargs, get_settings
from argus_api.db import SessionLocal
from argus_api.telemetry import persist_event
from pydantic import ValidationError

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("argus.worker")


class TelemetryWorker:
    def __init__(self) -> None:
        settings = get_settings()
        if not settings.sqs_queue_url:
            raise RuntimeError("ARGUS_SQS_QUEUE_URL is required")
        self.queue_url = settings.sqs_queue_url
        self.client = boto3.client("sqs", **aws_client_kwargs(settings))
        self.running = True

    def stop(self, _signum: int, _frame: FrameType | None) -> None:
        self.running = False

    def process(self, body: str) -> bool:
        try:
            message: dict[str, Any] = json.loads(body)
            with SessionLocal() as session:
                stored = persist_event(session, str(message["project_id"]), message["event"])
            if not stored:
                # Redelivery of an already committed event (e.g. the worker died between commit
                # and delete). The unique constraint absorbed it; the message can be deleted.
                logger.info(
                    "Duplicate delivery absorbed for event_id=%s", message["event"].get("event_id")
                )
            return True
        except (json.JSONDecodeError, KeyError, TypeError, ValidationError):
            logger.exception("Invalid telemetry message; leaving it for redrive to DLQ")
            return False
        except Exception:
            logger.exception("Transient telemetry persistence failure; message will be retried")
            return False

    def run(self) -> None:
        logger.info("Telemetry worker started")
        backoff_seconds = 1.0
        while self.running:
            try:
                response = self.client.receive_message(
                    QueueUrl=self.queue_url,
                    MaxNumberOfMessages=10,
                    WaitTimeSeconds=10,
                    AttributeNames=["ApproximateReceiveCount"],
                )
                for message in response.get("Messages", []):
                    if self.process(message["Body"]):
                        # Delete only after commit; a failed delete means redelivery, which
                        # idempotent persistence absorbs.
                        self.client.delete_message(
                            QueueUrl=self.queue_url, ReceiptHandle=message["ReceiptHandle"]
                        )
                backoff_seconds = 1.0
            except Exception:
                logger.exception("Queue unavailable; retrying in %.0f seconds", backoff_seconds)
                time.sleep(backoff_seconds)
                backoff_seconds = min(backoff_seconds * 2, 30.0)


def main() -> None:
    worker = TelemetryWorker()
    signal.signal(signal.SIGTERM, worker.stop)
    signal.signal(signal.SIGINT, worker.stop)
    worker.run()


if __name__ == "__main__":
    main()
