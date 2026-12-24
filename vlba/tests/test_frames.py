"""vlba.frames: the MRMS frames of a run from NOAA's own files, and from IEM's pictures where
NOAA has none."""
from __future__ import annotations

import io
import math
import os
from datetime import datetime, timedelta, timezone

import pytest
from PIL import Image

from weather import geo, http, util
from weather import radar as wradar
import make_vlba_page as mvp                     # noqa: E402  (conftest put vlbaweather on sys.path)
from vlba import frames, mrms, radarcheck
from vlba.tests.conftest import PT, conus_file
from vlba.tests.test_main import ECHO, MOVED, _quiet_glm, _radar_row, _radar_state, add_routes, read_page, read_status
from vlba.tests.test_mrms import _index_page, _listing

UTC = timezone.utc
NOW = datetime(2026, 12, 24, 20, 31, 20, tzinfo=UTC)
HOSTS = {"noaa-mrms-pds.s3.amazonaws.com": "bucket", "mtarchive.geol.iastate.edu": "mirror",
         "mesonet.agron.iastate.edu": "iem"}
WEST = 230.005                          # the longitude of the first cell's centre, as MRMS writes it


def ago(minutes):
    """The frame time ``minutes`` before 20:30Z, the last even minute before ``NOW``."""
    return datetime(2026, 12, 24, 20, 30, tzinfo=UTC) - timedelta(minutes=minutes)


def iem_png(cells=(), index=124):
    """IEM's picture of a frame: no echo (index 0) but ``index`` (30 dBZ) around ``cells``."""
    img = Image.new("P", (geo.MRMS_W, geo.MRMS_H), 0)
    img.putpalette([v for i in range(256) for v in (i, i, i)])
    for lat, lon in cells:
        c, r = geo.mrms_cell(lat, lon)
        img.paste(index, (c - 3, r - 3, c + 4, r + 4))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class Archives:
    """NOAA's bucket, its mirror and IEM's pictures: for each, the echoes of the frames it has
    (``{time: cells}``; bytes instead of the cells are served as they are), or None while the
    host does not answer. Everything else goes to ``fake_http``."""

    def __init__(self, bucket=(), mirror=(), iem=()):
        self.have = {"bucket": bucket, "mirror": mirror, "iem": iem}
        for name, v in self.have.items():
            if v is not None and not isinstance(v, dict):
                self.have[name] = {t: () for t in v}
        self.calls = []
        self.other = None

    def _files(self, url):
        name = HOSTS.get(url.split("/")[2])
        if name is None:
            return None, None
        self.calls.append((name, url))
        if self.have[name] is None:
            raise http.HttpError("connection to %s failed: <urlopen error timed out>" % url.split("/")[2])
        return name, self.have[name]

    def head_ok(self, url, cfg, timeout=15.0):
        try:
            name, files = self._files(url)
        except http.HttpError:
            return None
        if name is None:
            return self.other.head_ok(url, cfg, timeout)
        return self._time(url, "%Y%m%d%H%M") in files

    def get_bytes(self, url, cfg, **kw):
        name, files = self._files(url)
        if name is None or "HAWAII/" in url:
            return self.other.get_bytes(url, cfg, **kw)
        if "list-type=2" in url:
            return _listing(*(mrms._key("CONUS", mrms.MRMS_CONUS_PRODUCT, t) for t in sorted(files)
                              if t.strftime("%Y%m%d-%H") == url[-11:])).encode()
        if url.endswith("*"):
            if not any(t.strftime("%Y%m%d") == url[-12:-4] for t in files):     # a day's directory comes with
                raise http.HttpError("HTTP 404 for %s" % url, status=404)     # its first file
            return _index_page(*(t for t in sorted(files) if t.strftime("%Y%m%d-%H") == url[-12:-1])).encode()
        t = self._time(url, "%Y%m%d%H%M" if name == "iem" else "%Y%m%d-%H%M%S")
        if t not in files:
            raise http.HttpError("HTTP 404 for %s" % url, status=404)
        if isinstance(files[t], bytes):
            return files[t]
        return iem_png(files[t]) if name == "iem" else conus_file(t, files[t])

    @staticmethod
    def _time(url, fmt):
        stamp = url.rsplit("_", 1)[1].split(".")[0]
        return datetime.strptime(stamp, fmt).replace(tzinfo=UTC)

    def asked(self, name):
        """What ``name`` was asked for: the times of the files, "list" for a listing."""
        return ["list" if "list-type=2" in u or u.endswith("*") else
                self._time(u, "%Y%m%d%H%M" if n == "iem" else "%Y%m%d-%H%M%S") for n, u in self.calls if n == name]


@pytest.fixture
def archives(monkeypatch, fake_http):
    """``archives(bucket=..., mirror=..., iem=...)`` puts the three in the place of the network,
    at 20:31:20Z."""
    def make(**have):
        a = Archives(**have)
        a.other = fake_http
        monkeypatch.setattr(http, "get_bytes", a.get_bytes)
        monkeypatch.setattr(http, "head_ok", a.head_ok)
        monkeypatch.setattr(util, "utcnow", lambda: NOW)
        return a
    return make


# ---- NOAA's file as a frame ----------------------------------------------------------------
def test_a_value_gets_the_index_iem_gives_it():
    """floor((dBZ + 32) * 2), held to 0..254: 5 dBZ, the weakest echo drawn and the limit of the
    radar check, is index 74, 4.9 dBZ is 73; "no echo" and "no coverage" are both 0."""
    table = frames._palette_table(-9990.0, 0, 1, 65536)
    for dbz, index in ((-999, 0), (-99, 0), (-32, 0), (-31.6, 0), (-31.5, 1), (4.9, 73), (5.0, 74), (5.4, 74),
                       (5.5, 75), (30, 124), (94.9, 253), (95, 254), (200, 254)):
        assert table[round(dbz * 10) + 9990] == index, dbz
    assert table[10040] / 2.0 - 32 == 5.0
    # in floating point 0.3 * 2 is 0.6 and never quite a whole number; in a packing of its own
    # (R 0, E -1: steps of 0.05 dBZ) every half dBZ still starts its index
    fine = frames._palette_table(0.0, -1, 1, 256)
    assert all(fine[x] == math.floor((x / 20.0 + 32) * 2 + 1e-9) for x in range(256))


def test_noaas_file_makes_iems_picture():
    t = ago(0)
    im = frames.palette_image(*mrms._read(conus_file(t, ECHO), mrms.MRMS_CONUS_PRODUCT, t))
    pic = wradar._open_frame(iem_png(ECHO))
    assert im.mode == "L" and im.size == pic.size and im.tobytes() == pic.tobytes()
    ring = radarcheck.mrms_ring(im, PT["lat"], PT["lon"], 30.0, 5.0)
    assert ring["in_ring"] and ring == radarcheck.mrms_ring(pic, PT["lat"], PT["lon"], 30.0, 5.0)
    assert radarcheck.ring_digest(im, PT["lat"], PT["lon"], 30.0) == radarcheck.ring_digest(pic, PT["lat"], PT["lon"], 30.0)
    # the picture kept in the cache is read back as it was
    buf = io.BytesIO()
    im.save(buf, format="PNG", compress_level=1)
    assert wradar._open_frame(buf.getvalue()).tobytes() == pic.tobytes()


def test_a_file_of_eight_bit_values_is_read_too():
    grid = {"ni": geo.MRMS_W, "nj": geo.MRMS_H, "la1": 54.995, "lo1": WEST, "di": 0.01, "dj": 0.01, "scan": 0}
    im = Image.new("L", (geo.MRMS_W, geo.MRMS_H), 0)
    im.putpixel((5, 3499), 80)
    out = frames.palette_image({"grid": grid, "drs": {"R": -30.0, "E": 0, "D": 0, "nbits": 8}}, im)
    assert (out.getpixel((0, 0)), out.getpixel((5, 3499))) == (4, 164)              # -30 and 50 dBZ


@pytest.mark.parametrize("change", [
    {"ni": 6999}, {"nj": 3499}, {"la1": 54.985}, {"lo1": 230.015}, {"lo1": -129.985}, {"di": 0.0101},
    {"dj": 0.0099}, {"scan": 0x40}, {"E": 65}, {"E": -65}, {"D": 21}, {"D": -21}])
def test_a_file_on_another_grid_is_no_frame(change):
    """A cell's place in a frame is worked out from IEM's grid: a file on any other one (a
    shifted corner, rows from south to north) would put its echoes at the wrong places."""
    meta = {"grid": {"ni": geo.MRMS_W, "nj": geo.MRMS_H, "la1": 54.995, "lo1": WEST, "di": 0.01, "dj": 0.01, "scan": 0},
            "drs": {"R": -9990.0, "E": 0, "D": 1, "nbits": 16}}
    for part in meta.values():
        part.update({k: v for k, v in change.items() if k in part})
    with pytest.raises(ValueError, match="grid|packing"):
        frames.palette_image(meta, Image.new("L", (1, 1)))


# ---- the newest frame ----------------------------------------------------------------------
def test_the_newest_frame_comes_from_noaa(cfg, cache, archives):
    a = archives(bucket={ago(0): ECHO, ago(2): (), ago(4): ()}, mirror=[ago(0)], iem=[ago(6)])
    res = frames.load(cfg, cache)
    assert (res["ok"], res["stale"], res["error"], res["source"], res["note"]) == (True, False, None, "bucket", None)
    assert res["ts"] == ago(0) and res["url"].endswith("20261224-203000.grib2.gz")
    assert radarcheck.mrms_ring(res["image"], PT["lat"], PT["lon"], 30.0, 5.0)["in_ring"]
    assert a.asked("bucket") == ["list", ago(0)] and a.asked("mirror") == a.asked("iem") == []
    # the coverage is read from the same file, without another request
    cov = mrms.coverage(cfg, "CONUS", res["ts"], [PT], 30.0, got=res["file"])
    assert cov["ok"] and cov["ts"] == ago(0) and (cov["source"], cov["older"], cov["behind_s"]) == ("bucket", False, 0)
    assert cov["sites"]["pt"]["covered_pct"] == 100.0 and cov["sites"]["pt"]["echo_cells"] == 49
    assert len(a.calls) == 2


@pytest.mark.parametrize("bucket, mirror, iem, source, minutes, note", [
    ([0], None, None, "bucket", 0, None),
    ([4], [0], [4], "bucket", 4, None),                               # not late: nobody else is asked
    ([6], [0], [4], "mirror", 0, "bucket: no file of the last 6 min"),
    ([6], {0: b"", 2: ()}, [4], "mirror", 2, "bucket: no file of the last 6 min; mirror: the file of 20:30:00Z"),
    ([28], [8], [6], "IEM", 6, "NOAA: its newest file is 9 min old; bucket: no file of the last 6 min"),
    ([12], [12], [6], "IEM", 6, "its newest file is 13 min old"),
    ([12], [14], [14], "bucket", 12, "its newest file is 13 min old; IEM: no newer frame"),
    ([12], [12], [12], "bucket", 12, "IEM: no newer frame"),          # the same frame at both
    ([14], [12], None, "mirror", 12, "IEM: MRMS archive unreachable"),
    (None, [2], [6], "mirror", 2, "bucket: connection to noaa-mrms-pds.s3.amazonaws.com failed: <urlopen error timed out>"),
    (None, None, [6], "IEM", 6, "NOAA: no SeamlessHSR_00.00 file of the last 24 min (bucket: connection to "),
    ([], [], [6], "IEM", 6, "NOAA: no SeamlessHSR_00.00 file of the last 24 min"),
    ([26], [], [6], "IEM", 6, "NOAA: no SeamlessHSR_00.00 file of the last 24 min"),        # too old to count
])
def test_the_newer_frame_of_both_sources(cfg, cache, archives, bucket, mirror, iem, source, minutes, note):
    """NOAA's newest file while it is no more than 6 min old; else the newer of NOAA's and
    IEM's frames. ``note`` says what was wrong at the sources before it."""
    archives(**{k: v if v is None else {ago(m): v[m] if isinstance(v, dict) else () for m in v}
                for k, v in (("bucket", bucket), ("mirror", mirror), ("iem", iem))})
    res = frames.load(cfg, cache)
    assert res["ok"] and not res["stale"] and res["error"] is None
    assert (res["source"], res["ts"]) == (source, ago(minutes)) and (res["file"] is None) == (source == "IEM")
    if note is None:
        assert res["note"] is None
    else:
        assert note in res["note"] and "http" not in res["note"], res["note"]


@pytest.mark.parametrize("bad", [b"", b"<html>login</html>", conus_file(ago(2))[:-20], conus_file(ago(4))],
                         ids=["empty", "a page", "cut short", "data of another time"])
def test_a_broken_file_is_passed_over_for_the_one_before_it(cfg, cache, archives, bad):
    archives(bucket={ago(0): bad, ago(2): ()}, mirror=None, iem=None)
    res = frames.load(cfg, cache)
    assert res["ok"] and res["ts"] == ago(2) and res["source"] == "bucket" and res["file"]["meta"]["ts"] == ago(2)
    assert "the file of 20:30:00Z" in res["note"]


@pytest.mark.parametrize("source", ["bucket", "mirror", "IEM"])
@pytest.mark.parametrize("now, newest", [
    ((2026, 12, 25, 0, 0, 40), (2026, 12, 24, 23, 58)),         # the new day has no file yet
    ((2027, 1, 1, 0, 1, 20), (2027, 1, 1, 0, 0)),
    ((2027, 1, 1, 0, 5, 20), (2027, 1, 1, 0, 4)),
    ((2026, 12, 24, 21, 0, 40), (2026, 12, 24, 20, 58))])
def test_the_frames_on_both_sides_of_midnight(cfg, cache, archives, monkeypatch, source, now, newest):
    """The newest frame and those before it, each in the directory of its own day and hour; the
    mirror has none for a day without a file."""
    now, newest = datetime(*now, tzinfo=UTC), datetime(*newest, tzinfo=UTC)
    if source == "IEM":
        newest -= timedelta(minutes=6)          # its pictures come later
    times = [newest - timedelta(minutes=2 * i) for i in range(4)]
    archives(**{source.lower(): times})
    monkeypatch.setattr(util, "utcnow", lambda: now)
    res = frames.load(cfg, cache)
    assert res["ok"] and not res["stale"] and (res["source"], res["ts"]) == (source, newest)
    earlier = frames.Earlier(cfg, source)
    assert all(earlier.get(t) is not None for t in times[1:]) and earlier.get(times[-1] - timedelta(minutes=2)) is None


def test_a_file_on_another_grid_leaves_the_frame_to_iem(cfg, cache, archives, monkeypatch):
    archives(bucket=[ago(0)], mirror=[ago(0)], iem=[ago(6)])
    real = mrms.newest

    def shifted(*a, **k):
        got = real(*a, **k)
        got["meta"]["grid"]["la1"] = 50.0
        return got
    monkeypatch.setattr(mrms, "newest", shifted)
    res = frames.load(cfg, cache)
    assert res["ok"] and res["source"] == "IEM" and "not that of the radar frames" in res["note"]
    # nor does any other surprise in reading NOAA's file cost the run its frame
    monkeypatch.setattr(mrms, "newest", lambda *a, **k: 1 // 0)
    res = frames.load(cfg, cache)
    assert res["ok"] and res["source"] == "IEM" and res["note"] == "NOAA: failed (ZeroDivisionError)"


def test_a_copy_is_reused_only_when_neither_source_has_a_frame(cfg, cache, archives):
    """The frame of the last run, whichever source it came from, stands in (labelled stale) for
    ``radar_max_stale`` seconds; the error says what failed at each source."""
    archives(bucket={ago(0): ECHO})
    first = frames.load(cfg, cache)
    archives(bucket=None, mirror=None, iem=None)
    res = frames.load(cfg, cache)
    assert res["ok"] and res["stale"] and res["ts"] == ago(0) and res["source"] is None and res["file"] is None
    assert res["image"].tobytes() == first["image"].tobytes()
    assert res["error"].startswith("NOAA: no SeamlessHSR_00.00 file of the last 24 min (bucket: connection to ")
    assert "; IEM: MRMS archive unreachable" in res["error"] and "http" not in res["error"]
    # an older file of NOAA's still wins over the copy
    archives(bucket=[ago(14)], mirror=None, iem=None)
    res = frames.load(cfg, cache)
    assert res["ok"] and not res["stale"] and res["ts"] == ago(14) and res["source"] == "bucket"
    cfg.radar_max_stale = -1
    archives(bucket=None, mirror=None, iem=None)
    res = frames.load(cfg, cache)
    assert not res["ok"] and res["image"] is None and "; IEM: " in res["error"]


def test_a_cache_that_cannot_be_written_costs_no_frame(cfg, cache, archives, monkeypatch):
    archives(bucket=[ago(0)])

    def full(*a, **k):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(cache, "put_bytes", full)
    res = frames.load(cfg, cache)
    assert res["ok"] and res["ts"] == ago(0) and res["note"] is None


# ---- the frames before it ------------------------------------------------------------------
def test_an_earlier_frame_comes_from_the_source_of_the_newest_first(cfg, archives):
    everywhere = {ago(2): ECHO}
    for first, order in (("bucket", ["bucket", "mirror", "iem"]), ("mirror", ["bucket", "mirror", "iem"]),
                         ("IEM", ["iem", "bucket", "mirror"])):
        for i, name in enumerate(order):
            a = archives(**{n: everywhere for n in order[i:]})      # the sources before it have no such frame
            im = frames.Earlier(cfg, first).get(ago(2))
            assert radarcheck.mrms_ring(im, PT["lat"], PT["lon"], 30.0, 5.0)["in_ring"]
            assert list(dict.fromkeys(n for n, _ in a.calls)) == order[:i + 1]


def test_an_earlier_frame_is_of_exactly_the_time_asked_for(cfg, archives):
    """Its neighbour must not stand in: the search counts the frames in steps of 2 min, and a
    frame read twice under two times would confirm itself."""
    a = archives(bucket=[ago(0), ago(4)], mirror=[ago(4)], iem=[ago(4)])
    earlier = frames.Earlier(cfg, "bucket")
    assert earlier.get(ago(2)) is None and a.asked("bucket") == a.asked("mirror") == a.asked("iem") == [ago(2)]
    assert earlier.get(ago(4)) is not None and not earlier.failed


def test_a_source_that_fails_is_not_asked_for_another_frame(cfg, archives):
    a = archives(bucket=None, mirror={ago(2): b"no such thing"}, iem=[ago(4), ago(6)])
    earlier = frames.Earlier(cfg, "bucket")
    assert earlier.get(ago(2)) is None                      # IEM says it has none; the others failed
    assert earlier.get(ago(4)) is not None and earlier.get(ago(6)) is not None
    assert a.asked("bucket") == a.asked("mirror") == [ago(2)]
    assert "timed out" in earlier.failed["bucket"] and "the file of 20:28:00Z" in earlier.failed["mirror"]
    a.have["iem"] = None
    for _ in range(2):
        with pytest.raises(frames.Unavailable) as e:
            earlier.get(ago(8))
        assert str(e.value).startswith("bucket: connection to noaa-mrms-pds") and "; mirror: " in str(e.value)
        assert str(e.value).endswith("; IEM: did not answer") and "http" not in str(e.value)
    assert len(a.asked("iem")) == 6                         # a HEAD and a GET each, but for 20:28Z and the last


def test_a_slow_noaa_is_given_up_for_iem(cfg, archives, monkeypatch):
    """25 s for each file: after 60 s for all of them together the rest comes from IEM."""
    a = archives(bucket=[ago(m) for m in (2, 4, 6, 8)], iem=[ago(m) for m in (6, 8)])
    earlier = frames.Earlier(cfg, "bucket")
    now = iter(range(25, 1000, 25))
    monkeypatch.setattr(mrms, "_clock", lambda: earlier.files.deadline - mrms.LOOKUP_DEADLINE_S + next(now))
    assert all(earlier.get(ago(m)) is not None for m in (2, 4, 6, 8))
    assert a.asked("bucket") == [ago(2), ago(4)] and "60 s ran out" in earlier.failed["bucket"]


def test_a_picture_of_iems_that_cannot_be_read_is_a_failure(cfg, archives):
    archives(iem={ago(2): b"<html>"})
    earlier = frames.Earlier(cfg, "IEM")
    assert earlier.get(ago(2)) is None and earlier.failed == {"IEM": "not a PNG image"}      # NOAA has none


# ---- the whole run ---------------------------------------------------------------------------
@pytest.fixture
def sky(cfg, fake_http, archives, monkeypatch):
    """``sky(bucket=..., mirror=..., iem=...)``: a run's network, without lightning."""
    def make(**have):
        a = archives(**have)                    # the clock first: the other sources' times come from it
        _quiet_glm(monkeypatch)
        add_routes(fake_http, cfg)
        return a
    return make


def _problems(run):
    return [e for e in run["errors"] if "radar" in e.lower() or "MRMS" in e]


def test_a_run_reads_radar_and_coverage_from_one_file_of_noaas(cfg, sky):
    """No echo at 20:30Z: "clear", from one download, IEM never asked."""
    a = sky(bucket={ago(0): (), ago(2): ()}, mirror=None, iem=None)
    run = mvp.run_once(cfg)
    c = _radar_state(run["sites"][0])
    assert c["state"] == "ok" and not c["stale"] and _problems(run) == []
    assert run["radar"]["ts"] == ago(0) and "file" not in run["radar"] and "image" not in run["radar"]
    assert run["radar_coverage"]["CONUS"]["ts"] == ago(0) and run["radar_coverage"]["CONUS"]["source"] == "bucket"
    assert [u for n, u in a.calls if "SeamlessHSR" in u and u.endswith(".gz")] == [run["radar"]["url"]]
    assert a.asked("mirror") == a.asked("iem") == []
    html, st = read_page(cfg), read_status(cfg)
    assert "MRMS frame 20:30Z" in html and "Radar frame from" not in html
    assert (st["radar"]["ok"], st["radar"]["source"], st["radar"]["note"]) == (True, "bucket", None)
    assert st["radar"]["ts"] == ago(0).isoformat() and not [p for p in st["problems"] if "radar" in p]
    for theme in ("dark", "light"):
        assert Image.open(os.path.join(cfg.out_dir, cfg.map_basename("pt", theme))).size[0] == cfg.map_px


@pytest.mark.parametrize("have, source, pill", [
    (dict(bucket={ago(0): ECHO, ago(2): MOVED}, iem=None), "bucket", None),
    (dict(bucket={ago(0): ECHO}, mirror={ago(2): MOVED}, iem=None), "bucket", None),        # a gap in the bucket
    (dict(bucket={ago(0): ECHO}, iem={ago(2): MOVED}), "bucket", None),                     # and in the mirror
    (dict(bucket=None, mirror={ago(0): ECHO, ago(2): MOVED}, iem=None), "mirror",
     "the mirror mtarchive.geol.iastate.edu · bucket: connection to noaa-mrms-pds.s3.amazonaws.com failed: "
     "&lt;urlopen error timed out&gt;</span>"),
    (dict(bucket=[ago(26)], mirror={ago(0): ECHO, ago(2): MOVED}, iem=None), "mirror",      # as on 2026-11-10
     "the mirror mtarchive.geol.iastate.edu · bucket: no file of the last 6 min</span>"),
    (dict(bucket=None, mirror=None, iem={ago(6): ECHO, ago(8): MOVED}), "IEM", "IEM · NOAA: no "),
    (dict(bucket={ago(12): ECHO, ago(14): MOVED}, mirror=[ago(14)], iem=None), "bucket",
     "NOAA&#x27;s bucket · its newest file is 13 min old; IEM: "),
])
def test_a_run_confirms_an_echo_whichever_source_has_the_frames(cfg, sky, have, source, pill):
    """The newest frame and the one before it may come from two sources: both write the same
    data. While one source has them, neither the site nor the run lacks anything; the footer
    says so where it was not NOAA's bucket."""
    sky(**have)
    run = mvp.run_once(cfg)
    pt = run["sites"][0]
    st, html = read_status(cfg), read_page(cfg)
    assert st["radar"]["source"] == source
    assert _radar_state(pt)["state"] == "bad" and "on 2 consecutive frames" in _radar_state(pt)["detail"]
    assert not [e for e in run["errors"] if "frame" in e] and "radar: unavailable" not in st["problems"]
    assert ("Radar frame from " in html) == bool(st["radar"]["note"]) == bool(pill)
    assert pill is None or '<span class="dot warnc"></span>Radar frame from ' + pill in html


def test_the_radar_check_outlives_iems_server(cfg, sky):
    """From 17 to 24 December 2026 IEM's server was out of reach in 83 of 359 runs, and in 73 of
    them every site inside the grid read "no data": now nothing is missing."""
    sky(bucket=[ago(0)], iem=None)
    run = mvp.run_once(cfg)
    assert _radar_row(run["sites"][0])["state"] == "ok" and _problems(run) == []
    # both out of reach: "no data", a problem of the run that names what failed at each
    sky(bucket=None, mirror=None, iem=None)
    os.remove(os.path.join(cfg.cache_dir, wradar.MRMS_LAST_KEY + ".png"))
    run = mvp.run_once(cfg)
    assert _radar_row(run["sites"][0])["state"] == "unknown"
    err = [e for e in run["errors"] if e.startswith("radar frame unavailable: ")]
    assert len(err) == 1 and "NOAA: " in err[0] and "; IEM: " in err[0]
    html, st = read_page(cfg), read_status(cfg)
    assert "Radar unavailable: NOAA: " in html and "Radar frame from" not in html
    assert not st["radar"]["ok"] and st["radar"]["source"] is None and "radar: unavailable" in st["problems"]


def test_iems_frame_is_clear_on_an_older_file_of_noaas(cfg, sky):
    """NOAA late at both places: IEM's newer frame shows no echo, and the coverage of the ring
    comes from NOAA's older file."""
    sky(bucket=[ago(14)], mirror=[ago(14)], iem=[ago(6)])
    run = mvp.run_once(cfg)
    c = _radar_state(run["sites"][0])
    assert (run["radar"]["source"], c["state"], c["stale"]) == ("IEM", "ok", True)


def test_an_echo_no_source_can_confirm_is_no_data(cfg, sky, monkeypatch):
    a = sky(bucket={ago(0): ECHO}, mirror=None, iem=None)
    real = a.get_bytes

    def dies(url, cfg, **kw):           # the bucket stops answering after the newest file
        out = real(url, cfg, **kw)
        if "20261224-203000.grib2.gz" in url:
            a.have["bucket"] = None
        return out
    monkeypatch.setattr(http, "get_bytes", dies)
    run = mvp.run_once(cfg)
    c = _radar_state(run["sites"][0])
    assert c["state"] == "unknown" and "(the frame before it could not be fetched)" in c["detail"]
    err = [e for e in run["errors"] if e.startswith("MRMS frame before 20:30Z unavailable (bucket: ")]
    assert len(err) == 1 and "; mirror: " in err[0] and "; IEM: did not answer)" in err[0]
    # frames the bucket does not have, and the others out of reach: the error names them too
    sky(bucket={ago(0): ECHO}, mirror=None, iem=None)
    run = mvp.run_once(cfg)
    assert "(frames missing from the archive)" in _radar_state(run["sites"][0])["detail"]
    err = [e for e in run["errors"] if "(frames missing from the archive; mirror: connection to " in e]
    assert len(err) == 1 and "; IEM: did not answer)" in err[0]


def test_the_credits_name_both_sources(cfg, sky):
    sky(bucket=[ago(0)])
    mvp.run_once(cfg)
    html = read_page(cfg)
    assert "https://registry.opendata.aws/noaa-mrms-pds/" in html and ">Iowa Environmental Mesonet</a>" in html
    assert "Radar: NOAA MRMS / NWS" in cfg.attribution          # drawn on the maps: true for either source
