"""Configuration management for Listmonk MCP server using pydantic-settings."""

from collections.abc import Iterable
from typing import TypeVar
from urllib.parse import urlsplit, urlunsplit

from pydantic import Field, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Settings = TypeVar("Settings", bound=BaseSettings)

ENV_PREFIX = "LISTMONK_MCP_"


class Config(BaseSettings):
    """Main configuration class with automatic environment variable loading."""

    # Listmonk configuration
    url: str = Field(..., description="Listmonk server URL")
    username: str = Field(..., description="API username")
    password: str = Field(..., description="API token")
    timeout: int = Field(default=30, description="Request timeout in seconds")
    max_retries: int = Field(default=3, description="Maximum retry attempts")
    # Listmonk's own upload.max_file_size default is 5000 KB. None disables the
    # client-side limit; it must never reach a comparison.
    max_upload_bytes: int | None = Field(
        default=5000 * 1024, description="Largest media upload accepted, in bytes"
    )

    # The operator's own addresses: the only recipients test_campaign may send to.
    # Comma-separated; empty (the default) keeps every test send refused.
    test_recipients: str = Field(
        default="", description="Comma-separated addresses test sends may go to"
    )

    # Lists a campaign may be sent to by the send identity (comma-separated
    # ids). Empty (the default) keeps every send refused.
    send_lists: str = Field(
        default="", description="Comma-separated list ids the send identity may send to"
    )

    model_config = SettingsConfigDict(
        env_prefix=ENV_PREFIX,
        env_file='.env',
        env_file_encoding='utf-8',
        case_sensitive=False,
        extra='ignore',
        hide_input_in_errors=True,  # the input includes the API token
    )

    @field_validator('url')
    @classmethod
    def validate_url(cls, v: str) -> str:
        """Validate URL format."""
        if not v.startswith(('http://', 'https://')):
            raise ValueError("URL must start with http:// or https://")
        return v.rstrip('/')

    @field_validator('timeout')
    @classmethod
    def validate_timeout(cls, v: int) -> int:
        """Validate timeout is positive."""
        if v <= 0:
            raise ValueError("Timeout must be positive")
        return v

    @field_validator('max_retries')
    @classmethod
    def validate_max_retries(cls, v: int) -> int:
        """Validate max_retries is non-negative."""
        if v < 0:
            raise ValueError("Max retries must be non-negative")
        return v

    @field_validator('max_upload_bytes')
    @classmethod
    def validate_max_upload_bytes(cls, v: int | None) -> int | None:
        """Validate the upload limit is positive, or None for no limit."""
        if v is not None and v <= 0:
            raise ValueError("max_upload_bytes must be positive, or unset for no limit")
        return v

    @field_validator('test_recipients')
    @classmethod
    def validate_test_recipients(cls, v: str) -> str:
        """Each entry must be one plain address."""
        for address in (a.strip() for a in v.split(",")):
            if address and (address.count("@") != 1 or any(c.isspace() for c in address)):
                raise ValueError("test_recipients must be comma-separated email addresses")
        return v

    @field_validator('send_lists')
    @classmethod
    def validate_send_lists(cls, v: str) -> str:
        """Each entry must be a list id."""
        for item in (a.strip() for a in v.split(",")):
            if item and not item.isdigit():
                raise ValueError("send_lists must be comma-separated list ids")
        return v

    def send_list_set(self) -> frozenset[int]:
        """The list ids a campaign send may target."""
        return frozenset(int(a) for a in self.send_lists.split(",") if a.strip())

    def test_recipient_set(self) -> frozenset[str]:
        """The allow-listed test recipients, normalised."""
        return frozenset(a.strip().lower() for a in self.test_recipients.split(",") if a.strip())


# Every variable this server reads: the fields above and in tool_access, and
# what auth, server and transport read themselves.
KNOWN_SETTINGS = frozenset(
    {f"{ENV_PREFIX}{field.upper()}" for field in Config.model_fields}
    | {
        "LISTMONK_MCP_ALLOWED_HOSTS",
        "LISTMONK_MCP_AUTH_TOKEN_SHA256",
        "LISTMONK_MCP_BIND_ADDR",
        "LISTMONK_MCP_BUILD_REVISION",
        "LISTMONK_MCP_DISABLED_TOOLS",
        "LISTMONK_MCP_METRICS_BIND_ADDR",
        "LISTMONK_MCP_READ_ONLY",
        "LISTMONK_MCP_SEND_TOKEN_SHA256",
        "LISTMONK_MCP_TOOLS",
        "LISTMONK_MCP_TRANSPORT",
    }
)


def unknown_settings(names: Iterable[str]) -> list[str]:
    """The variables with this server's prefix that it does not read."""
    unknown = {
        name for name in names
        if name.startswith(ENV_PREFIX) and name.upper() not in KNOWN_SETTINGS
    }
    # Kubernetes adds these where a Service has the name of this server.
    if f"{ENV_PREFIX}SERVICE_HOST" in unknown:
        added = (f"{ENV_PREFIX}SERVICE_", f"{ENV_PREFIX}PORT")
        unknown = {name for name in unknown if not name.startswith(added)}
    return sorted(unknown)


def read_settings(kind: type[Settings]) -> Settings:
    """Read settings; an error names the variables, never their values."""
    try:
        return kind()
    except ValidationError as e:
        lines = []
        for error in e.errors(include_url=False, include_input=False):
            name = ENV_PREFIX + "_".join(str(part) for part in error["loc"]).upper()
            if error["type"] == "missing":
                lines.append(f"{name} is required but not set")
            else:
                lines.append(f"{name}: {error['msg'].removeprefix('Value error, ')}")
        raise ValueError("\n".join(lines)) from None


# Global configuration instance
_config: Config | None = None


def load_config() -> Config:
    """Load configuration from environment variables and an optional .env file."""
    global _config
    _config = read_settings(Config)
    return _config


def get_config() -> Config:
    """Get the global configuration instance."""
    global _config
    if _config is None:
        _config = load_config()
    return _config


def validate_config() -> None:
    """Validate that all required configuration is present."""
    config = get_config()

    if not config.url:
        raise ValueError("Listmonk URL is required (set LISTMONK_MCP_URL)")
    if not config.username:
        raise ValueError("Listmonk API username is required (set LISTMONK_MCP_USERNAME)")
    if not config.password:
        raise ValueError("Listmonk API token is required (set LISTMONK_MCP_PASSWORD)")


def without_login(url: str) -> str:
    """The address without a user name or password in it, for people and logs."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=parts.netloc.rpartition("@")[2]))
