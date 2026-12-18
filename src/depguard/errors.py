"""Errors that tools turn into clear messages for the assistant."""


class DepGuardError(Exception):
    """Base error. The message is shown to the user as-is, so keep it actionable."""


class AccessDenied(DepGuardError):
    """A path is outside the allowed project roots."""


class ProjectError(DepGuardError):
    """The project has no readable dependency files or they cannot be parsed."""


class ToolMissing(DepGuardError):
    """A required external tool (uv, docker) is not installed."""


class CommandTimeout(DepGuardError):
    """An external command took longer than its timeout."""


class NetworkError(DepGuardError):
    """PyPI or another index could not be reached or returned an error."""


class ApprovalRequired(DepGuardError):
    """An action with side effects was requested without a valid approval token."""
