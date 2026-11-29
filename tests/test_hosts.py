"""One backend serves the board (app/hosts.py): the one started first among those still announcing themselves."""
import json
import time

import pytest

from app import display, hosts


@pytest.fixture
def running(monkeypatch):
    monkeypatch.setattr(hosts, "started", time.monotonic() - 60)   # announcing for a minute
    monkeypatch.setattr(hosts, "connected", time.monotonic() - 60)
    monkeypatch.setattr(hosts, "others", {})
    monkeypatch.setattr(hosts, "SINCE", 1000.0)


def announce(other, since):
    hosts.heard(json.dumps({"id": other, "since": since}).encode())


def test_alone_it_serves_the_board(running):
    assert hosts.leader()


def test_a_backend_started_earlier_takes_the_board(running):
    announce("aaaa", 900.0)
    assert not hosts.leader()


def test_a_backend_started_later_leaves_it(running):
    announce("bbbb", 1100.0)
    assert hosts.leader()


def test_a_silent_backend_counts_as_gone(running, monkeypatch):
    announce("aaaa", 900.0)
    monkeypatch.setattr(hosts, "ALIVE", -1.0)
    assert hosts.leader()


def test_own_and_broken_announcements_are_ignored(running):
    announce(hosts.ID, 1.0)
    hosts.heard(b"not json")
    assert hosts.leader()


def test_waits_to_hear_the_others_after_starting(monkeypatch):
    monkeypatch.setattr(hosts, "started", time.monotonic())
    monkeypatch.setattr(hosts, "connected", time.monotonic())
    monkeypatch.setattr(hosts, "others", {})
    assert not hosts.leader()


def test_slow_broker_connection_doesnt_take_the_board(monkeypatch):
    """Long after starting, but MQTT still connecting: nobody heard yet doesn't mean nobody is there."""
    monkeypatch.setattr(hosts, "started", time.monotonic() - 60)
    monkeypatch.setattr(hosts, "connected", None)
    monkeypatch.setattr(hosts, "others", {})
    assert not hosts.leader()
    announce(hosts.ID, hosts.SINCE)   # our own announcement comes back: connected, the settle time starts now
    assert hosts.connected is not None and not hosts.leader()


def test_no_display_window_on_the_second_laptop(running, monkeypatch):
    launcher = display.Launcher.__new__(display.Launcher)
    launcher.browser, launcher.windows, launcher.opened = "chrome", {}, {}
    monkeypatch.setattr(display, "board_seen", {"Z.1.04": time.monotonic()})
    assert launcher.wanted("Z.1.04")
    announce("aaaa", 900.0)
    assert not launcher.wanted("Z.1.04")


def test_the_boards_host_takes_the_board_from_an_earlier_backend(running, monkeypatch):
    announce("aaaa", 900.0)
    assert not hosts.leader()
    monkeypatch.setattr(hosts, "SINCE", 0.0)   # BOARD_HOST: announced as started at time 0
    assert hosts.leader()


def test_another_backend_leaves_the_board_to_the_host(running):
    announce("hhhh", 0.0)   # the host, also as seen by older code that only compares start times
    assert not hosts.leader()
