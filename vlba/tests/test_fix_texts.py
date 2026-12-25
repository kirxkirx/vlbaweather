"""Texts of the page, the verdict and status.json that said more, or something else, than was
known: a coming warning "in effect", a chance of snow as "no snow in the forecast", lightning
"in the last 31 min" when the newest minutes were not published yet, a METAR mirror "not
needed", times of another zone after a clock change, alerts of one site that are unknown."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

import make_vlba_page as mvp
from vlba import decision as d
from vlba import page
from vlba.tests import test_decision as tdec
from vlba.tests import test_main as tm
from vlba.tests.test_fix_glm import PT, _res
from vlba.tests.test_main import read_page, read_status
from vlba.tests.test_page import _alert, _status, run  # noqa: F401  (run: the fixture)
from weather import page as wp
from weather import sun

NOW = tdec.NOW


def _section(html, slug="pt"):
    return html.split('id="site-%s"' % slug)[1].split('id="site-mk"')[0]


def _banner(html):
    return html.split('id="alerts"')[1].split("</div>")[0]


# ---- warnings ------------------------------------------------------------------------------------
def test_a_warning_that_has_not_begun_is_not_in_effect(cfg):
    coming = tdec._alert("Winter Storm Warning", onset=NOW + timedelta(minutes=30), ends=NOW + timedelta(hours=9))
    v = d.evaluate(cfg, tdec._entry(alerts_at=[coming]), {}, NOW)
    begins = (NOW + timedelta(minutes=30)).astimezone(wp.util.tzinfo_for("America/Denver")).strftime("%a %H:%M %Z")
    assert v["status"] == d.BAD and v["reasons"][0].startswith(
        "NWS Winter Storm Warning for the site from %s until " % begins)
    assert "in effect" not in v["reasons"][0] and v["checks"][0]["value"] == "1 about to begin"
    here = tdec._alert("High Wind Warning", onset=NOW - timedelta(hours=1), ends=NOW + timedelta(hours=9))
    v = d.evaluate(cfg, tdec._entry(alerts_at=[coming, here]), {}, NOW)
    assert v["checks"][0]["value"] == "1 in effect, 1 about to begin"
    assert "NWS High Wind Warning in effect for the site until " in v["checks"][0]["detail"]


def test_the_footer_names_the_lead_time_of_the_warnings(cfg):
    assert "an NWS warning in effect over the site, or due to begin within 45 min (" in page.cuts_text(cfg)
    cfg.veto_onset_lead_s = 0
    assert "an NWS warning in effect over the site (" in page.cuts_text(cfg)


# ---- snow ------------------------------------------------------------------------------------------
def test_a_chance_of_snow_is_not_called_no_snow(cfg):
    """The check counts an amount, or snow at least "likely"; the text said "no snow or ice in
    the forecast" above a forecast with a chance of snow."""
    row = tdec._row(weather=[{"coverage": "chance", "weather": "snow", "intensity": None}], weather_covered=True)
    gp = dict(tdec._entry()["gridpoint"], now=row, next=row, hours=[row, row])
    check = [c for c in d.evaluate(cfg, tdec._entry(gridpoint=gp), {}, NOW)["checks"] if c["key"] == "forecast_winter"][0]
    assert check["state"] == "ok"
    assert check["detail"] == "no snow or ice amount, and none likely, in the forecast for this hour or next"
    assert "a snow or ice amount, or snow or ice likely" in page.cuts_text(cfg)
    assert "any snow or ice" not in page.cuts_text(cfg)


# ---- lightning ------------------------------------------------------------------------------------
def _late(minutes, now, flashes=()):
    span = (now - timedelta(minutes=31), now - timedelta(minutes=minutes))
    res = _res({"G19": span, "G18": span}, flashes=flashes)
    return dict(res, window_end=now, window_start=now - timedelta(minutes=31))


def test_the_lightning_tiles_name_the_minutes_examined(cfg, run):  # noqa: F811
    gen = wp._generated(run)
    run["sites"][0]["glm"] = mvp.glm.site_view(_late(0, gen), PT, cfg)
    sec = _section(page.render_html(cfg, run))
    assert sec.count("in the last 31 min</div>") == 2                     # the count and the nearest flash
    run["sites"][0]["glm"] = mvp.glm.site_view(_late(9, gen), PT, cfg)     # the last 9 min: not published yet
    sec = _section(page.render_html(cfg, run))
    span = "%s to %s UTC examined" % tuple((gen - timedelta(minutes=m)).strftime("%H:%M") for m in (31, 9))
    assert '<div class="s">flashes, %s</div>' % span in sec and '<div class="s">%s</div>' % span in sec
    assert "in the last 31 min" not in sec


@pytest.mark.parametrize("behind, partial, label", [
    (0, False, "GLM flashes, last 31 min"), (9, False, "GLM flashes, {} to {} UTC"),
    (9, True, "GLM flashes, {} to {} UTC (partial data)")])
def test_the_map_key_names_the_minutes_examined(cfg, fake_http, monkeypatch, behind, partial, label):
    seen, now = [], wp.util.utcnow()
    monkeypatch.setattr(mvp.mwp.radar, "load_frame", lambda cfg, cache: tm._mrms_result([]))
    monkeypatch.setattr(mvp.glm, "fetch", lambda *a, **kw: _late(behind, now))
    monkeypatch.setattr(mvp.glm, "deps_available", lambda: True)        # (netCDF4 need not be installed)
    if partial:
        real = mvp.glm.site_view
        monkeypatch.setattr(mvp.glm, "site_view", lambda *a: dict(real(*a), partial=True, available=False, error="x"))
    real_maps = mvp._render_maps

    def spy(*a, **kw):
        seen.append(next(x for x in a if isinstance(x, dict) and "glm_label" in x)["glm_label"])
        return real_maps(*a, **kw)
    monkeypatch.setattr(mvp, "_render_maps", spy)
    tm.add_routes(fake_http, cfg)
    mvp.run_once(cfg)
    assert seen[0] == label.format(*((now - timedelta(minutes=m)).strftime("%H:%M") for m in (31, behind)))


# ---- the METARs of a mirror --------------------------------------------------------------------------
def test_metars_from_a_mirror_are_named_by_its_host(cfg, fake_http, monkeypatch):
    """With VLBA_METAR_URL set to a mirror the footer called its METARs "not needed this run"
    while one decided the check, and named aviationweather.gov."""
    cfg.metar_url = "https://m.example/metar"
    tm._late_nws(cfg, fake_http, monkeypatch, [])
    fake_http.routes.insert(0, ("m.example/metar", mvp.json.dumps([tm._metar("KPT1", 37)]).encode(), True))
    mvp.run_once(cfg)
    html, st = read_page(cfg), read_status(cfg)
    assert '<span class="pill"><span class="dot"></span>METARs (m.example): used for 1 site (PT)</span>' in html
    assert "its METAR from m.example when NWS has no recent one" in html
    assert st["metars"] == {"source": "m.example", "used": ["pt"], "unavailable": []}


def test_a_mirror_without_an_answer_is_named_too(cfg, fake_http, monkeypatch):
    cfg.metar_url = "https://m.example/metar"
    tm._late_nws(cfg, fake_http, monkeypatch, [], nws_age=150)           # too old by itself
    fake_http.routes.insert(0, ("m.example/metar", None, False))
    mvp.run_once(cfg)
    html, st = read_page(cfg), read_status(cfg)
    assert "METARs (m.example): unavailable for 1 site (PT)</span>" in html
    assert st["metars"]["unavailable"] == ["pt"] and "pt METARs (m.example): unavailable" in st["problems"]


# ---- the sun --------------------------------------------------------------------------------------------
def test_sun_times_across_a_clock_change_carry_their_zone():
    """Half an hour after midnight on the day the clocks go back: the page is generated in
    MDT, and that day's sunrise is given in MST."""
    now = datetime(2026, 11, 1, 6, 30, tzinfo=timezone.utc)            # 00:30 MDT
    row = wp._sun_html({"sun": sun.sun_summary(PT["lat"], PT["lon"], "America/Denver", now)}, "America/Denver", now)
    assert "times in MDT" in row
    sunrise = row.split("Sunrise</span><b>")[1].split("</b>")[0]
    assert sunrise.endswith(" MST") and sunrise.startswith("06:"), sunrise
    later = datetime(2026, 11, 1, 18, 0, tzinfo=timezone.utc)          # 11:00 MST: one zone again
    row = wp._sun_html({"sun": sun.sun_summary(PT["lat"], PT["lon"], "America/Denver", later)}, "America/Denver", later)
    assert "times in MST" in row and " MST</b>" not in row and "MDT" not in row


def test_the_sun_state_does_not_depend_on_the_sun_row(cfg, fake_http, monkeypatch):
    """WEATHER_SHOW_SUN=0 hides the sites' row of sun times; the summary's marks, status.json
    and the start theme lost the sun with it."""
    monkeypatch.setattr(mvp.mwp.radar, "load_frame", lambda cfg, cache: tm._mrms_result([]))
    tm._quiet_glm(monkeypatch)
    tm.add_routes(fake_http, cfg)
    real = sun.sun_summary
    monkeypatch.setattr(sun, "sun_summary", lambda *a, **k: dict(real(*a, **k), sun_alt_deg=-30.0))
    cfg.show_sun = False
    out = mvp.run_once(cfg)
    html = read_page(cfg)
    assert [s["sun"] for s in out["sites"]] == [None, None] and "Sun &amp; twilight" not in html
    assert [s["sun_up"] for s in out["sites"]] == [False, False] and out["night_default"] is True
    assert "Sun down" in html and "sun ?" not in html
    assert read_status(cfg)["sites"]["pt"]["sun_up"] is False


# ---- alerts of one site ------------------------------------------------------------------------------------
def test_why_the_alerts_of_a_site_are_unknown(cfg, run):  # noqa: F811
    run["alerts"] = _status()
    gap = "the alert query leaves out the site's state or territory"
    for s in run["sites"]:
        s.update(alerts_at=[], alerts_near=[], alerts_feed=dict(_status(ok=False), unknown=gap))
    html = page.render_html(cfg, run)
    line = _banner(html)
    assert line.count("Alerts unknown for") == 1 and line.count('<a href="#site-') == 2       # one line for both
    assert page._e(gap) + ".</p>" in line and "No NWS alerts" not in line
    assert "Alerts unknown: %s." % page._e(gap) in _section(html)
    counts = page.status_doc(cfg, run)["sites"]["pt"]                                          # 0 would read as none
    assert counts["alerts_at"] is None and counts["alerts_near"] is None
    check = d.check_warning(cfg, dict(tdec._entry(), alerts_feed=run["sites"][0]["alerts_feed"]), NOW)[0]
    assert check["state"] == "unknown" and check["detail"] == "the site's alerts are unknown: " + gap


def test_alerts_that_could_not_be_placed_are_named_on_the_page(cfg, run):  # noqa: F811
    run["alerts"] = _status()
    for s in run["sites"]:
        s.update(alerts_at=[], alerts_near=[], alerts_feed=_status())
    run["sites"][0]["alerts_skipped"] = ["Tornado Warning"]
    html = page.render_html(cfg, run)
    assert "1 NWS alert could not be placed (Tornado Warning): whether <a href=" in _banner(html)
    assert " is meant is unknown." in _banner(html) and "No other NWS alerts for these sites." in _banner(html)
    assert "whether this site is meant is unknown." in _section(html)
    assert "No NWS alerts at or near this site" not in _section(html)
    run["sites"][1]["alerts_skipped"] = ["Tornado Warning"]
    banner = _banner(page.render_html(cfg, run))
    assert banner.count("could not be placed") == 1 and " are meant is unknown." in banner
    run["sites"][0]["alerts_at"] = [_alert()]
    assert "whether this site is meant is unknown." in _section(page.render_html(cfg, run))


def test_an_alert_that_could_not_be_placed_is_a_problem_of_the_run(cfg, fake_http, monkeypatch):
    monkeypatch.setattr(mvp.mwp.radar, "load_frame", lambda cfg, cache: tm._mrms_result([]))
    tm._quiet_glm(monkeypatch)
    tm.add_routes(fake_http, cfg)
    monkeypatch.setattr(mvp.alerts, "site_alerts", lambda *a: {"at": [], "candidates": [], "skipped": ["Tornado Warning", None]})
    mvp.run_once(cfg)
    st = read_status(cfg)
    assert "pt 2 alert(s) could not be placed (Tornado Warning, unnamed): whether the site is meant is unknown" in \
        st["errors"], st["errors"]
