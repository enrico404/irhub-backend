import inspect

import broadlink
import pytest
from broadlink.remote import rm4mini, rmmini


def test_broadlink_discovery_hello_setup_and_ping_signatures() -> None:
    assert list(inspect.signature(broadlink.discover).parameters) == [
        "timeout",
        "local_ip_address",
        "discover_ip_address",
        "discover_ip_port",
    ]
    assert list(inspect.signature(broadlink.hello).parameters) == [
        "ip_address",
        "port",
        "timeout",
    ]
    assert list(inspect.signature(broadlink.setup).parameters) == [
        "ssid",
        "password",
        "security_mode",
        "ip_address",
    ]
    assert "ip_address" in inspect.signature(broadlink.ping).parameters


def test_library_knows_rm_mini_3_and_rm4_mini() -> None:
    rm3_names = {name for name, _brand in broadlink.SUPPORTED_TYPES[broadlink.rmmini].values()}
    rm4_names = {name for name, _brand in broadlink.SUPPORTED_TYPES[broadlink.rm4mini].values()}

    assert "RM mini 3" in rm3_names
    assert "RM4 mini" in rm4_names


@pytest.mark.parametrize("device_cls", [rmmini, rm4mini])
def test_mini_remotes_expose_learn_and_send(device_cls: type) -> None:
    for name in ("auth", "enter_learning", "check_data", "send_data", "ping"):
        assert callable(getattr(device_cls, name))

    assert list(inspect.signature(device_cls.enter_learning).parameters) == ["self"]
    assert list(inspect.signature(device_cls.check_data).parameters) == ["self"]
    assert list(inspect.signature(device_cls.send_data).parameters) == ["self", "data"]
