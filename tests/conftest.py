import pytest

from ringcentral_mcp import token_cache


@pytest.fixture(autouse=True)
def empty_token_cache():
    token_cache.clear()
    yield
    token_cache.clear()
