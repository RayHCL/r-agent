import pytest
from pydantic import ValidationError

from app.config import Settings


def test_default_max_steps_preserves_eight_when_not_configured(monkeypatch):
    monkeypatch.delenv("R_AGENT_DEFAULT_MAX_STEPS", raising=False)
    assert Settings().default_max_steps == 8


@pytest.mark.parametrize("value,expected", [("1", 1), ("100", 100), ("null", None)])
def test_default_max_steps_from_environment(monkeypatch, value, expected):
    monkeypatch.setenv("R_AGENT_DEFAULT_MAX_STEPS", value)
    assert Settings().default_max_steps == expected


@pytest.mark.parametrize("value", ["0", "-1", "true", "1.5", "unlimited"])
def test_invalid_environment_step_limit_fails_configuration(monkeypatch, value):
    monkeypatch.setenv("R_AGENT_DEFAULT_MAX_STEPS", value)
    with pytest.raises(ValidationError, match="default_max_steps"):
        Settings()


@pytest.mark.parametrize("value", [0, -1, True, 2.0, 1.5])
def test_step_limit_configuration_requires_positive_integer_or_none(value):
    with pytest.raises(ValidationError, match="default_max_steps"):
        Settings(default_max_steps=value)
