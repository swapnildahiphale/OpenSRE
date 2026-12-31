import pytest
from src.crypto import encryption


@pytest.fixture(autouse=True)  # pragma: allowlist secret
def _fresh_encryption_service():
    """The Fernet singleton must not carry a key from one test to the next."""
    encryption._encryption_service = None
    yield
    encryption._encryption_service = None
