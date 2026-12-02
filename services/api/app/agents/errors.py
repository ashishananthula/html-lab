"""Errors raised by model-backed engineering agents."""


class AgentOutputError(RuntimeError):
    """The model request failed or its response could not be used."""


class AgentBudgetExceeded(AgentOutputError):
    """A configured per-task model budget was exhausted."""


class AgentConfigurationError(AgentOutputError):
    """The provider rejected the configured key, model, or request setup."""
