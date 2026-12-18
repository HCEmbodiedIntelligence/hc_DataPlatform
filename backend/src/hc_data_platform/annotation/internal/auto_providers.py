"""Provider implementations and outbox handler for automatic annotation jobs."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import TYPE_CHECKING
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from hc_data_platform.core.events import DomainEventEnvelope
from hc_data_platform.security.auth import AuthContext

from .auto_models import (
    AutoAnnotationInputSelection,
    AutoAnnotationProviderRequest,
    AutoAnnotationProviderResult,
    _required_outbox_payload,
)

if TYPE_CHECKING:
    from ..auto_jobs import AutoAnnotationJobService


class HttpAutoAnnotationProvider:
    """Production connector for an internal or third-party provider gateway."""

    def __init__(
        self,
        *,
        name: str,
        endpoint: str,
        models: Sequence[str],
        api_key: str | None,
        timeout_seconds: float = 60.0,
        cost_micros_per_1000_steps: int = 1_000,
    ) -> None:
        parsed = urlparse(endpoint)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("automatic annotation provider endpoint must be absolute HTTP(S)")
        self._name = name
        self._endpoint = endpoint
        self._models = tuple(models)
        self._api_key = api_key
        self._timeout = timeout_seconds
        self._cost_per_1000 = cost_micros_per_1000_steps
        if not self._name or not self._models or len(set(self._models)) != len(self._models):
            raise ValueError("provider name and unique models are required")

    @property
    def name(self) -> str:
        return self._name

    @property
    def models(self) -> tuple[str, ...]:
        return self._models

    def estimate_cost_micros(
        self,
        *,
        model: str,
        selection: AutoAnnotationInputSelection,
        base_step_count: int,
    ) -> int:
        self._require_model(model)
        selected = (selection.end_step or base_step_count) - selection.start_step
        return max(1, (selected * self._cost_per_1000 + 999) // 1000)

    def annotate(self, request: AutoAnnotationProviderRequest) -> AutoAnnotationProviderResult:
        self._require_model(request.model)
        # The job identifier is stable across an expired worker lease being
        # redelivered. Provider gateways must use it to deduplicate a request,
        # so a worker crash cannot create a second billable inference.
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Idempotency-Key": request.job_id,
        }
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        command = Request(
            self._endpoint,
            data=request.model_dump_json().encode(),
            headers=headers,
            method="POST",
        )
        try:
            with urlopen(command, timeout=self._timeout) as response:  # noqa: S310
                payload = json.loads(response.read())
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError) as exc:
            raise AutoAnnotationProviderUnavailable(
                "the configured automatic annotation provider did not return a valid result"
            ) from exc
        return AutoAnnotationProviderResult.model_validate(payload)

    def _require_model(self, model: str) -> None:
        if model not in self._models:
            raise AutoAnnotationProviderUnavailable("the selected provider model is unavailable")


class DeterministicAutoAnnotationProvider:
    """Deterministic provider for orchestration tests; it is never auto-composed in production."""

    name = "deterministic-fake"
    models = ("fake-v1",)

    def __init__(self, result: AutoAnnotationProviderResult) -> None:
        self.result = result
        self.requests: list[AutoAnnotationProviderRequest] = []

    def estimate_cost_micros(
        self,
        *,
        model: str,
        selection: AutoAnnotationInputSelection,
        base_step_count: int,
    ) -> int:
        del selection, base_step_count
        if model not in self.models:
            raise AutoAnnotationProviderUnavailable("fake model unavailable")
        return self.result.usage.cost_micros

    def annotate(self, request: AutoAnnotationProviderRequest) -> AutoAnnotationProviderResult:
        self.requests.append(request)
        return self.result


class AutoAnnotationProviderUnavailable(RuntimeError):
    pass


class AutoAnnotationOutboxHandler:
    """Run one durable job outside the API process through the core outbox."""

    EVENT_TYPE = "annotation.auto_annotation.requested.v1"

    def __init__(self, jobs: AutoAnnotationJobService) -> None:
        self._jobs = jobs

    def __call__(self, event: DomainEventEnvelope) -> None:
        if event.event_type != self.EVENT_TYPE or event.region_code is None:
            raise ValueError("automatic annotation outbox event has an invalid scope")
        task_id = _required_outbox_payload(event, "task_id")
        job_id = _required_outbox_payload(event, "job_id")
        if event.aggregate_id != job_id:
            raise ValueError("automatic annotation outbox aggregate does not match job")
        worker = AuthContext.service(
            subject_id="auto-annotation-dispatcher",
            capabilities={"annotation_task.read", "annotation.edit", "annotation.save"},
            project_ids={event.project_id},
            region_codes={event.region_code},
        )
        self._jobs.run(
            auth=worker,
            task_id=task_id,
            job_id=job_id,
            request_id=event.trace_id or event.event_id,
        )
