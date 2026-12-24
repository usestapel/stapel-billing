"""The suite cannot reach the network (``tests/network_guard.py``)."""
import socket

import pytest

from stapel_billing.tests import network_guard


@pytest.mark.parametrize("target", [("example.com", 443), ("192.0.2.1", 80)])
def test_a_remote_target_is_refused_and_noted(target):
    with pytest.raises(network_guard.NetworkBlocked):
        socket.create_connection(target, timeout=1)
    assert network_guard.attempts == [f"{target[0]}:{target[1]}"]
    network_guard.attempts.clear()


def test_the_provider_sdk_is_refused_too():
    import stripe

    with pytest.raises(stripe.APIConnectionError):
        stripe.StripeClient(
            "sk_test_x", http_client=stripe.RequestsClient(), max_network_retries=0
        ).customers.retrieve("cus_x")
    assert network_guard.attempts == ["api.stripe.com:443"]
    network_guard.attempts.clear()


def test_a_local_target_is_not_refused():
    with socket.create_server(("127.0.0.1", 0)) as server:
        socket.create_connection(server.getsockname(), timeout=1).close()
    assert network_guard.attempts == []
