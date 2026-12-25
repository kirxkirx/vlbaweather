"""The MRMS frames of a run, inside the contiguous US, from two sources.

The ring checks and the maps read MRMS's Seamless Hybrid Scan Reflectivity as IEM's ``lcref``
pictures write it: palette indices on MRMS's grid (``weather.geo``). Every frame is to be had
twice:

* NOAA: MRMS's own GRIB2 file (``vlba.mrms``: NOAA's bucket, else its mirror), there about a
  minute after its time (every third day from 2026-11-15 to 2026-12-24: 1.1 min, 1.6 at the
  99th percentile),
  turned into the very same indices here (``palette_image``; equal to IEM's picture in all
  24.5 million cells, checked on seven frames of 2026-12-23 and 24);
* IEM: the picture itself (``weather.radar``), there some 5.5 min after its time. It was the
  only source until 2026-12-24, and its server did not answer in 83 of the 359 runs of the
  week before: in 73 of them every site inside the grid read "no data".

``load`` gets the newest frame: NOAA's, and where NOAA has none of the last ``LATE_S`` seconds
the newer of NOAA's and IEM's. Only when neither source has one is the copy of an earlier run
reused, as before (``weather.radar.load_frame``): a late file of NOAA's is judged by its own
age and brings the radar coverage of its time, without which a ring is never "clear". ``Earlier`` gets the frames before the
newest that confirm an echo, from either source: both write the same data, so it does not
matter which one a frame came from.
"""
from __future__ import annotations

import functools
import io
import logging
import math
from datetime import datetime
from fractions import Fraction
from typing import Any, Dict, Optional, Tuple

try:
    from PIL import Image
except Exception:                       # pragma: no cover - optional dependency
    Image = None

from weather import geo, http, util
from weather import radar as wradar

from . import mrms

log = logging.getLogger("vlba.frames")

IEM = "IEM"                     # the source of a frame, next to vlba.mrms's "bucket" and "mirror"
# While NOAA's newest file is older than this, IEM may have a newer frame: its newest one is 6
# to 8 min old.
LATE_S = 360
CONVERT_ROWS = 250              # rows converted at a time: the whole grid as 32-bit pixels takes 98 MB


# ---- NOAA's file as a frame ----------------------------------------------------------------------
@functools.lru_cache(maxsize=4)
def _palette_table(r: float, e: int, d: int, size: int) -> Tuple[int, ...]:
    """The palette index of each packed value X below ``size``: floor((dBZ + 32) * 2), held to
    0..254, with dBZ = (R + X * 2**E) / 10**D. In exact fractions: no rounding moves a value
    across an index. MRMS's "no echo" (-99) and "no coverage" (-999) both give 0, as at IEM."""
    ref, step, div = Fraction(r), Fraction(2) ** e, Fraction(10) ** d
    return tuple(min(254, max(0, math.floor(((ref + x * step) / div + 32) * 2))) for x in range(size))


def palette_image(meta: Dict[str, Any], im):
    """MRMS's CONUS file, as ``vlba.mrms`` read it, as one of IEM's frames: an "L" image of
    palette indices. ValueError for a file on another grid than IEM's, or with a packing no
    reflectivity has."""
    g, p = meta["grid"], meta["drs"]
    west = g["lo1"] - 360.0 if g["lo1"] > 180.0 else g["lo1"]
    half = geo.MRMS_PX / 2.0            # a GRIB2 grid gives the centre of its first cell
    corner = (g["la1"] + half - geo.MRMS_TOP, west - half - geo.MRMS_LEFT)
    if (g["ni"], g["nj"], g["scan"]) != (geo.MRMS_W, geo.MRMS_H, 0x00) or max(map(abs, corner)) > 1e-4 \
            or max(abs(g["di"] - geo.MRMS_PX), abs(g["dj"] - geo.MRMS_PX)) > 1e-7:
        raise ValueError("a grid of %d x %d cells of %g x %g deg from %.3f, %.3f, not that of the radar frames"
                         % (g["ni"], g["nj"], g["di"], g["dj"], g["la1"], west))
    if abs(p["E"]) > 64 or abs(p["D"]) > 20:
        raise ValueError("a packing of E %d and D %d" % (p["E"], p["D"]))
    table = _palette_table(p["R"], p["E"], p["D"], 256 if im.mode == "L" else 65536)
    out = Image.new("L", im.size)
    for y in range(0, geo.MRMS_H, CONVERT_ROWS):
        rows = im.crop((0, y, geo.MRMS_W, min(geo.MRMS_H, y + CONVERT_ROWS)))
        out.paste((rows if im.mode == "L" else rows.convert("I")).point(table, "L"), (0, y))
    return out


# ---- the newest frame ----------------------------------------------------------------------------
def _keep(cache, img, ts: datetime, url: str) -> None:
    """Keep the frame where ``weather.radar.load_frame`` keeps IEM's, as the copy a later run
    falls back to when neither source has a frame."""
    try:
        buf = io.BytesIO()
        img.save(buf, format="PNG", compress_level=1)
        cache.put_bytes(wradar.MRMS_LAST_KEY, ".png", buf.getvalue())
        cache.put(wradar.MRMS_META_KEY, {"ts": ts.isoformat(), "url": url})
    except Exception as e:      # noqa: BLE001 - the cache is an optimisation: a full disk costs no frame
        log.warning("could not cache the MRMS frame (%s); using it uncached", e)


def load(cfg, cache) -> Dict[str, Any]:
    """The newest MRMS frame, as ``weather.radar.load_frame`` returns it (never raises), and
    ``source``: "bucket" or "mirror" (NOAA's file) or ``IEM``, None for a reused copy or no
    frame at all; ``note``: what was wrong at the sources asked before, None when nothing was;
    ``file``: NOAA's file it was made from (``vlba.mrms.newest``), which the radar coverage is
    read from too, else None."""
    got = img = why = None
    late = False
    try:
        # as far back as IEM's archive is searched
        span_s = 60 * (4 + 2 * max(0, int(cfg.radar_max_back)))
        got = mrms.newest(cfg, "CONUS", span_s, LATE_S)
        age_s = (util.utcnow() - got["ref"]).total_seconds()
        late, why = age_s > LATE_S, got["note"]
        img = palette_image(got["meta"], got["im"])
    except (http.HttpError, ValueError) as e:
        why = str(e)
    except Exception as e:      # noqa: BLE001 - any surprise = no file of NOAA's: IEM is asked
        log.exception("NOAA's MRMS file failed: %s", e)
        why = "failed (%s)" % type(e).__name__
    if img is not None and late:
        why = "; ".join(filter(None, ("its newest file is %s old" % util.fmt_age(age_s), why)))
    if img is None or late:
        log.warning("no recent MRMS file from NOAA (%s): asking IEM", why)
        iem = wradar.load_frame(cfg, cache)
        fresh = bool(iem.get("ok")) and not iem.get("stale")
        if img is None or (fresh and iem["ts"] > got["ref"]):
            if not fresh:
                iem["error"] = "NOAA: %s; IEM: %s" % (why, iem.get("error") or "no frame")
            return dict(iem, source=IEM if fresh else None, note="NOAA: %s" % why, file=None)
        why = "%s; IEM: %s" % (why, "no newer frame" if fresh else iem.get("error") or "no frame")
    _keep(cache, img, got["ref"], got["url"])
    return {"ok": True, "stale": False, "error": None, "age_s": 0.0, "ts": got["ref"], "url": got["url"],
            "image": img, "source": got["source"], "note": why, "file": got}


# ---- the frames before it ------------------------------------------------------------------------
class Unavailable(Exception):
    """No source can be asked for a frame any more: what each one failed with."""


class Earlier:
    """The frames before the newest one, each of exactly the time asked for: from NOAA's bucket,
    its mirror or IEM, in this order, but IEM first when the newest came from there (``first``).
    The next source is asked where one has no such frame; one that fails is not asked again.
    The bucket and the mirror share one lookup's time (``vlba.mrms``)."""

    def __init__(self, cfg, first: Optional[str] = None):
        self.cfg = cfg
        self.files = mrms._Lookup(cfg, "CONUS", mrms.PRODUCTS["CONUS"])
        noaa = [(src["name"], functools.partial(self._noaa, src)) for src in self.files.sources]
        iem = [(IEM, self._iem)]
        self.sources = iem + noaa if first == IEM else noaa + iem
        self.failed: Dict[str, str] = {}

    def get(self, ts: datetime):
        """The frame of ``ts`` as an image of palette indices; None when it is missing: a
        source answered that it has none, and no other one has it. ``Unavailable`` when every
        source failed, now or before."""
        missing = False
        for name, ask in self.sources:
            if name in self.failed:
                continue
            try:
                img = ask(ts)
            except Exception as e:      # noqa: BLE001 - any surprise costs the source, never the run
                self.failed[name] = str(e) or type(e).__name__
                log.warning("MRMS frame of %s from %s: %s", ts.strftime("%H:%MZ"), name, self.failed[name])
                continue
            if img is not None:
                return img
            missing = True
        if missing:
            return None
        raise Unavailable("; ".join("%s: %s" % (name, self.failed[name]) for name, _ in self.sources))

    def _noaa(self, src: Dict[str, Any], ts: datetime):
        n = len(self.files.why)
        got = self.files.file(src["name"], src["url"](ts), ts, ts, False, 0)
        if got:
            return palette_image(got["meta"], got["im"])
        if getattr(self.files.failed, "status", None) == 404:
            return None
        why = "; ".join(self.files.why[n:]) or "not asked"
        return self._fail(why[len(src["name"]) + 2:] if why.startswith(src["name"] + ": ") else why)

    def _iem(self, ts: datetime):
        url = ts.strftime(self.cfg.mrms_archive)
        there = http.head_ok(url, self.cfg, timeout=wradar.HEAD_TIMEOUT)
        if there is None:
            return self._fail("did not answer")
        if not there:
            return None
        try:
            return wradar._open_frame(http.get_bytes(url, self.cfg, accept="image/png"))
        except http.HttpError as e:
            return self._fail(str(e).replace(url, "the archive"))

    @staticmethod
    def _fail(why: str):
        raise http.HttpError(why)
