from __future__ import annotations


class HWCError(Exception):
    """Base class for all hwc errors."""


class SpecError(HWCError):
    """Spec is malformed or semantically invalid."""


class EnvironmentProblem(HWCError):
    """The toolchain, account or network blocks verification. Not the model's fault; do not loop it."""


class ToolMissingError(HWCError):
    """A required external tool is not installed. This is an environment problem, never the LLM's."""

    def __init__(self, tool: str, hint: str = "") -> None:
        super().__init__(f"required tool '{tool}' not found" + (f" ({hint})" if hint else ""))
        self.tool = tool
        self.hint = hint


class LLMError(HWCError):
    """Transport/provider failure talking to a model."""


class FormatError(HWCError):
    """Model output could not be parsed into the requested shape."""


class PatchError(HWCError):
    """An edit block could not be applied."""


class OracleError(HWCError):
    """The verification oracle (golden model) could not be built or crashed."""


class BudgetExhausted(HWCError):
    def __init__(self, reason: str) -> None:
        super().__init__(f"budget exhausted: {reason}")
        self.reason = reason


class DomainNotImplemented(HWCError):
    """A registered-but-planned domain was asked to do real work."""