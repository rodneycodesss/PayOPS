import json
import logging
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Type
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.automation import Job


def get_structured_logger(name: str = "payops.automation") -> logging.Logger:
    """Returns logger configured for automation structured event output."""
    return logging.getLogger(name)


def log_structured(
    logger: logging.Logger,
    level: int,
    event: str,
    **fields: Any,
) -> None:
    """Emits deterministic single-line JSON structured logs for automation observability."""
    payload = {"event": event, **fields}
    logger.log(level, json.dumps(payload, default=str))


@dataclass
class JobExecutionContext:
    """Runtime execution context injected into every job handler."""
    db: AsyncSession
    job: Job
    worker_id: str
    trigger_source: str
    logger: logging.Logger


HandlerFn = Callable[[JobExecutionContext, BaseModel], Awaitable[Dict[str, Any]]]


@dataclass
class RegisteredJobSpec:
    job_type: str
    payload_model: Type[BaseModel]
    handler: HandlerFn
    description: str
    default_max_attempts: int = 5
    default_backoff_seconds: int = 30
    tenant_scoped: bool = True


class JobRegistry:
    """Central in-code registry of all native PayOps background jobs and typed payloads."""

    def __init__(self) -> None:
        self._specs: Dict[str, RegisteredJobSpec] = {}

    def register(
        self,
        job_type: str,
        payload_model: Type[BaseModel],
        description: str,
        default_max_attempts: int = 5,
        default_backoff_seconds: int = 30,
        tenant_scoped: bool = True,
    ) -> Callable[[HandlerFn], HandlerFn]:
        """Decorator registering a typed async handler for a job_type key."""

        def decorator(fn: HandlerFn) -> HandlerFn:
            self._specs[job_type] = RegisteredJobSpec(
                job_type=job_type,
                payload_model=payload_model,
                handler=fn,
                description=description,
                default_max_attempts=default_max_attempts,
                default_backoff_seconds=default_backoff_seconds,
                tenant_scoped=tenant_scoped,
            )
            return fn

        return decorator

    def register_handler(
        self,
        job_type: str,
        payload_model: Type[BaseModel],
        handler: HandlerFn,
        description: str,
        default_max_attempts: int = 5,
        default_backoff_seconds: int = 30,
        tenant_scoped: bool = True,
    ) -> None:
        """Programmatic handler registration helper."""
        self._specs[job_type] = RegisteredJobSpec(
            job_type=job_type,
            payload_model=payload_model,
            handler=handler,
            description=description,
            default_max_attempts=default_max_attempts,
            default_backoff_seconds=default_backoff_seconds,
            tenant_scoped=tenant_scoped,
        )

    def get(self, job_type: str) -> RegisteredJobSpec:
        if job_type not in self._specs:
            raise ValueError(f"Unregistered job_type: '{job_type}'")
        return self._specs[job_type]

    def validate_payload(self, job_type: str, raw_payload: Optional[Dict[str, Any]]) -> BaseModel:
        spec = self.get(job_type)
        return spec.payload_model.model_validate(raw_payload or {})

    def list_specs(self) -> List[Dict[str, Any]]:
        return [
            {
                "job_type": spec.job_type,
                "description": spec.description,
                "default_max_attempts": spec.default_max_attempts,
                "default_backoff_seconds": spec.default_backoff_seconds,
                "tenant_scoped": spec.tenant_scoped,
                "payload_schema": spec.payload_model.model_json_schema(),
            }
            for spec in sorted(self._specs.values(), key=lambda s: s.job_type)
        ]


job_registry = JobRegistry()
