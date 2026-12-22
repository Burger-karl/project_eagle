import pytest


@pytest.fixture(autouse=True)
def broker_is_up():
    """Views ask utils.tasks.broker_up() before queuing. Tests run with Redis 'up' unless they say otherwise."""
    from unittest.mock import patch
    with patch("utils.tasks.broker_up", return_value=True) as up:
        yield up
