"""Inputs of the verdict that were lost although their sources answered: the station reports of a
whole week to one empty station list, the last antennas' forecast and radar to slow text
forecasts that no check reads, and the second of two radar scans that both showed rain."""
from __future__ import annotations

import json
from datetime import timedelta

import pytest

import make_vlba_page as mvp
from vlba import decision as d
from vlba.tests.conftest import PT
from vlba.tests.test_decision import NOW, _entry, _radar_of, _rc
from vlba.tests.test_main import (ECHO, MOVED, _archive_name, _quiet_glm, _radar_state, add_routes, frame_png,
                                  read_page)
from vlba.tests.test_fix_radar_confirm import _late_frame
from weather import http, nws

EMPTY = {"type": "FeatureCollection", "features": [], "observationStations": []}


def _check_of(entry, key):
    return {c["key"]: c for c in entry["verdict"]["checks"]}[key]


def _age(cache, key, days):
    """The cached answer of ``key`` gets this many days older."""
    with open(cache.path(key), encoding="utf-8") as f:
        doc = json.load(f)
    doc["ts"] -= days * 86400
    with open(cache.path(key), "w", encoding="utf-8") as f:
        json.dump(doc, f)


# ---- the station list ----------------------------------------------------------------------------
def test_one_empty_station_list_does_not_switch_the_station_checks_off(cfg, cache, fake_http, monkeypatch):
    """On 2026-12-16 NWS answered five of the twelve antennas with an empty list once. It
    replaced the good one and was kept for its 7 days: for a week neither rain nor a gust at
    the station could make those antennas BAD."""
    _quiet_glm(monkeypatch)
    add_routes(fake_http, cfg)
    key = "stations/%s" % nws._loc(cfg.sites[0])

    def run():
        fake_http.calls.clear()
        pt = mvp.run_once(cfg)["sites"][0]
        return _check_of(pt, "obs_precip")["state"], sum("ABQ/50,60/stations" in c for c in fake_http.calls)
    assert run() == ("ok", 1) and run() == ("ok", 0)        # kept: not asked for at every run
    _age(cache, key, 8)
    fake_http.routes.insert(0, ("ABQ/50,60/stations", json.dumps(EMPTY).encode(), True))
    assert run() == ("ok", 1)                               # the last good list, in that very run
    fake_http.routes.pop(0)
    assert run() == ("ok", 1) and run() == ("ok", 0)        # asked again by the next run
    cache.put(key, EMPTY)                                   # one that an older version kept
    assert run() == ("ok", 1)


# ---- the network budget --------------------------------------------------------------------------
def test_the_text_forecasts_are_fetched_after_the_last_verdict(cfg, fake_http, monkeypatch):
    """The 7-day and the hourly forecast are only shown. A slow NWS office spent the run's
    network budget on them (up to 99 s of 240 s), and the antennas at the end of the list got
    no forecast, observation or radar for their verdicts."""
    _quiet_glm(monkeypatch)
    add_routes(fake_http, cfg)
    text = ("forecast", "forecast/hourly")
    spent = []
    fetch = fake_http.get_bytes

    def get_bytes(url, *a, **kw):
        # the first text forecast finds the server slow: nothing is left for what comes after
        if spent:
            fake_http.calls.append(url)
            raise http.HttpSkipped("skipped: run budget exhausted")
        if "/gridpoints/" in url and url.split("/", 6)[-1].endswith(text):
            spent.append(url)
            fake_http.calls.append(url)
            raise http.HttpError("HTTP 503 from api.weather.gov")
        return fetch(url, *a, **kw)
    monkeypatch.setattr(http, "get_bytes", get_bytes)
    run = mvp.run_once(cfg)
    assert len(spent) == 1
    for entry in run["sites"]:
        assert entry["gridpoint"]["ok"] and entry["obs"]["ok"], entry["slug"]
        assert not entry["forecast"]["ok"] and not entry["hourly"]["ok"]
        states = {c["key"]: c["state"] for c in entry["verdict"]["checks"]}
        assert states["forecast_precip"] == "ok" and states["warning"] == "ok"
    # the reason is recorded per antenna, as for every other product
    assert any("pt forecast" in e and "503" in e for e in run["errors"]), run["errors"]
    assert any("mk hourly forecast" in e for e in run["errors"]), run["errors"]


def test_the_text_forecasts_are_shown_and_a_failed_antenna_gets_none(cfg, fake_http, monkeypatch):
    _quiet_glm(monkeypatch)
    add_routes(fake_http, cfg)
    real = mvp._run_site

    def site(c, cache, run, s, *a, **kw):
        if s["slug"] == "mk":
            raise RuntimeError("bug")
        return real(c, cache, run, s, *a, **kw)
    monkeypatch.setattr(mvp, "_run_site", site)
    pt, mk = mvp.run_once(cfg)["sites"]
    assert pt["forecast"]["ok"] and pt["hourly"]["ok"] and "Sunny" in read_page(cfg)
    assert mvp.NOT_FETCHED not in read_page(cfg)
    assert not mk["forecast"]["ok"] and "bug" in mk["forecast"]["error"]
    assert not any("HFO/255,77/forecast" in c for c in fake_http.calls)


# ---- two scans in a row --------------------------------------------------------------------------
def test_rain_in_every_frame_a_run_reads_is_confirmed(cfg):
    """A run that could not fetch the frame before the newest had counted the newest one alone.
    The next run, minutes later, read rain in both, but passed over the earlier one as older
    than the frame counted last: "unconfirmed", a plain GOOD in the rain."""
    st = {}
    first = dict(_rc(4, True), confirm="unavailable", confirm_reason="the archive did not answer")
    v = d.evaluate(cfg, _entry(radar_check=first), st, NOW - timedelta(minutes=2))
    assert _radar_of(v)["state"] == "unknown" and st["radar_streak"] == 1
    st2 = dict(st)
    v = d.evaluate(cfg, _entry(radar_check=dict(_rc(4, True), earlier=[_rc(8, True)], confirm="examined")), st, NOW)
    assert v["status"] == d.BAD and "on 2 consecutive frames" in _radar_of(v)["detail"]
    assert st["radar_streak"] == 2 and st["radar_last_hit_ts"] == NOW.timestamp()
    # the frame before showed none: a first echo, as before
    v = d.evaluate(cfg, _entry(radar_check=dict(_rc(4, True), earlier=[_rc(8, False)], confirm="examined")), st2, NOW)
    assert _radar_of(v)["state"] == "watch" and v["status"] == d.GOOD
    # neither is rain confirmed by frames older than a clear one an earlier run counted
    st = {}
    d.evaluate(cfg, _entry(radar_check=_rc(2, False)), st, NOW - timedelta(minutes=1))
    v = d.evaluate(cfg, _entry(radar_check=dict(_rc(4, True), earlier=[_rc(8, True)], confirm="examined")), st, NOW)
    assert _radar_of(v)["state"] == "watch" and v["status"] == d.GOOD and st["radar_streak"] == 0


def test_reading_the_same_frames_again_does_not_extend_the_hold(cfg):
    both = dict(_rc(4, True), earlier=[_rc(8, True)], confirm="examined")
    st = {}
    d.evaluate(cfg, _entry(radar_check=both), st, NOW)
    hit = st["radar_last_hit_ts"]
    for k in (2, 5):                                    # runs minutes apart, no newer frame
        v = d.evaluate(cfg, _entry(radar_check=both), st, NOW + timedelta(minutes=k))
        assert _radar_of(v)["state"] == "bad" and st["radar_last_hit_ts"] == hit


@pytest.mark.parametrize("first_run_fails", [False, True])
def test_whole_runs_minutes_apart_agree_on_the_rain(cfg, fake_http, monkeypatch, first_run_fails):
    _quiet_glm(monkeypatch)
    t = _late_frame(monkeypatch, 4)
    fake_http.add(_archive_name(t - timedelta(minutes=2)), frame_png(ECHO))         # the same scan
    fake_http.add(_archive_name(t - timedelta(minutes=4)), frame_png(MOVED))        # the scan before: rain too
    add_routes(fake_http, cfg)
    with monkeypatch.context() as m:
        if first_run_fails:
            m.setattr(mvp.http, "head_ok", lambda *a, **k: None)                    # the archive does not answer
        first = mvp.run_once(cfg)["sites"][0]
    assert _radar_state(first)["state"] == ("unknown" if first_run_fails else "bad")
    second = mvp.run_once(cfg)["sites"][0]
    assert second["slug"] == PT["slug"] and second["verdict"]["status"] == d.BAD
    assert "on 2 consecutive frames" in _radar_state(second)["detail"]
