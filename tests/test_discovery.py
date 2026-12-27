from projector import discovery


def test_discovery_runs_on_this_network():
    assert isinstance(discovery.discover(seconds=0.2), list)


def test_an_address_needs_no_discovery(monkeypatch):
    monkeypatch.setattr(discovery, "discover", _no_discovery)
    assert discovery.resolve("10.0.0.4").host == "10.0.0.4"


def test_a_name_selects_one_of_several(monkeypatch):
    found = [discovery.Receiver("Bedroom TV", "10.0.0.2"), discovery.Receiver("43in TCL Roku TV", "10.0.0.3")]
    monkeypatch.setattr(discovery, "discover", lambda: found)
    assert discovery.resolve("tcl").host == "10.0.0.3"


def _no_discovery():
    raise AssertionError("discovery should not run for an IP address")
