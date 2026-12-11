import pytest
import structlog


@pytest.fixture(autouse=True)
def isolated_logging():
    """Other tests configure structlog against a captured stdout that pytest later closes;
    give each test here a logger that writes nowhere."""
    structlog.reset_defaults()
    structlog.configure(logger_factory=structlog.ReturnLoggerFactory())
    yield
    structlog.reset_defaults()
