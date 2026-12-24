"""Typed errors shared by MCP and REST. The code prefix lets an LLM branch on the failure kind."""
from __future__ import annotations


class TaskError(Exception):
    code = "ERROR"
    http_status = 400

    def __init__(self, message: str, **details):
        super().__init__(message)
        self.message = message
        self.details = details

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message, **({"details": self.details} if self.details else {})}


class NotFound(TaskError):
    code, http_status = "NOT_FOUND", 404


class PermissionDenied(TaskError):
    code, http_status = "PERMISSION_DENIED", 403


class Unauthenticated(TaskError):
    code, http_status = "UNAUTHENTICATED", 401


class VersionConflict(TaskError):
    code, http_status = "VERSION_CONFLICT", 409


class InvalidTransition(TaskError):
    code, http_status = "INVALID_TRANSITION", 409


class DependencyNotMet(TaskError):
    code, http_status = "DEPENDENCY_NOT_MET", 409


class IdempotencyConflict(TaskError):
    code, http_status = "IDEMPOTENCY_CONFLICT", 409


class ValidationFailed(TaskError):
    code, http_status = "VALIDATION_ERROR", 422


class LeaseError(TaskError):
    code, http_status = "LEASE_ERROR", 409
