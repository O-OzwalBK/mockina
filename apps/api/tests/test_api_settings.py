"""Tests for ApiSettings: the API's own configuration, separate from the model settings."""

import pytest
from api.settings import ApiSettings
from pydantic import ValidationError

# Every field ApiSettings should have. The parametrized test at the bottom runs over
# this list, so if it is ever empty that test silently passes without checking
# anything. The guard test right after it makes that impossible.
FIELD_NAMES = (
    "cors_origins",
    "dev_routes",
    "anon_retention_days",
    "turn_timeout_seconds",
    "grading_workers",
    "grading_timeout_seconds",
)


@pytest.fixture(autouse=True)
def clear_api_environment(monkeypatch):
    """Remove any exported API_ variable so each test starts from the same place.

    Without this, a value you have exported in your shell would leak into every test
    and the tests would pass or fail depending on the machine.
    """
    for name in (
        "API_CORS_ORIGINS",
        "API_DEV_ROUTES",
        "API_ANON_RETENTION_DAYS",
        "API_TURN_TIMEOUT_SECONDS",
        "API_GRADING_WORKERS",
        "API_GRADING_TIMEOUT_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)


def build_settings() -> ApiSettings:
    """An ApiSettings built with no .env file read, so only real env vars can influence it.

    `_env_file=None` turns off the .env lookup for this one call. Real environment
    variables are still read, which is exactly what the monkeypatch tests below need.
    """
    return ApiSettings(_env_file=None)  # pyright: ignore[reportCallIssue]


def test_field_list_is_not_empty():
    """Guard: FIELD_NAMES must have at least one entry, or the test below checks nothing."""
    assert FIELD_NAMES  # pyright: ignore[reportAssertAlwaysTrue]


def test_with_nothing_configured_the_built_in_defaults_are_safe():
    """Built-in defaults only (no env, no .env): dev routes off, CORS for the Vite dev server."""
    settings = build_settings()
    assert settings.cors_origins == ("http://localhost:5173",)
    assert settings.dev_routes is False
    assert settings.anon_retention_days == 30
    assert settings.turn_timeout_seconds == 90
    assert settings.grading_workers == 1
    assert settings.grading_timeout_seconds == 120


def test_values_in_a_dotenv_file_replace_the_defaults(tmp_path):
    """A `.env` file is a real source of settings: its values replace the built-in defaults."""
    dotenv = tmp_path / ".env"
    dotenv.write_text("API_DEV_ROUTES=true\nAPI_ANON_RETENTION_DAYS=7\n")

    settings = ApiSettings(_env_file=dotenv)  # pyright: ignore[reportCallIssue]

    assert settings.dev_routes is True
    assert settings.anon_retention_days == 7


def test_a_real_environment_variable_beats_the_dotenv_file(tmp_path, monkeypatch):
    """When both set the same setting, the environment variable wins, as it does in a deployment."""
    dotenv = tmp_path / ".env"
    dotenv.write_text("API_DEV_ROUTES=true\n")
    monkeypatch.setenv("API_DEV_ROUTES", "false")

    settings = ApiSettings(_env_file=dotenv)  # pyright: ignore[reportCallIssue]

    assert settings.dev_routes is False


def test_a_dotenv_file_in_the_working_folder_is_found_without_being_named(tmp_path, monkeypatch):
    """Run from the repository root, the settings find `./.env` on their own."""
    (tmp_path / ".env").write_text("API_DEV_ROUTES=true\n")
    monkeypatch.chdir(tmp_path)

    assert ApiSettings().dev_routes is True  # pyright: ignore[reportCallIssue]


def test_a_dotenv_file_two_folders_up_is_found_too(tmp_path, monkeypatch):
    """Run from `apps/api`, the settings find the repository root's `.env` two folders up."""
    (tmp_path / ".env").write_text("API_DEV_ROUTES=true\n")
    working_folder = tmp_path / "apps" / "api"
    working_folder.mkdir(parents=True)
    monkeypatch.chdir(working_folder)

    assert ApiSettings().dev_routes is True  # pyright: ignore[reportCallIssue]


def test_settings_are_frozen():
    """ApiSettings cannot be changed after it is built."""
    settings = build_settings()
    with pytest.raises(ValidationError):
        settings.dev_routes = True  # type: ignore[misc]


def test_reads_cors_origins_from_environment(monkeypatch):
    """API_CORS_ORIGINS is split on commas into a tuple of origins."""
    monkeypatch.setenv("API_CORS_ORIGINS", "http://localhost:5173,http://localhost:3000")
    settings = build_settings()
    assert settings.cors_origins == ("http://localhost:5173", "http://localhost:3000")


def test_whitespace_and_empty_parts_are_dropped(monkeypatch):
    """Extra spaces and empty entries in API_CORS_ORIGINS do not reach the origin list."""
    monkeypatch.setenv("API_CORS_ORIGINS", " http://a ,, http://b ,")
    settings = build_settings()
    assert settings.cors_origins == ("http://a", "http://b")


def test_dev_routes_true_turns_them_on(monkeypatch):
    """API_DEV_ROUTES=true means the developer routes will be registered."""
    monkeypatch.setenv("API_DEV_ROUTES", "true")
    settings = build_settings()
    assert settings.dev_routes is True


def test_dev_routes_false_keeps_them_off(monkeypatch):
    """API_DEV_ROUTES=false means the developer routes will not be registered."""
    monkeypatch.setenv("API_DEV_ROUTES", "false")
    settings = build_settings()
    assert settings.dev_routes is False


def test_bad_dev_routes_value_raises(monkeypatch):
    """A value that is not a boolean raises ValidationError naming the field."""
    monkeypatch.setenv("API_DEV_ROUTES", "maybe")
    with pytest.raises(ValidationError) as info:
        build_settings()
    assert "dev_routes" in str(info.value)


def test_reads_the_retention_days_from_the_environment(monkeypatch):
    """API_ANON_RETENTION_DAYS sets how many inactive days an anonymous user is kept."""
    monkeypatch.setenv("API_ANON_RETENTION_DAYS", "7")
    assert build_settings().anon_retention_days == 7


def test_zero_retention_days_means_never_purged(monkeypatch):
    """API_ANON_RETENTION_DAYS=0 is valid: data is kept until the user deletes it."""
    monkeypatch.setenv("API_ANON_RETENTION_DAYS", "0")
    assert build_settings().anon_retention_days == 0


@pytest.mark.parametrize("value", ["-5", "forever"])
def test_a_negative_or_non_numeric_retention_raises(monkeypatch, value):
    """Retention must be a whole number of days, zero or more; anything else names the field."""
    monkeypatch.setenv("API_ANON_RETENTION_DAYS", value)
    with pytest.raises(ValidationError) as info:
        build_settings()
    assert "anon_retention_days" in str(info.value)


def test_reads_the_question_deadline_from_the_environment(monkeypatch):
    """API_TURN_TIMEOUT_SECONDS sets how long asking for a question may take, fractions allowed."""
    monkeypatch.setenv("API_TURN_TIMEOUT_SECONDS", "45.5")
    assert build_settings().turn_timeout_seconds == 45.5


@pytest.mark.parametrize("value", ["0.05", "600"])
def test_the_smallest_and_largest_sensible_deadlines_are_accepted(monkeypatch, value):
    """A deadline just above 0 (handy in tests) and exactly 600 seconds are both allowed."""
    monkeypatch.setenv("API_TURN_TIMEOUT_SECONDS", value)
    assert build_settings().turn_timeout_seconds == float(value)


@pytest.mark.parametrize("value", ["0", "-1", "601", "soon"])
def test_a_deadline_that_is_not_between_zero_and_ten_minutes_raises(monkeypatch, value):
    """The deadline must be above 0 and at most 600 seconds; anything else names the field."""
    monkeypatch.setenv("API_TURN_TIMEOUT_SECONDS", value)
    with pytest.raises(ValidationError) as info:
        build_settings()
    assert "turn_timeout_seconds" in str(info.value)


def test_reads_the_grading_pool_size_from_the_environment(monkeypatch):
    """API_GRADING_WORKERS sets how many answers may be graded at the same time."""
    monkeypatch.setenv("API_GRADING_WORKERS", "2")
    assert build_settings().grading_workers == 2


@pytest.mark.parametrize("value", ["1", "2"])
def test_the_smallest_and_largest_grading_pools_are_accepted(monkeypatch, value):
    """A pool of 1 (the default) and a pool of 2 (the most this API allows) both work."""
    monkeypatch.setenv("API_GRADING_WORKERS", value)
    assert build_settings().grading_workers == int(value)


@pytest.mark.parametrize("value", ["0", "3", "-1", "many"])
def test_a_grading_pool_that_is_not_one_or_two_raises(monkeypatch, value):
    """The pool must be 1 or 2 workers; anything else raises an error that names the field."""
    monkeypatch.setenv("API_GRADING_WORKERS", value)
    with pytest.raises(ValidationError) as info:
        build_settings()
    assert "grading_workers" in str(info.value)


def test_reads_the_grading_deadline_from_the_environment(monkeypatch):
    """API_GRADING_TIMEOUT_SECONDS sets how long grading one answer may take, fractions allowed."""
    monkeypatch.setenv("API_GRADING_TIMEOUT_SECONDS", "45.5")
    assert build_settings().grading_timeout_seconds == 45.5


@pytest.mark.parametrize("value", ["0.05", "600"])
def test_the_smallest_and_largest_grading_deadlines_are_accepted(monkeypatch, value):
    """A grading deadline just above 0 (handy in tests) and exactly 600 seconds both work."""
    monkeypatch.setenv("API_GRADING_TIMEOUT_SECONDS", value)
    assert build_settings().grading_timeout_seconds == float(value)


@pytest.mark.parametrize("value", ["0", "-1", "601", "soon"])
def test_a_grading_deadline_outside_zero_to_ten_minutes_raises(monkeypatch, value):
    """The deadline must be above 0 and at most 600 seconds; anything else names the field."""
    monkeypatch.setenv("API_GRADING_TIMEOUT_SECONDS", value)
    with pytest.raises(ValidationError) as info:
        build_settings()
    assert "grading_timeout_seconds" in str(info.value)


@pytest.mark.parametrize("field_name", FIELD_NAMES)
def test_every_field_has_a_description(field_name):
    """Every field carries a description, so printed settings explain themselves."""
    field = ApiSettings.model_fields[field_name]
    assert field.description
